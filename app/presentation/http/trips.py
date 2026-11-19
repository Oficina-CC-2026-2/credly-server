"""Endpoints do épico Viagens & Despesas (S4-02, S4-04, S4-05, S4-06, S4-07)."""
import asyncio
import logging
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import (
    APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response, status,
)
from pydantic import ValidationError
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

from app.application.approval_audit import RecordingAudit
from app.application.notifications import (
    ApprovalNotifier,
    CategoryLine,
    ExpenseSnapshot,
    Recipient,
    TripSnapshot,
)
from app.core.middleware.tenant_context import tenant_context
from app.db.mongo.collections import (
    ApprovalAuditCollection,
    MongoReceiptOcrCollection,
    OcrStorageUnavailable,
    get_approval_audit_collection,
    get_receipt_ocr_collection,
)
from app.db.postgres.models import (
    Expense,
    ExpenseCategory,
    ExpenseOcrCorrection,
    Receipt,
    ReceiptOcrStatus,
    ReimbursementPolicy,
    Trip,
    TripStatus,
    User,
    UserRole,
)
from app.db.session import async_session_factory
from app.domain.auth import AuthenticatedUser
from app.modules.expenses.ocr import OcrExtraction
from app.modules.ocr.worker import enqueue_receipt_ocr
from app.modules.expenses.policy_evaluation import revalidate_expense
from app.modules.policies.engine import (
    ExpenseInput,
    PolicyInput,
    RuleInput,
    RuleType,
    evaluate,
)
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.notifications import get_approval_notifier
from app.presentation.http.trip_schemas import (
    ENDPOINT_DOCS,
    CategoryTotal,
    DecidedBy,
    ExpenseCreate,
    ExpenseOcrCorrectionInput,
    ExpenseOcrResponse,
    ExpenseResponse,
    BatchApprovalRequest,
    BatchApprovalResponse,
    BatchSkippedTrip,
    ExpenseUpdate,
    ReceiptResponse,
    RejectionRequest,
    TripClose,
    TripCloseResponse,
    TripCreate,
    TripDetailResponse,
    PendingTripListResponse,
    PendingTripResponse,
    TripListResponse,
    TripResponse,
    TripSummary,
)


logger = logging.getLogger("credly.notifications")


async def session(request: Request) -> AsyncSession:
    # Sessão com RLS: o engine de app.db.session faz SET ROLE api_user e injeta app.current_tenant
    # no checkout. `app.state.sessions` (engine do lifespan, dono do schema) ignora o RLS e nunca
    # entra aqui; os testes injetam outro factory em `app.state.tenant_sessions`.
    session_maker = getattr(request.app.state, "tenant_sessions", None) or async_session_factory
    async with session_maker() as s:
        yield s


Session = Annotated[AsyncSession, Depends(session)]


async def require_tenant_user(
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
) -> AuthenticatedUser:
    if user.tenant_id is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Tenant suspenso")
    token = tenant_context.set(str(user.tenant_id))
    try:
        yield user
    finally:
        tenant_context.reset(token)


TenantUser = Annotated[AuthenticatedUser, Depends(require_tenant_user)]


async def require_approver(user: TenantUser) -> AuthenticatedUser:
    if user.role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Apenas gestores podem decidir")
    return user


def get_approval_audit_collection_dep() -> ApprovalAuditCollection:
    return get_approval_audit_collection()


# Papéis que leem as viagens de todo o tenant (GET /trips e GET /trips/{id}). `financeiro`
# só lê: decidir (aprovar/rejeitar) continua exclusivo de `admin` (Approver).
TRIP_READ_ALL_ROLES = ("admin", "financeiro", "super_admin")
DEFAULT_TRIP_LIMIT = 50
# Teto de paginação: um OFFSET acima de int64 estoura no driver (500) em vez de virar 422.
MAX_OFFSET = 1_000_000
MAX_PAGE = 100_000

Approver = Annotated[AuthenticatedUser, Depends(require_approver)]
Notifier = Annotated[ApprovalNotifier, Depends(get_approval_notifier)]
ApprovalAudit = Annotated[
    ApprovalAuditCollection, Depends(get_approval_audit_collection_dep)
]

router = APIRouter(tags=["Viagens e despesas"])


def _trip_audit_snapshot(trip: Trip) -> dict[str, object]:
    return {
        "id": trip.id,
        "user_id": trip.user_id,
        "status": trip.status.value,
        "end_date": trip.end_date,
    }


def _clear_previous_decision(trip: Trip) -> None:
    """Novo envio para aprovação: a decisão anterior (de uma rejeição reaberta) deixa de valer."""
    trip.rejection_reason = None
    trip.decided_at = None
    trip.decided_by_user_id = None


_OCR_IN_PROGRESS = frozenset({ReceiptOcrStatus.pendente, ReceiptOcrStatus.processando})


def _blocks_submission(expense: Expense) -> bool:
    """Despesa ainda em processamento (OCR na fila/rodando) ou aguardando revisão.

    O estado "processando" do OCR fica em ``receipt.ocr_status``; ``expense.status``
    só chega a ``revisar`` quando o OCR termina com baixa confiança.
    """
    if expense.status in {"processando", "revisar"}:
        return True
    receipt = expense.__dict__.get("receipt")
    return receipt is not None and receipt.ocr_status in _OCR_IN_PROGRESS


def _owner_write_error(user: AuthenticatedUser, owner_id: UUID, action: str) -> None:
    if owner_id == user.id:
        return
    if user.role in TRIP_READ_ALL_ROLES:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"Apenas o dono da viagem pode {action}",
        )
    raise HTTPException(status.HTTP_404_NOT_FOUND, "Viagem não encontrada")


def _expense_audit_snapshot(expense: Expense) -> dict[str, object]:
    return {
        "id": expense.id,
        "trip_id": expense.trip_id,
        "status": expense.status,
        "amount": expense.amount,
    }


def _to_expense_response(exp: Expense, receipt_override: Receipt | None = None) -> ExpenseResponse:
    rcpt = None
    ocr_st = None
    r = receipt_override if receipt_override is not None else exp.__dict__.get("receipt")
    if r is not None:
        rcpt = ReceiptResponse(
            id=r.id,
            object_key=r.object_key,
            ocr_status=r.ocr_status,
        )
        ocr_st = r.ocr_status
    return ExpenseResponse(
        id=exp.id,
        trip_id=exp.trip_id,
        category_id=exp.category_id,
        amount=exp.amount,
        expense_date=exp.expense_date,
        status=exp.status,
        policy_status=exp.policy_status,
        policy_reasons=exp.policy_reasons or [],
        ocr_status=ocr_st,
        receipt=rcpt,
        idempotency_key=exp.idempotency_key,
    )


def _compute_aggregates(
    expenses: list[Expense],
    categories_map: dict[UUID, str],
) -> tuple[list[CategoryTotal], Decimal]:
    cat_totals: dict[UUID, Decimal] = {}
    cat_counts: dict[UUID, int] = {}
    total_amount = Decimal("0.00")

    for exp in expenses:
        total_amount += exp.amount
        cid = exp.category_id
        cat_totals[cid] = cat_totals.get(cid, Decimal("0.00")) + exp.amount
        cat_counts[cid] = cat_counts.get(cid, 0) + 1

    totals_by_category = [
        CategoryTotal(
            category_id=cid,
            category_name=categories_map.get(cid, "Outros"),
            total=cat_totals[cid],
            expense_count=cat_counts[cid],
        )
        for cid in sorted(cat_totals.keys(), key=lambda c: categories_map.get(c, ""))
    ]
    return totals_by_category, total_amount


# =============================================================================
# S5-12 / S5-15: dados para as notificações (montados após o commit)
# =============================================================================

def _recipient(user: User) -> Recipient:
    return Recipient(id=user.id, name=user.name, email=user.email)


async def _trip_snapshot(db: AsyncSession, trip: Trip) -> TripSnapshot | None:
    owner = await db.scalar(
        select(User).where(User.id == trip.user_id, User.tenant_id == trip.tenant_id)
    )
    if owner is None:
        logger.warning("Viagem %s sem usuário dono; notificação não enviada", trip.id)
        return None
    expenses = (
        await db.scalars(
            select(Expense).where(Expense.trip_id == trip.id, Expense.tenant_id == trip.tenant_id)
        )
    ).all()
    categories = (
        await db.scalars(select(ExpenseCategory).where(ExpenseCategory.tenant_id == trip.tenant_id))
    ).all()
    totals, total = _compute_aggregates(list(expenses), {c.id: c.name for c in categories})
    return TripSnapshot(
        id=trip.id,
        tenant_id=trip.tenant_id,
        owner=_recipient(owner),
        origin_city=trip.origin_city,
        start_date=trip.start_date,
        end_date=trip.end_date,
        total=total,
        categories=[CategoryLine(t.category_name, t.total, t.expense_count) for t in totals],
    )


async def _tenant_approvers(db: AsyncSession, tenant_id: UUID) -> list[Recipient]:
    admins = (
        await db.scalars(
            select(User).where(
                User.tenant_id == tenant_id,
                User.role == UserRole.admin,
                User.is_active.is_(True),
            )
        )
    ).all()
    return [_recipient(a) for a in admins]


async def _approver_name(db: AsyncSession, user: AuthenticatedUser) -> str:
    approver = await db.scalar(
        select(User).where(User.id == user.id, User.tenant_id == user.tenant_id)
    )
    return approver.name if approver is not None else "o gestor"


async def _deciders(db: AsyncSession, trips: list[Trip]) -> dict[UUID, DecidedBy]:
    """Nome de quem decidiu cada viagem, em uma consulta só (sempre dentro do tenant da viagem)."""
    wanted: dict[UUID, set[UUID]] = {}
    for trip in trips:
        if trip.decided_by_user_id is not None:
            wanted.setdefault(trip.tenant_id, set()).add(trip.decided_by_user_id)
    found: dict[UUID, DecidedBy] = {}
    for tenant_id, user_ids in wanted.items():
        rows = await db.execute(
            select(User.id, User.name).where(User.tenant_id == tenant_id, User.id.in_(user_ids))
        )
        found.update({uid: DecidedBy(id=uid, name=name) for uid, name in rows.all()})
    return found


def _with_decider(trip: Trip, deciders: dict[UUID, DecidedBy]) -> dict[str, DecidedBy | None]:
    if trip.decided_by_user_id is None:
        return {"decided_by": None}
    fallback = DecidedBy(id=trip.decided_by_user_id, name="Usuário removido")
    return {"decided_by": deciders.get(trip.decided_by_user_id, fallback)}


async def _trip_responses(db: AsyncSession, trips: list[Trip]) -> list[TripResponse]:
    deciders = await _deciders(db, trips)
    return [
        TripResponse.model_validate(t).model_copy(update=_with_decider(t, deciders)) for t in trips
    ]


async def _trip_response(db: AsyncSession, trip: Trip) -> TripResponse:
    return (await _trip_responses(db, [trip]))[0]


# =============================================================================
# S4-02: Viagens
# =============================================================================

@router.post("/trips", status_code=status.HTTP_201_CREATED, **ENDPOINT_DOCS["create_trip"])
async def create_trip(
    body: TripCreate,
    user: TenantUser,
    db: Session,
) -> TripResponse:
    trip = Trip(
        id=uuid4(),
        tenant_id=user.tenant_id,
        user_id=user.id,
        origin_city=body.origin_city,
        start_date=body.start_date,
        end_date=None,
        status=TripStatus.aberta,
    )
    db.add(trip)
    await db.commit()
    await db.refresh(trip)
    return TripResponse.model_validate(trip)


@router.get("/trips", status_code=status.HTTP_200_OK, **ENDPOINT_DOCS["list_trips"])
async def list_trips(
    user: TenantUser,
    db: Session,
    page: int = Query(1, ge=1, le=MAX_PAGE),
    page_size: int = Query(20, ge=1, le=100),
    status_filter: TripStatus | None = Query(None, alias="status"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    user_id: UUID | None = Query(None),
    limit: int | None = Query(None, ge=1, le=200),
    offset: int | None = Query(None, ge=0, le=MAX_OFFSET),
) -> TripListResponse:
    if from_date is not None and to_date is not None and from_date > to_date:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "`from` deve ser anterior ou igual a `to`"
        )
    base_filter = [Trip.tenant_id == user.tenant_id]
    if user.role not in TRIP_READ_ALL_ROLES:
        base_filter.append(Trip.user_id == user.id)
    if status_filter is not None:
        base_filter.append(Trip.status == status_filter)
    if from_date is not None:
        base_filter.append(Trip.start_date >= from_date)
    if to_date is not None:
        base_filter.append(Trip.start_date <= to_date)
    if user_id is not None:
        base_filter.append(Trip.user_id == user_id)

    # `limit`/`offset` (janela) têm prioridade sobre `page`/`page_size`; a resposta
    # mantém o mesmo formato, com `page` derivada da janela.
    if limit is not None or offset is not None:
        window_size = limit if limit is not None else DEFAULT_TRIP_LIMIT
        window_start = offset or 0
        page, page_size = window_start // window_size + 1, window_size
    else:
        window_size, window_start = page_size, (page - 1) * page_size

    total = await db.scalar(select(func.count(Trip.id)).where(*base_filter)) or 0

    query = (
        select(Trip)
        .where(*base_filter)
        .order_by(Trip.start_date.desc(), Trip.created_at.desc(), Trip.id)
        .offset(window_start)
        .limit(window_size)
    )
    trips = (await db.scalars(query)).all()

    return TripListResponse(
        items=await _trip_responses(db, list(trips)),
        page=page,
        page_size=page_size,
        total=total,
    )


@router.get("/trips/{trip_id}", status_code=status.HTTP_200_OK, **ENDPOINT_DOCS["get_trip"])
async def get_trip(
    trip_id: UUID,
    user: TenantUser,
    db: Session,
) -> TripDetailResponse:
    trip = await db.scalar(
        select(Trip)
        .where(Trip.id == trip_id, Trip.tenant_id == user.tenant_id)
    )
    if trip is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Viagem não encontrada")

    if user.role not in TRIP_READ_ALL_ROLES and trip.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Viagem não encontrada")

    expenses = (
        await db.scalars(
            select(Expense)
            .options(selectinload(Expense.receipt), selectinload(Expense.category))
            .where(Expense.trip_id == trip.id, Expense.tenant_id == user.tenant_id)
            .order_by(Expense.expense_date.asc(), Expense.id.asc())
        )
    ).all()

    # Mapeamento de categorias
    all_categories = (
        await db.scalars(select(ExpenseCategory).where(ExpenseCategory.tenant_id == user.tenant_id))
    ).all()
    cat_map = {c.id: c.name for c in all_categories}

    totals_by_cat, total_amount = _compute_aggregates(list(expenses), cat_map)

    return TripDetailResponse(
        id=trip.id,
        tenant_id=trip.tenant_id,
        user_id=trip.user_id,
        origin_city=trip.origin_city,
        start_date=trip.start_date,
        end_date=trip.end_date,
        status=trip.status,
        created_at=trip.created_at,
        rejection_reason=trip.rejection_reason,
        submitted_at=trip.submitted_at,
        decided_at=trip.decided_at,
        **_with_decider(trip, await _deciders(db, [trip])),
        expenses=[_to_expense_response(e) for e in expenses],
        totals_by_category=totals_by_cat,
        total=total_amount,
    )


def receipt_ocr_collection(request: Request) -> MongoReceiptOcrCollection:
    return get_receipt_ocr_collection(request.app.state.settings)


@router.get("/expenses/{expense_id}/ocr", **ENDPOINT_DOCS["get_expense_ocr"])
async def get_expense_ocr(
    expense_id: UUID,
    user: TenantUser,
    db: Session,
    collection: Annotated[MongoReceiptOcrCollection, Depends(receipt_ocr_collection)],
) -> ExpenseOcrResponse:
    query = (
        select(Expense)
        .join(Expense.trip)
        .options(joinedload(Expense.receipt))
        .where(Expense.id == expense_id, Expense.tenant_id == user.tenant_id)
    )
    if user.role == "colaborador":
        query = query.where(Trip.user_id == user.id)
    elif user.role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Perfil sem acesso ao OCR")
    expense = await db.scalar(query)
    if expense is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Despesa não encontrada")

    receipt = expense.receipt
    extraction = None
    if receipt is not None and receipt.mongo_ref_id is not None:
        try:
            document = await collection.find_extraction(
                reference=receipt.mongo_ref_id,
                tenant_id=expense.tenant_id,
                expense_id=expense.id,
                receipt_id=receipt.id,
                object_key=receipt.object_key,
            )
            extraction = OcrExtraction.model_validate(document)
        except (OcrStorageUnavailable, ValidationError):
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, "Resultado do OCR indisponível"
            ) from None

    return ExpenseOcrResponse(
        expense_id=expense.id,
        amount=expense.amount,
        category_id=expense.category_id,
        expense_date=expense.expense_date,
        status=expense.status,
        ocr_status=receipt.ocr_status if receipt is not None else None,
        extraction=extraction,
    )


@router.patch("/expenses/{expense_id}/ocr", **ENDPOINT_DOCS["correct_expense_ocr"])
async def correct_expense_ocr(
    expense_id: UUID,
    body: ExpenseOcrCorrectionInput,
    user: TenantUser,
    db: Session,
) -> ExpenseResponse:
    query = (
        select(Expense, Trip)
        .join(Expense.trip)
        .options(selectinload(Expense.receipt))
        .where(Expense.id == expense_id, Expense.tenant_id == user.tenant_id)
        .with_for_update(of=(Trip, Expense))
    )
    if user.role == "colaborador":
        query = query.where(Trip.user_id == user.id)
    elif user.role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Perfil sem acesso ao OCR")

    row = (await db.execute(query)).one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Despesa não encontrada")
    expense, trip = row
    if trip.status != TripStatus.aberta:
        raise HTTPException(status.HTTP_409_CONFLICT, "Viagem encerrada")
    if expense.status != "revisar":
        raise HTTPException(status.HTTP_409_CONFLICT, "Despesa não está em revisão")
    if body.expense_date < trip.start_date:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Data da despesa anterior ao início da viagem")

    category_id = await db.scalar(
        select(ExpenseCategory.id).where(
            ExpenseCategory.id == body.category_id,
            ExpenseCategory.tenant_id == user.tenant_id,
            ExpenseCategory.active.is_(True),
        )
    )
    if category_id is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Categoria inválida ou inativa")

    before = {
        "amount": str(expense.amount),
        "category_id": str(expense.category_id),
        "expense_date": expense.expense_date.isoformat(),
    }
    amount = body.amount.quantize(Decimal("0.01"))
    expense.amount = amount
    expense.category_id = category_id
    expense.expense_date = body.expense_date
    expense.status = "validado"
    await revalidate_expense(db, expense)
    db.add(ExpenseOcrCorrection(
        tenant_id=expense.tenant_id,
        expense_id=expense.id,
        corrected_by=user.id,
        before_values=before,
        after_values={
            "amount": str(expense.amount),
            "category_id": str(expense.category_id),
            "expense_date": expense.expense_date.isoformat(),
        },
    ))

    receipt = expense.receipt
    await db.commit()
    return _to_expense_response(expense, receipt_override=receipt)


# =============================================================================
# S4-06 & S4-07: Encerramento de Viagem e Notificação
# =============================================================================

@router.patch("/trips/{trip_id}/close", status_code=status.HTTP_200_OK, **ENDPOINT_DOCS["close_trip"])
async def close_trip(
    trip_id: UUID,
    body: TripClose,
    user: TenantUser,
    db: Session,
    notifier: Notifier,
    background: BackgroundTasks,
) -> TripCloseResponse:
    # Lock da linha: dois envios simultâneos não podem disparar a notificação duas vezes.
    trip = await db.scalar(
        select(Trip)
        .where(Trip.id == trip_id, Trip.tenant_id == user.tenant_id)
        .with_for_update()
    )
    if trip is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Viagem não encontrada")

    _owner_write_error(user, trip.user_id, "encerrá-la")

    if trip.status != TripStatus.aberta:
        raise HTTPException(status.HTTP_409_CONFLICT, "Viagem encerrada")

    end_date = body.end_date or date.today()
    if end_date < trip.start_date:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Data de término anterior ao início da viagem")

    expenses = (
        await db.scalars(
            select(Expense)
            .options(selectinload(Expense.category), selectinload(Expense.receipt))
            .where(Expense.trip_id == trip.id, Expense.tenant_id == user.tenant_id)
        )
    ).all()

    if not expenses:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Viagem sem despesas não pode ser enviada para aprovação",
        )

    if any(expense.status == "rejeitada" for expense in expenses):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Há despesa rejeitada; corrija ou exclua antes de reenviar",
        )

    # S5-07: a viagem só segue para aprovação sem despesas em processamento ou revisão.
    if any(_blocks_submission(expense) for expense in expenses):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Existem despesas em processamento ou revisão",
        )

    _clear_previous_decision(trip)
    now = datetime.now(timezone.utc)
    trip.status = TripStatus.aguardando_aprovacao
    trip.end_date = end_date
    trip.submitted_at = now
    trip.closed_at = now
    trip.approval_status = "aguardando_aprovacao"

    all_categories = (
        await db.scalars(select(ExpenseCategory).where(ExpenseCategory.tenant_id == user.tenant_id))
    ).all()
    cat_map = {c.id: c.name for c in all_categories}

    totals_by_cat, total_amount = _compute_aggregates(list(expenses), cat_map)

    summary = TripSummary(
        total=total_amount,
        expense_count=len(expenses),
        totals_by_category=totals_by_cat,
        closed_at=now,
    )

    await db.commit()
    await db.refresh(trip)

    # S4-07 / S5-12 / S5-15: avisa os admins do tenant, com o resumo por categoria.
    # Depois do commit e em background: falha de entrega não desfaz o envio.
    snapshot = await _trip_snapshot(db, trip)
    if snapshot is not None:
        background.add_task(
            notifier.trip_submitted, snapshot, await _tenant_approvers(db, trip.tenant_id)
        )

    return TripCloseResponse(
        id=trip.id,
        tenant_id=trip.tenant_id,
        user_id=trip.user_id,
        origin_city=trip.origin_city,
        start_date=trip.start_date,
        end_date=trip.end_date,
        status=trip.status,
        created_at=trip.created_at,
        rejection_reason=trip.rejection_reason,
        submitted_at=trip.submitted_at,
        decided_at=trip.decided_at,
        decided_by=None,
        summary=summary,
    )


@router.post(
    "/trips/{trip_id}/reopen",
    response_model=TripResponse,
    status_code=status.HTTP_200_OK,
    summary="Reabrir viagem rejeitada",
    description="Só o colaborador dono, e só para viagem `rejeitada`: volta para `aberta` "
    "(sem `end_date`, `submitted_at` e `decided_*`) para o colaborador corrigir e enviar de novo "
    "por `PATCH /trips/{id}/close`. O motivo da rejeição (`rejection_reason`) fica na viagem "
    "até o novo envio. Despesas aprovadas voltam a `registrada`, mas despesas rejeitadas "
    "continuam `rejeitada` até o dono alterá-las ou excluí-las. A reabertura entra na trilha "
    "de auditoria; sem a trilha (`503`), nada muda.",
    responses={
        403: {"description": "Admin ou financeiro tentando reabrir viagem de outra pessoa"},
        404: {"description": "Viagem não existe, é de outro tenant ou de outro colaborador"},
        409: {"description": "A viagem não está rejeitada"},
        503: {"description": "Trilha de auditoria indisponível; a viagem não foi reaberta"},
    },
)
async def reopen_trip(
    trip_id: UUID,
    user: TenantUser,
    db: Session,
    audit: ApprovalAudit,
) -> TripResponse:
    trip = await db.scalar(
        select(Trip)
        .where(Trip.id == trip_id, Trip.tenant_id == user.tenant_id)
        .with_for_update()
    )
    if trip is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Viagem não encontrada")
    if trip.user_id != user.id:
        if user.role in TRIP_READ_ALL_ROLES:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, "Apenas o dono da viagem pode reabri-la"
            )
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Viagem não encontrada")
    if trip.status != TripStatus.rejeitada:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Apenas viagens rejeitadas podem ser reabertas"
        )

    before = _trip_audit_snapshot(trip)
    decided_expenses = (
        await db.scalars(
            select(Expense).where(
                Expense.trip_id == trip.id,
                Expense.tenant_id == user.tenant_id,
                Expense.status.in_(("aprovada", "rejeitada")),
            )
        )
    ).all()
    reopened_expenses = [
        expense for expense in decided_expenses if expense.status == "aprovada"
    ]
    rejected_expenses = [
        expense for expense in decided_expenses if expense.status == "rejeitada"
    ]
    for expense in reopened_expenses:
        expense.status = "registrada"
    trip.status = TripStatus.aberta
    trip.end_date = None
    trip.submitted_at = None
    trip.closed_at = None
    trip.approved_at = None
    trip.decided_at = None
    trip.decided_by_user_id = None
    trip.approval_status = "pendente"
    await db.flush()
    await _record_decision(
        db,
        audit,
        user_id=user.id,
        tenant_id=user.tenant_id,
        resource_type="trip",
        resource_id=trip.id,
        action="reabertura",
        reason=None,
        antes=before,
        depois={
            **_trip_audit_snapshot(trip),
            "despesas_reabertas": len(reopened_expenses),
            "despesas_rejeitadas_mantidas": len(rejected_expenses),
        },
    )
    await db.commit()
    await db.refresh(trip)
    return await _trip_response(db, trip)


# =============================================================================
# S5-08: Aprovação e rejeição
# =============================================================================

# --- S5-14: conformidade da viagem -------------------------------------------
# Regra única, usada na fila (filtro SQL + motivo) e na aprovação em lote.

REJECTED_EXPENSE_REASON = "Há despesa rejeitada"


def _noncompliance_reason(expenses: list[Expense]) -> str | None:
    if any(e.status == "rejeitada" for e in expenses):
        return REJECTED_EXPENSE_REASON
    if any(_blocks_submission(e) for e in expenses):
        return "Há despesa em processamento ou revisão"
    if any(e.policy_status in ("alerta", "violacao") for e in expenses):
        return "Há despesa com alerta ou violação de política"
    if any(e.policy_status is None for e in expenses):
        return "Há despesa sem avaliação de política"
    return None


def _has_noncompliant_expense():
    """Equivalente SQL de ``_noncompliance_reason(...) is not None``."""
    ocr_running = (
        select(Receipt.id)
        .where(
            Receipt.expense_id == Expense.id,
            Receipt.tenant_id == Expense.tenant_id,
            Receipt.ocr_status.in_(tuple(_OCR_IN_PROGRESS)),
        )
        .exists()
    )
    return (
        select(Expense.id)
        .where(
            Expense.trip_id == Trip.id,
            Expense.tenant_id == Trip.tenant_id,
            or_(
                Expense.policy_status.is_(None),
                Expense.policy_status != "conforme",
                Expense.status.in_(("rejeitada", "revisar", "processando")),
                ocr_running,
            ),
        )
        .exists()
    )


async def _expenses_by_trip(
    db: AsyncSession, tenant_id: UUID, trip_ids: list[UUID]
) -> dict[UUID, list[Expense]]:
    grouped: dict[UUID, list[Expense]] = {trip_id: [] for trip_id in trip_ids}
    if not trip_ids:
        return grouped
    expenses = (
        await db.scalars(
            select(Expense)
            .options(selectinload(Expense.receipt))
            .where(Expense.tenant_id == tenant_id, Expense.trip_id.in_(trip_ids))
        )
    ).all()
    for expense in expenses:
        grouped[expense.trip_id].append(expense)
    return grouped


@router.get(
    "/approvals/trips",
    response_model=PendingTripListResponse,
    status_code=status.HTTP_200_OK,
    summary="Fila de aprovação",
    description="Viagens do tenant em `aguardando_aprovacao`, mais antigas primeiro. "
    "O tenant vem do token e as viagens do próprio aprovador ficam de fora, "
    "porque ninguém aprova a própria viagem. Cada item informa se a viagem é "
    "`compliant` (apta à aprovação em lote); `compliant_only=true` filtra só essas. "
    "Apenas `admin`.",
)
async def list_pending_approvals(
    user: Approver,
    db: Session,
    page: int = Query(1, ge=1, le=MAX_PAGE),
    page_size: int = Query(20, ge=1, le=100),
    compliant_only: bool = Query(False),
) -> PendingTripListResponse:
    filters = [
        Trip.tenant_id == user.tenant_id,
        Trip.status == TripStatus.aguardando_aprovacao,
        Trip.user_id != user.id,
    ]
    if compliant_only:
        filters.append(~_has_noncompliant_expense())
    total = await db.scalar(select(func.count(Trip.id)).where(*filters)) or 0
    trips = (
        await db.scalars(
            select(Trip)
            .where(*filters)
            .order_by(Trip.end_date.asc(), Trip.created_at.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    expenses = await _expenses_by_trip(db, user.tenant_id, [t.id for t in trips])
    items = []
    for trip in trips:
        trip_expenses = expenses[trip.id]
        reason = _noncompliance_reason(trip_expenses)
        items.append(PendingTripResponse(
            **TripResponse.model_validate(trip).model_dump(),
            expense_count=len(trip_expenses),
            total=sum((e.amount for e in trip_expenses), Decimal("0.00")),
            compliant=reason is None,
            noncompliance_reason=reason,
        ))
    return PendingTripListResponse(items=items, page=page, page_size=page_size, total=total)


async def _compensate_audit(audit: ApprovalAuditCollection) -> None:
    compensate = getattr(audit, "compensate", None)
    if compensate is not None:
        await compensate()


async def _commit_decision(db: AsyncSession, audit: ApprovalAuditCollection) -> None:
    """Commit; se falhar, compensa a trilha já gravada no Mongo (fora da transação)."""
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        await _compensate_audit(audit)
        raise


async def _record_decision(
    db: AsyncSession,
    audit: ApprovalAuditCollection,
    **fields: object,
) -> None:
    """Grava a trilha antes do commit: sem auditoria, a decisão não é efetivada."""
    try:
        await audit.record(**fields)
    except Exception:
        await db.rollback()
        await _compensate_audit(audit)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Trilha de auditoria indisponível; a decisão não foi registrada",
        ) from None


async def _trip_for_decision(
    trip_id: UUID,
    user: AuthenticatedUser,
    db: AsyncSession,
) -> Trip:
    trip = await db.scalar(
        select(Trip)
        .where(Trip.id == trip_id, Trip.tenant_id == user.tenant_id)
        .with_for_update()
    )
    if trip is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Viagem não encontrada")
    if trip.user_id == user.id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "O gestor não pode decidir a própria viagem",
        )
    if trip.status != TripStatus.aguardando_aprovacao:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Viagem não está aguardando aprovação",
        )
    return trip


async def _apply_trip_decision(
    trip: Trip,
    decision: TripStatus,
    reason: str | None,
    user: AuthenticatedUser,
    db: AsyncSession,
    audit: ApprovalAuditCollection,
    batch_id: UUID | None = None,
) -> None:
    """Muda o estado e grava a auditoria; o commit fica com quem chama."""
    before = _trip_audit_snapshot(trip)
    trip.status = decision
    decided_at = datetime.now(timezone.utc)
    trip.decided_at = decided_at
    trip.approval_status = "aprovada" if decision == TripStatus.aprovada else "rejeitada"
    if decision == TripStatus.aprovada:
        trip.approved_at = decided_at
    await db.flush()
    trip.decided_by_user_id = user.id
    trip.rejection_reason = reason if decision == TripStatus.rejeitada else None
    after = _trip_audit_snapshot(trip)
    fields: dict[str, object] = {}
    if batch_id is not None:
        fields["batch_id"] = str(batch_id)
    await _record_decision(
        db,
        audit,
        user_id=user.id,
        tenant_id=user.tenant_id,
        resource_type="trip",
        resource_id=trip.id,
        action="aprovacao" if decision == TripStatus.aprovada else "rejeicao",
        reason=reason,
        antes=before,
        depois=after,
        **fields,
    )


async def _refuse_trip_with_rejected_expense(trip: Trip, db: AsyncSession) -> None:
    """Aprovação individual com a mesma regra da aprovação em lote para despesa rejeitada (409)."""
    rejected = await db.scalar(
        select(func.count(Expense.id)).where(
            Expense.trip_id == trip.id,
            Expense.tenant_id == trip.tenant_id,
            Expense.status == "rejeitada",
        )
    )
    if rejected:
        await db.rollback()  # libera o lock da viagem
        raise HTTPException(status.HTTP_409_CONFLICT, REJECTED_EXPENSE_REASON)


async def _decide_trip(
    trip_id: UUID,
    decision: TripStatus,
    reason: str | None,
    user: AuthenticatedUser,
    db: AsyncSession,
    audit: ApprovalAuditCollection,
    notifier: ApprovalNotifier,
    background: BackgroundTasks,
) -> TripResponse:
    audit = RecordingAudit(audit)
    trip = await _trip_for_decision(trip_id, user, db)
    if decision == TripStatus.aprovada:
        await _refuse_trip_with_rejected_expense(trip, db)
    await _apply_trip_decision(trip, decision, reason, user, db, audit)
    await _commit_decision(db, audit)
    await db.refresh(trip)
    snapshot = await _trip_snapshot(db, trip)
    if snapshot is not None:
        background.add_task(
            notifier.trip_decided,
            snapshot,
            approved=decision == TripStatus.aprovada,
            reason=reason,
            decided_by=await _approver_name(db, user),
        )
    return await _trip_response(db, trip)


@router.post(
    "/trips/{trip_id}/approve",
    response_model=TripResponse,
    status_code=status.HTTP_200_OK,
    summary="Aprovar viagem",
    description="Apenas `admin`, que não decide a própria viagem. `409` se a viagem não "
    "está em `aguardando_aprovacao` ou se tem despesa rejeitada (mesma regra da aprovação em "
    "lote: `Há despesa rejeitada`); nesse caso rejeite a viagem para o colaborador corrigi-la.",
    responses={
        403: {"description": "Não é admin do tenant ou é a própria viagem do gestor"},
        404: {"description": "Viagem não existe neste tenant"},
        409: {"description": "Fora da fila de aprovação ou com despesa rejeitada"},
    },
)
async def approve_trip(
    trip_id: UUID,
    user: Approver,
    db: Session,
    audit: ApprovalAudit,
    notifier: Notifier,
    background: BackgroundTasks,
) -> TripResponse:
    return await _decide_trip(
        trip_id, TripStatus.aprovada, None, user, db, audit, notifier, background
    )


@router.post(
    "/approvals/trips/approve",
    response_model=BatchApprovalResponse,
    status_code=status.HTTP_200_OK,
    summary="Aprovar viagens em lote",
    description="Aprova de uma vez até 50 viagens selecionadas no Kanban. Só entram "
    "viagens do tenant em `aguardando_aprovacao`, de outro usuário e conformes; as demais "
    "voltam em `skipped` com o motivo, sem impedir as outras. Cada aprovação gera sua "
    "auditoria (com o mesmo `batch_id`) e a notificação ao dono. Se a auditoria falhar, "
    "nada é aprovado (`503`). Apenas `admin`.",
)
async def approve_trips_batch(
    body: BatchApprovalRequest,
    user: Approver,
    db: Session,
    audit: ApprovalAudit,
    notifier: Notifier,
    background: BackgroundTasks,
) -> BatchApprovalResponse:
    audit = RecordingAudit(audit)
    requested = list(dict.fromkeys(body.trip_ids))  # remove repetidos, mantém a ordem
    # Ordem estável no lock evita deadlock entre dois lotes concorrentes.
    locked = (
        await db.scalars(
            select(Trip)
            .where(Trip.tenant_id == user.tenant_id, Trip.id.in_(requested))
            .order_by(Trip.id)
            .with_for_update()
        )
    ).all()
    trips = {trip.id: trip for trip in locked}
    expenses = await _expenses_by_trip(db, user.tenant_id, list(trips))

    batch_id = uuid4()
    approved: list[Trip] = []
    skipped: list[BatchSkippedTrip] = []
    for trip_id in requested:
        trip = trips.get(trip_id)
        if trip is None:
            skipped.append(BatchSkippedTrip(
                trip_id=trip_id, code="nao_encontrada", reason="Viagem não encontrada"))
        elif trip.user_id == user.id:
            skipped.append(BatchSkippedTrip(
                trip_id=trip_id, code="propria_viagem",
                reason="O gestor não pode decidir a própria viagem"))
        elif trip.status != TripStatus.aguardando_aprovacao:
            skipped.append(BatchSkippedTrip(
                trip_id=trip_id, code="fora_da_fila",
                reason="Viagem não está aguardando aprovação"))
        elif (reason := _noncompliance_reason(expenses[trip_id])) is not None:
            skipped.append(BatchSkippedTrip(trip_id=trip_id, code="nao_conforme", reason=reason))
        else:
            await _apply_trip_decision(
                trip, TripStatus.aprovada, None, user, db, audit, batch_id=batch_id
            )
            approved.append(trip)

    if approved:
        await _commit_decision(db, audit)
        decided_by = await _approver_name(db, user)
        for trip in approved:
            await db.refresh(trip)
            snapshot = await _trip_snapshot(db, trip)
            if snapshot is not None:
                background.add_task(
                    notifier.trip_decided, snapshot,
                    approved=True, reason=None, decided_by=decided_by,
                )
    else:
        await db.rollback()  # libera os locks

    return BatchApprovalResponse(
        batch_id=batch_id,
        approved=await _trip_responses(db, approved),
        skipped=skipped,
    )


@router.post(
    "/trips/{trip_id}/reject",
    response_model=TripResponse,
    status_code=status.HTTP_200_OK,
    summary="Rejeitar viagem",
)
async def reject_trip(
    trip_id: UUID,
    body: RejectionRequest,
    user: Approver,
    db: Session,
    audit: ApprovalAudit,
    notifier: Notifier,
    background: BackgroundTasks,
) -> TripResponse:
    return await _decide_trip(
        trip_id, TripStatus.rejeitada, body.reason, user, db, audit, notifier, background
    )


async def _expense_for_decision(
    expense_id: UUID,
    user: AuthenticatedUser,
    db: AsyncSession,
) -> Expense:
    expense = await db.scalar(
        select(Expense)
        .options(selectinload(Expense.trip), selectinload(Expense.receipt))
        .where(Expense.id == expense_id, Expense.tenant_id == user.tenant_id)
        .with_for_update()
    )
    if expense is None or expense.trip is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Despesa não encontrada")
    if expense.trip.user_id == user.id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "O gestor não pode decidir despesa da própria viagem",
        )
    if expense.trip.status != TripStatus.aguardando_aprovacao:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Viagem não está aguardando aprovação",
        )
    if expense.status in {"aprovada", "rejeitada"}:
        raise HTTPException(status.HTTP_409_CONFLICT, "Despesa já decidida")
    return expense


async def _decide_expense(
    expense_id: UUID,
    decision: str,
    reason: str | None,
    user: AuthenticatedUser,
    db: AsyncSession,
    audit: ApprovalAuditCollection,
    notifier: ApprovalNotifier,
    background: BackgroundTasks,
) -> ExpenseResponse:
    audit = RecordingAudit(audit)
    expense = await _expense_for_decision(expense_id, user, db)
    before = _expense_audit_snapshot(expense)
    expense.status = decision
    await db.flush()
    after = _expense_audit_snapshot(expense)
    await _record_decision(
        db,
        audit,
        user_id=user.id,
        tenant_id=user.tenant_id,
        resource_type="expense",
        resource_id=expense.id,
        action="aprovacao" if decision == "aprovada" else "rejeicao",
        reason=reason,
        antes=before,
        depois=after,
    )
    await _commit_decision(db, audit)
    await db.refresh(expense)
    owner = await db.scalar(
        select(User).where(User.id == expense.trip.user_id, User.tenant_id == expense.tenant_id)
    )
    category = await db.get(ExpenseCategory, expense.category_id)
    if owner is not None:
        background.add_task(
            notifier.expense_decided,
            ExpenseSnapshot(
                id=expense.id,
                trip_id=expense.trip_id,
                tenant_id=expense.tenant_id,
                owner=_recipient(owner),
                category_name=category.name if category is not None else "Outros",
                amount=expense.amount,
                expense_date=expense.expense_date,
            ),
            approved=decision == "aprovada",
            reason=reason,
        )
    return _to_expense_response(expense)


@router.post(
    "/expenses/{expense_id}/approve",
    response_model=ExpenseResponse,
    status_code=status.HTTP_200_OK,
    summary="Aprovar despesa",
)
async def approve_expense(
    expense_id: UUID,
    user: Approver,
    db: Session,
    audit: ApprovalAudit,
    notifier: Notifier,
    background: BackgroundTasks,
) -> ExpenseResponse:
    return await _decide_expense(
        expense_id, "aprovada", None, user, db, audit, notifier, background
    )


@router.post(
    "/expenses/{expense_id}/reject",
    response_model=ExpenseResponse,
    status_code=status.HTTP_200_OK,
    summary="Rejeitar despesa",
)
async def reject_expense(
    expense_id: UUID,
    body: RejectionRequest,
    user: Approver,
    db: Session,
    audit: ApprovalAudit,
    notifier: Notifier,
    background: BackgroundTasks,
) -> ExpenseResponse:
    return await _decide_expense(
        expense_id, "rejeitada", body.reason, user, db, audit, notifier, background
    )


# =============================================================================
# S4-04: Registro de Despesas
# =============================================================================

async def _evaluate_policy(
    tenant_id: UUID,
    trip_id: UUID,
    category_id: UUID,
    category_name: str,
    amount: Decimal,
    expense_date: date,
    has_receipt: bool,
    db: AsyncSession,
    exclude_expense_id: UUID | None = None,
) -> tuple[str, list[str]]:
    policy = await db.scalar(
        select(ReimbursementPolicy)
        .options(selectinload(ReimbursementPolicy.rules))
        .where(
            ReimbursementPolicy.tenant_id == tenant_id,
            ReimbursementPolicy.ativa.is_(True),
        )
    )
    if not policy or not policy.rules:
        return "conforme", []

    other_expenses_query = select(Expense).options(selectinload(Expense.category)).where(
        Expense.trip_id == trip_id,
        Expense.tenant_id == tenant_id,
    )
    if exclude_expense_id is not None:
        other_expenses_query = other_expenses_query.where(Expense.id != exclude_expense_id)

    other_expenses = (await db.scalars(other_expenses_query)).all()

    rule_inputs = []
    for r in policy.rules:
        try:
            rule_inputs.append(RuleInput(category_id=r.category_id, tipo=RuleType(r.tipo.value), valor=r.valor))
        except ValueError:
            continue

    curr_input = ExpenseInput(
        category_id=category_id,
        category_name=category_name,
        amount=amount,
        expense_date=expense_date,
        has_receipt=has_receipt,
    )
    other_inputs = [
        ExpenseInput(
            category_id=e.category_id,
            category_name=e.category.name if e.category else "",
            amount=e.amount,
            expense_date=e.expense_date,
            has_receipt=e.has_receipt,
        )
        for e in other_expenses
    ]

    res = evaluate(curr_input, other_inputs, PolicyInput(tuple(rule_inputs)))
    return res.status.value, list(res.reasons)


@router.post("/trips/{trip_id}/expenses", status_code=status.HTTP_201_CREATED, **ENDPOINT_DOCS["create_expense"])
async def create_expense(
    trip_id: UUID,
    body: ExpenseCreate,
    response: Response,
    user: TenantUser,
    db: Session,
) -> ExpenseResponse:
    operation_key = body.idempotency_key or uuid4()
    trip = await db.scalar(
        select(Trip).where(Trip.id == trip_id, Trip.tenant_id == user.tenant_id)
    )
    if trip is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Viagem não encontrada")

    _owner_write_error(user, trip.user_id, "adicionar despesas")

    async def existing_idempotent_expense() -> Expense | None:
        return await db.scalar(
            select(Expense)
            .options(selectinload(Expense.receipt))
            .where(
                Expense.tenant_id == user.tenant_id,
                Expense.trip_id == trip.id,
                Expense.idempotency_key == operation_key,
            )
        )

    existing = await existing_idempotent_expense()
    if existing is not None:
        response.status_code = status.HTTP_200_OK
        response.headers["Idempotency-Replayed"] = "true"
        return _to_expense_response(existing)

    if trip.status != TripStatus.aberta:
        raise HTTPException(status.HTTP_409_CONFLICT, "Viagem encerrada")

    if body.expense_date < trip.start_date:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Data da despesa anterior ao início da viagem")

    category = await db.scalar(
        select(ExpenseCategory).where(
            ExpenseCategory.id == body.category_id,
            ExpenseCategory.tenant_id == user.tenant_id,
            ExpenseCategory.active.is_(True),
        )
    )
    if category is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Categoria inválida ou inativa")

    has_receipt = bool(body.object_key)
    if body.object_key:
        expected_prefix = f"{user.tenant_id}/receipts/"
        if not body.object_key.startswith(expected_prefix):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Chave da nota não pertence ao tenant")

        existing_receipt = await db.scalar(
            select(Receipt).where(Receipt.tenant_id == user.tenant_id, Receipt.object_key == body.object_key)
        )
        if existing_receipt is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, "Comprovante já vinculado a outra despesa")

    policy_status, policy_reasons = await _evaluate_policy(
        tenant_id=user.tenant_id,
        trip_id=trip.id,
        category_id=category.id,
        category_name=category.name,
        amount=body.amount,
        expense_date=body.expense_date,
        has_receipt=has_receipt,
        db=db,
    )

    expense = Expense(
        id=uuid4(),
        tenant_id=user.tenant_id,
        trip_id=trip.id,
        category_id=category.id,
        amount=body.amount,
        expense_date=body.expense_date,
        status="registrada",
        has_receipt=has_receipt,
        policy_status=policy_status,
        policy_reasons=policy_reasons,
        idempotency_key=operation_key,
    )
    db.add(expense)

    receipt = None
    if body.object_key:
        receipt = Receipt(
            id=uuid4(),
            tenant_id=user.tenant_id,
            expense_id=expense.id,
            object_key=body.object_key,
            ocr_status=ReceiptOcrStatus.pendente,
        )
        db.add(receipt)

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        existing = await existing_idempotent_expense()
        if existing is not None:
            response.status_code = status.HTTP_200_OK
            response.headers["Idempotency-Replayed"] = "true"
            return _to_expense_response(existing)
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Não foi possível registrar a despesa"
        ) from exc
    await db.refresh(expense)
    if receipt is not None and receipt.ocr_status == ReceiptOcrStatus.pendente:
        enqueue_receipt_ocr(
            receipt.id,
            tenant_id=user.tenant_id,
            ocr_status=receipt.ocr_status,
        )

    return _to_expense_response(expense, receipt_override=receipt)


# =============================================================================
# S4-05: Editar e Excluir Despesas
# =============================================================================

@router.patch("/expenses/{expense_id}", status_code=status.HTTP_200_OK, **ENDPOINT_DOCS["update_expense"])
async def update_expense(
    expense_id: UUID,
    body: ExpenseUpdate,
    user: TenantUser,
    db: Session,
) -> ExpenseResponse:
    expense = await db.scalar(
        select(Expense)
        .options(selectinload(Expense.receipt), selectinload(Expense.trip))
        .where(Expense.id == expense_id, Expense.tenant_id == user.tenant_id)
        .with_for_update(of=Expense)
    )
    if expense is None or expense.trip is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Despesa não encontrada")

    if expense.trip.user_id != user.id:
        if user.role in TRIP_READ_ALL_ROLES:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "Apenas o dono da viagem pode editar a despesa",
            )
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Despesa não encontrada")

    if expense.trip.status != TripStatus.aberta:
        raise HTTPException(status.HTTP_409_CONFLICT, "Viagem encerrada")

    new_cat_id = body.category_id or expense.category_id
    category = await db.scalar(
        select(ExpenseCategory).where(
            ExpenseCategory.id == new_cat_id,
            ExpenseCategory.tenant_id == user.tenant_id,
            ExpenseCategory.active.is_(True),
        )
    )
    if category is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Categoria inválida ou inativa")

    new_date = body.expense_date or expense.expense_date
    if new_date < expense.trip.start_date:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Data da despesa anterior ao início da viagem")

    new_amount = body.amount if body.amount is not None else expense.amount
    current_object_key = expense.receipt.object_key if expense.receipt is not None else None
    changed = (
        new_cat_id != expense.category_id
        or new_amount != expense.amount
        or new_date != expense.expense_date
        or (
            body.object_key is not None
            and body.object_key != current_object_key
        )
    )

    if body.object_key is not None:
        expected_prefix = f"{user.tenant_id}/receipts/"
        if not body.object_key.startswith(expected_prefix):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Chave da nota não pertence ao tenant")

        existing_receipt = await db.scalar(
            select(Receipt).where(
                Receipt.tenant_id == user.tenant_id,
                Receipt.object_key == body.object_key,
                Receipt.expense_id != expense.id,
            )
        )
        if existing_receipt is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, "Comprovante já vinculado a outra despesa")

        if expense.receipt is not None:
            if expense.receipt.object_key != body.object_key:
                expense.receipt.object_key = body.object_key
                expense.receipt.mongo_ref_id = None
                expense.receipt.ocr_status = ReceiptOcrStatus.pendente
                if expense.status in ("validado", "revisar"):
                    expense.status = "registrada"
        else:
            receipt = Receipt(
                id=uuid4(),
                tenant_id=user.tenant_id,
                expense_id=expense.id,
                object_key=body.object_key,
                ocr_status=ReceiptOcrStatus.pendente,
            )
            db.add(receipt)
            expense.receipt = receipt
        expense.has_receipt = True

    policy_status, policy_reasons = await _evaluate_policy(
        tenant_id=user.tenant_id,
        trip_id=expense.trip_id,
        category_id=category.id,
        category_name=category.name,
        amount=new_amount,
        expense_date=new_date,
        has_receipt=expense.has_receipt,
        db=db,
        exclude_expense_id=expense.id,
    )

    expense.category_id = new_cat_id
    expense.amount = new_amount
    expense.expense_date = new_date
    expense.policy_status = policy_status
    expense.policy_reasons = policy_reasons
    if changed and expense.status in {"aprovada", "rejeitada"}:
        expense.status = "registrada"

    current_receipt = expense.receipt
    await db.commit()
    await db.refresh(expense)
    if body.object_key is not None and current_receipt is not None:
        enqueue_receipt_ocr(
            current_receipt.id,
            tenant_id=user.tenant_id,
            ocr_status=current_receipt.ocr_status,
            force=True,
        )

    return _to_expense_response(expense, receipt_override=current_receipt)


@router.delete("/expenses/{expense_id}", status_code=status.HTTP_204_NO_CONTENT, **ENDPOINT_DOCS["delete_expense"])
async def delete_expense(
    expense_id: UUID,
    request: Request,
    user: TenantUser,
    db: Session,
) -> Response:
    expense = await db.scalar(
        select(Expense)
        .options(selectinload(Expense.receipt), selectinload(Expense.trip))
        .where(Expense.id == expense_id, Expense.tenant_id == user.tenant_id)
    )
    if expense is None or expense.trip is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Despesa não encontrada")

    if expense.trip.user_id != user.id:
        if user.role in TRIP_READ_ALL_ROLES:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "Apenas o dono da viagem pode excluir a despesa",
            )
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Despesa não encontrada")

    if expense.trip.status != TripStatus.aberta:
        raise HTTPException(status.HTTP_409_CONFLICT, "Viagem encerrada")

    receipt_key = None
    if expense.receipt is not None:
        receipt_key = expense.receipt.object_key
        await db.delete(expense.receipt)

    await db.delete(expense)
    await db.commit()

    # O objeto só sai do armazenamento depois do commit: se o banco falhar, a despesa
    # continua com a nota. Falha ao apagar não desfaz a exclusão; fica no log (sem a
    # chave, que é dado pessoal) para o objeto órfão ser removido depois.
    if receipt_key is not None:
        storage = getattr(request.app.state, "receipt_storage", None)
        if storage is None:
            logger.error("Despesa %s excluída, mas não há armazenamento para apagar a nota", expense_id)
        else:
            try:
                await asyncio.to_thread(storage.delete_receipt, user.tenant_id, receipt_key)
            except Exception as exc:
                logger.error(
                    "Despesa %s excluída, mas a nota não foi apagada do armazenamento (%s: %s)",
                    expense_id, type(exc).__name__, exc,
                )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
