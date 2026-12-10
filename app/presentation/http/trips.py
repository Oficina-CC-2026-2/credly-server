"""Endpoints do épico Viagens & Despesas (S4-02, S4-04, S4-05, S4-06, S4-07)."""
import asyncio
import logging
from datetime import date, datetime, timezone
from decimal import Decimal
from dataclasses import dataclass, field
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
from app.modules.expenses import antifraud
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
from app.presentation.http import trip_idempotency
from app.presentation.http.notifications import get_approval_notifier
from app.presentation.http.receipt_ownership import require_receipt_owner
from app.presentation.http.trip_schemas import (
    ENDPOINT_DOCS,
    CategoryTotal,
    DecidedBy,
    ExpenseCreate,
    ExpenseAntifraudResponse,
    ExpenseCorrectionResponse,
    ExpenseOcrCorrectionInput,
    ExpenseOcrEvidence,
    ExpenseOcrResponse,
    ExpenseResponse,
    ExpenseValues,
    RiskAlert,
    TripAntifraudSummary,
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


def _receipt_of(expense: Expense) -> Receipt | None:
    return expense.__dict__.get("receipt")


def _corrections_of(expense: Expense) -> list[ExpenseOcrCorrection]:
    return list(expense.__dict__.get("ocr_corrections") or [])


def _risk_alerts_of(receipt: Receipt | None, expense: Expense | None = None) -> list[dict]:
    """Sinais de risco da despesa: os gravados na nota, a leitura que falhou e a falta de nota."""
    if receipt is None:
        missing = antifraud.missing_receipt_alert(expense) if expense is not None else None
        return [missing] if missing is not None else []
    alerts = list(receipt.risk_alerts or [])
    if receipt.ocr_status in antifraud.UNREAD_OCR_STATUSES:
        alerts.append(antifraud.read_failed_alert())
    return alerts


def _blocking_alerts_of(expense: Expense) -> list[dict]:
    """Os sinais que exigem decisão do aprovador e tiram a viagem do lote (os informativos não)."""
    return [
        alert for alert in _risk_alerts_of(_receipt_of(expense), expense) if antifraud.is_blocking(alert)
    ]


def _requires_approver_review(expense: Expense, receipt: Receipt | None) -> bool:
    """Despesa ainda por decidir que o aprovador precisa olhar (correção, alerta ou revisão)."""
    if expense.status in {"aprovada", "rejeitada"}:
        return False
    return (
        expense.status == "revisao_aprovador"
        or bool(_corrections_of(expense))
        or any(antifraud.is_blocking(alert) for alert in _risk_alerts_of(receipt, expense))
    )


def _expense_audit_snapshot(expense: Expense) -> dict[str, object]:
    snapshot: dict[str, object] = {
        "id": expense.id,
        "trip_id": expense.trip_id,
        "status": expense.status,
        "amount": expense.amount,
    }
    # A trilha registra o que o aprovador tinha diante de si ao decidir.
    codes = [alert.get("code") for alert in _risk_alerts_of(_receipt_of(expense), expense)]
    if codes:
        snapshot["alertas_antifraude"] = codes
    if _corrections_of(expense):
        snapshot["correcoes_manuais"] = len(_corrections_of(expense))
    return snapshot


@dataclass
class AntifraudView:
    """Nomes que o bloco antifraude mostra: quem corrigiu e as categorias envolvidas."""

    authors: dict[UUID, DecidedBy] = field(default_factory=dict)
    categories: dict[UUID, str] = field(default_factory=dict)


async def _antifraud_view(
    db: AsyncSession, user: AuthenticatedUser, expenses: list[Expense]
) -> AntifraudView | None:
    """Prepara o bloco antifraude. Colaborador não recebe (None): ele não vê os sinais de risco."""
    if user.role == "colaborador":
        return None
    author_ids: set[UUID] = set()
    category_ids: set[UUID | None] = set()
    for expense in expenses:
        category_ids.add(expense.category_id)
        receipt = _receipt_of(expense)
        if receipt is not None:
            category_ids.add(receipt.ocr_extracted_category_id)
        for correction in _corrections_of(expense):
            author_ids.add(correction.corrected_by)
            for values in (correction.before_values, correction.after_values):
                category_ids.add(UUID(values["category_id"]))
    authors: dict[UUID, DecidedBy] = {}
    if author_ids:
        rows = await db.execute(
            select(User.id, User.name).where(
                User.tenant_id == user.tenant_id, User.id.in_(author_ids)
            )
        )
        authors = {user_id: DecidedBy(id=user_id, name=name) for user_id, name in rows.all()}
    categories = await antifraud.category_names(db, user.tenant_id, category_ids)
    return AntifraudView(authors=authors, categories=categories)


def _antifraud_response(
    exp: Expense, r: Receipt | None, view: AntifraudView
) -> ExpenseAntifraudResponse:
    def values(raw: dict[str, str]) -> ExpenseValues:
        category_id = UUID(raw["category_id"])
        return ExpenseValues(
            amount=Decimal(raw["amount"]),
            category_id=category_id,
            category_name=view.categories.get(category_id),
            expense_date=date.fromisoformat(raw["expense_date"]),
        )

    corrections = [
        ExpenseCorrectionResponse(
            corrected_by=view.authors.get(
                correction.corrected_by,
                DecidedBy(id=correction.corrected_by, name="Usuário removido"),
            ),
            corrected_at=correction.corrected_at,
            before=values(correction.before_values),
            after=values(correction.after_values),
        )
        for correction in _corrections_of(exp)
    ]
    evidence = None
    if r is not None and any((
        r.ocr_extracted_amount is not None,
        r.ocr_extracted_category_id is not None,
        r.ocr_extracted_date is not None,
        r.issuer_cnpj is not None,
        r.ocr_confidence is not None,
        r.nfce_access_key is not None,
    )):
        evidence = ExpenseOcrEvidence(
            source=r.ocr_source,
            amount=r.ocr_extracted_amount,
            category_id=r.ocr_extracted_category_id,
            category_name=view.categories.get(r.ocr_extracted_category_id),
            expense_date=r.ocr_extracted_date,
            issuer_cnpj=r.issuer_cnpj,
            confidence=r.ocr_confidence,
            nfce_access_key=r.nfce_access_key,
        )
    return ExpenseAntifraudResponse(
        requires_approver_review=_requires_approver_review(exp, r),
        risk_alerts=[
            RiskAlert.model_validate({**alert, "severity": antifraud.severity_of(alert)})
            for alert in _risk_alerts_of(r, exp)
        ],
        ocr=evidence,
        corrections=corrections,
    )


def _trip_antifraud_summary(expenses: list[Expense]) -> TripAntifraudSummary:
    to_review = sum(1 for e in expenses if _requires_approver_review(e, _receipt_of(e)))
    return TripAntifraudSummary(
        requires_approver_review=to_review > 0,
        expenses_to_review=to_review,
        corrected_expenses=sum(1 for e in expenses if _corrections_of(e)),
        risk_alert_count=sum(len(_blocking_alerts_of(e)) for e in expenses),
        informational_alert_count=sum(
            1
            for e in expenses
            for alert in _risk_alerts_of(_receipt_of(e), e)
            if not antifraud.is_blocking(alert)
        ),
    )


def _to_expense_response(
    exp: Expense,
    receipt_override: Receipt | None = None,
    view: AntifraudView | None = None,
) -> ExpenseResponse:
    rcpt = None
    ocr_st = None
    r = receipt_override if receipt_override is not None else exp.__dict__.get("receipt")
    if r is not None:
        rcpt = ReceiptResponse.model_validate(r)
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
        issuer_cnpj=exp.issuer_cnpj,
        idempotency_key=exp.idempotency_key,
        ocr_status=ocr_st,
        receipt=rcpt,
        antifraud=_antifraud_response(exp, r, view) if view is not None else None,
    )


async def _reload_expense(db: AsyncSession, expense: Expense) -> Expense:
    """Despesa atualizada do banco com a nota e as correções carregadas (para montar a resposta)."""
    return await db.scalar(
        select(Expense)
        .options(selectinload(Expense.receipt), selectinload(Expense.ocr_corrections))
        .where(Expense.id == expense.id, Expense.tenant_id == expense.tenant_id)
        .execution_options(populate_existing=True)
    )


def _validate_expense_date(expense_date: date, trip_start: date) -> None:
    if expense_date < trip_start:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Data da despesa anterior ao início da viagem",
        )
    if expense_date > antifraud.today_sao_paulo():
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Data da despesa não pode estar no futuro",
        )


async def _receipt_content_sha256(request: Request, tenant_id: UUID, object_key: str) -> str:
    """SHA-256 da nota, lido no servidor (ver ``antifraud.receipt_content_sha256``)."""
    try:
        return await asyncio.to_thread(
            antifraud.receipt_content_sha256,
            request.app.state.receipt_storage, tenant_id, object_key,
        )
    except antifraud.ReceiptFileMissing as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
    except antifraud.ReceiptFileRejected as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
    except antifraud.ReceiptStorageDown as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from None


DUPLICATE_RECEIPT_DETAIL = "Comprovante duplicado"


async def _reject_duplicate_file(
    db: AsyncSession, tenant_id: UUID, content_sha256: str, exclude_expense_id: UUID | None = None
) -> None:
    """Mesmo arquivo (SHA-256) já anexado a outra despesa da empresa: recusa com 409."""
    query = select(Receipt.id).where(
        Receipt.tenant_id == tenant_id, Receipt.content_sha256 == content_sha256
    )
    if exclude_expense_id is not None:
        query = query.where(Receipt.expense_id != exclude_expense_id)
    if await db.scalar(query.limit(1)) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, DUPLICATE_RECEIPT_DETAIL)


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
    response: Response,
    user: TenantUser,
    db: Session,
) -> TripResponse:
    key = body.idempotency_key

    async def replay(existing: Trip) -> TripResponse:
        # Mesmo corpo do 201 (TripResponse completo), com o estado atual da viagem.
        trip_idempotency.ensure_same_request(existing, body)
        response.status_code = status.HTTP_200_OK
        response.headers[trip_idempotency.REPLAYED_HEADER] = "true"
        return await _trip_response(db, existing)

    if key is not None:
        existing = await trip_idempotency.find_trip_by_key(db, user.tenant_id, user.id, key)
        if existing is not None:
            return await replay(existing)

    trip = Trip(
        id=uuid4(),
        tenant_id=user.tenant_id,
        user_id=user.id,
        origin_city=body.origin_city,
        start_date=body.start_date,
        end_date=None,
        status=TripStatus.aberta,
        idempotency_key=key,
    )
    db.add(trip)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        if key is None:
            raise
        # Dois envios simultâneos com a mesma chave: o outro commit venceu a restrição única.
        existing = await trip_idempotency.find_trip_by_key(db, user.tenant_id, user.id, key)
        if existing is None:
            raise HTTPException(
                status.HTTP_409_CONFLICT, trip_idempotency.CREATE_FAILED_DETAIL
            ) from None
        return await replay(existing)
    await db.refresh(trip)
    return await _trip_response(db, trip)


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
            status.HTTP_422_UNPROCESSABLE_CONTENT, "`from` deve ser anterior ou igual a `to`"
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
            .options(
                selectinload(Expense.receipt),
                selectinload(Expense.category),
                selectinload(Expense.ocr_corrections),
            )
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
    view = await _antifraud_view(db, user, list(expenses))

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
        expenses=[_to_expense_response(e, view=view) for e in expenses],
        totals_by_category=totals_by_cat,
        total=total_amount,
        antifraud=_trip_antifraud_summary(list(expenses)) if view is not None else None,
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
        .options(selectinload(Expense.receipt), selectinload(Expense.ocr_corrections))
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
    _validate_expense_date(body.expense_date, trip.start_date)

    category_id = await db.scalar(
        select(ExpenseCategory.id).where(
            ExpenseCategory.id == body.category_id,
            ExpenseCategory.tenant_id == user.tenant_id,
            ExpenseCategory.active.is_(True),
        )
    )
    if category_id is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Categoria inválida ou inativa")

    before = {
        "amount": str(expense.amount),
        "category_id": str(expense.category_id),
        "expense_date": expense.expense_date.isoformat(),
    }
    amount = body.amount.quantize(Decimal("0.01"))
    expense.amount = amount
    expense.category_id = category_id
    expense.expense_date = body.expense_date
    if body.issuer_cnpj is not None:  # digitado: prevalece; a divergência com o lido vira alerta
        expense.issuer_cnpj = body.issuer_cnpj
    # Correção do próprio colaborador nunca valida a despesa: ela segue para o aprovador, com
    # os valores antes e depois. Só o admin (que é quem decide) confirma direto.
    expense.status = "validado" if user.role == "admin" else "revisao_aprovador"
    await revalidate_expense(db, expense)
    if expense.receipt is not None:
        await antifraud.refresh_divergence_alerts(db, expense, expense.receipt)
    correction = ExpenseOcrCorrection(
        tenant_id=expense.tenant_id,
        expense_id=expense.id,
        corrected_by=user.id,
        before_values=before,
        after_values={
            "amount": str(expense.amount),
            "category_id": str(expense.category_id),
            "expense_date": expense.expense_date.isoformat(),
        },
    )
    expense.ocr_corrections.append(correction)

    receipt = expense.receipt
    await db.commit()
    return _to_expense_response(
        expense,
        receipt_override=receipt,
        view=await _antifraud_view(db, user, [expense]),
    )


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

    # Dia de São Paulo, não o do contêiner (UTC): às 22h de 09/12 em SP já é 10/12 em UTC.
    end_date = body.end_date or antifraud.today_sao_paulo()
    if end_date < trip.start_date:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Data de término anterior ao início da viagem")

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
UNDECIDED_FLAGGED_EXPENSE_DETAIL = (
    "Há despesa com correção manual ou alerta antifraude sem decisão do gestor; "
    "aprove ou rejeite cada uma antes de decidir a viagem"
)


CORRECTED_EXPENSE_REASON = "Há despesa com correção manual do colaborador"
RISK_ALERT_REASON = "Há despesa com alerta antifraude"
AWAITING_APPROVER_REASON = "Há despesa aguardando decisão explícita do gestor"


def _noncompliance_reason(expenses: list[Expense]) -> str | None:
    if any(e.status == "rejeitada" for e in expenses):
        return REJECTED_EXPENSE_REASON
    # Antifraude: correção manual e alerta de risco tiram a viagem do lote; só o gestor decide.
    if any(_corrections_of(e) for e in expenses):
        return CORRECTED_EXPENSE_REASON
    if any(_blocking_alerts_of(e) for e in expenses):
        return RISK_ALERT_REASON
    if any(e.status == "revisao_aprovador" for e in expenses):
        return AWAITING_APPROVER_REASON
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
    has_correction = (
        select(ExpenseOcrCorrection.id)
        .where(
            ExpenseOcrCorrection.expense_id == Expense.id,
            ExpenseOcrCorrection.tenant_id == Expense.tenant_id,
        )
        .exists()
    )
    has_risk_alert = (
        select(Receipt.id)
        .where(
            Receipt.expense_id == Expense.id,
            Receipt.tenant_id == Expense.tenant_id,
            or_(
                func.json_array_length(Receipt.risk_alerts) > 0,
                Receipt.ocr_status.in_(tuple(antifraud.UNREAD_OCR_STATUSES)),
            ),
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
                Expense.status.in_((
                    "rejeitada", "revisar", "processando", "revisao_aprovador"
                )),
                ocr_running,
                has_correction,
                has_risk_alert,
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
            .options(
                selectinload(Expense.receipt),
                selectinload(Expense.ocr_corrections),
            )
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
    "Viagem com despesa corrigida pelo colaborador ou com alerta antifraude nunca é "
    "`compliant`; `antifraud` resume os sinais de risco da viagem. Apenas `admin`.",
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
            antifraud=_trip_antifraud_summary(trip_expenses),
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
    """Aprovação individual da viagem. Mesma regra do lote para despesa rejeitada (409) e, além
    dela, exige decisão por despesa (aprovar ou rejeitar) quando há correção manual ou alerta."""
    expenses = (
        await db.scalars(
            select(Expense)
            .options(
                selectinload(Expense.receipt),
                selectinload(Expense.ocr_corrections),
            )
            .where(
                Expense.trip_id == trip.id,
                Expense.tenant_id == trip.tenant_id,
            )
        )
    ).all()
    if any(expense.status == "rejeitada" for expense in expenses):
        await db.rollback()  # libera o lock da viagem
        raise HTTPException(status.HTTP_409_CONFLICT, REJECTED_EXPENSE_REASON)
    if any(_requires_approver_review(e, _receipt_of(e)) for e in expenses):
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, UNDECIDED_FLAGGED_EXPENSE_DETAIL)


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
    "lote: `Há despesa rejeitada`); nesse caso rejeite a viagem para o colaborador corrigi-la. "
    "Também `409` enquanto houver despesa com correção manual ou alerta antifraude sem decisão: "
    "aprove ou rejeite cada uma (`/expenses/{id}/approve` ou `/reject`) e só então decida a viagem.",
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
    "viagens do tenant em `aguardando_aprovacao`, de outro usuário e conformes (viagem com "
    "despesa corrigida pelo colaborador ou com alerta antifraude é ignorada, nunca aprovada "
    "em lote); as demais voltam em `skipped` com o motivo, sem impedir as outras. Cada aprovação gera sua "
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
        .options(
            selectinload(Expense.trip),
            selectinload(Expense.receipt),
            selectinload(Expense.ocr_corrections),
        )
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
    decided = await _reload_expense(db, expense)
    return _to_expense_response(decided, view=await _antifraud_view(db, user, [decided]))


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
    request: Request,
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
    trip_pk = trip.id  # depois de um rollback o objeto expira e não pode mais ser lido aqui

    async def existing_idempotent_expense() -> Expense | None:
        return await db.scalar(
            select(Expense)
            .options(selectinload(Expense.receipt))
            .where(
                Expense.tenant_id == user.tenant_id,
                Expense.trip_id == trip_pk,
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

    _validate_expense_date(body.expense_date, trip.start_date)

    category = await db.scalar(
        select(ExpenseCategory).where(
            ExpenseCategory.id == body.category_id,
            ExpenseCategory.tenant_id == user.tenant_id,
            ExpenseCategory.active.is_(True),
        )
    )
    if category is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Categoria inválida ou inativa")

    has_receipt = bool(body.object_key)
    content_sha256 = None
    if body.object_key:
        expected_prefix = f"{user.tenant_id}/receipts/"
        if not body.object_key.startswith(expected_prefix):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Chave da nota não pertence ao tenant")
        require_receipt_owner(request, user, body.object_key)

        existing_receipt = await db.scalar(
            select(Receipt).where(Receipt.tenant_id == user.tenant_id, Receipt.object_key == body.object_key)
        )
        if existing_receipt is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, "Comprovante já vinculado a outra despesa")

        # Antifraude: o mesmo arquivo (conteúdo) não vira duas despesas da empresa, mesmo com
        # outra object_key, em outra viagem ou de outro colaborador.
        content_sha256 = await _receipt_content_sha256(request, user.tenant_id, body.object_key)
        await _reject_duplicate_file(db, user.tenant_id, content_sha256)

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
        issuer_cnpj=body.issuer_cnpj,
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
            content_sha256=content_sha256,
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
        if content_sha256 is not None:  # dois envios do mesmo arquivo ao mesmo tempo
            await _reject_duplicate_file(db, user.tenant_id, content_sha256)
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

    return _to_expense_response(
        expense, receipt_override=receipt, view=await _antifraud_view(db, user, [expense])
    )


# =============================================================================
# S4-05: Editar e Excluir Despesas
# =============================================================================

@router.patch("/expenses/{expense_id}", status_code=status.HTTP_200_OK, **ENDPOINT_DOCS["update_expense"])
async def update_expense(
    expense_id: UUID,
    body: ExpenseUpdate,
    request: Request,
    user: TenantUser,
    db: Session,
) -> ExpenseResponse:
    expense = await db.scalar(
        select(Expense)
        .options(
            selectinload(Expense.receipt),
            selectinload(Expense.trip),
            selectinload(Expense.ocr_corrections),
        )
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
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Categoria inválida ou inativa")

    new_date = body.expense_date or expense.expense_date
    if new_date < expense.trip.start_date:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Data da despesa anterior ao início da viagem")
    if new_date != expense.expense_date and new_date > antifraud.today_sao_paulo():
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "Data da despesa não pode estar no futuro"
        )

    new_amount = body.amount if body.amount is not None else expense.amount
    current_object_key = expense.receipt.object_key if expense.receipt is not None else None
    receipt_replaced = body.object_key is not None and body.object_key != current_object_key
    issuer_cnpj_changed = body.issuer_cnpj is not None and body.issuer_cnpj != expense.issuer_cnpj
    values_changed = (
        new_cat_id != expense.category_id
        or new_amount != expense.amount
        or new_date != expense.expense_date
    )
    changed = values_changed or receipt_replaced or issuer_cnpj_changed
    before = {
        "amount": str(expense.amount),
        "category_id": str(expense.category_id),
        "expense_date": expense.expense_date.isoformat(),
    }

    new_content_sha256 = None
    if body.object_key is not None:
        expected_prefix = f"{user.tenant_id}/receipts/"
        if not body.object_key.startswith(expected_prefix):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Chave da nota não pertence ao tenant")
        if receipt_replaced:
            # Só anexa a nota quem recebeu a chave (S6-01, recomendação 2): sem isso, o colaborador B
            # anexaria por PATCH o objeto que A enviou.
            require_receipt_owner(request, user, body.object_key)

        existing_receipt = await db.scalar(
            select(Receipt).where(
                Receipt.tenant_id == user.tenant_id,
                Receipt.object_key == body.object_key,
                Receipt.expense_id != expense.id,
            )
        )
        if existing_receipt is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, "Comprovante já vinculado a outra despesa")

        if receipt_replaced:
            new_content_sha256 = await _receipt_content_sha256(
                request, user.tenant_id, body.object_key
            )
            await _reject_duplicate_file(
                db, user.tenant_id, new_content_sha256, exclude_expense_id=expense.id
            )

        if expense.receipt is not None:
            if expense.receipt.object_key != body.object_key:
                # Nota nova: o que a anterior tinha (leitura, alertas, hash) deixa de valer.
                await antifraud.unflag_duplicates_of(db, user.tenant_id, expense.id)
                # O CNPJ da despesa (exportação contábil) que veio da leitura da nota anterior vai
                # embora com ela; o que o colaborador digitou continua valendo.
                if expense.issuer_cnpj == expense.receipt.issuer_cnpj:
                    expense.issuer_cnpj = None
                antifraud.reset_receipt_evidence(expense.receipt)
                expense.receipt.content_sha256 = new_content_sha256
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
                content_sha256=new_content_sha256,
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
    if issuer_cnpj_changed:  # digitado: prevalece; se a nota diz outro, vira o alerta divergencia_cnpj
        expense.issuer_cnpj = body.issuer_cnpj
    if changed and expense.status in {"aprovada", "rejeitada"}:
        expense.status = "registrada"

    # Mudar o valor, a categoria ou a data de uma despesa que a nota já confirmou é uma
    # correção: fica registrada (antes e depois), reabre a revisão do aprovador e refaz as
    # divergências com a leitura da nota. Nunca volta a "validado" sozinha.
    receipt_now = expense.receipt
    if (
        values_changed
        and not receipt_replaced
        and receipt_now is not None
        and receipt_now.ocr_status == ReceiptOcrStatus.concluido
        and antifraud.has_ocr_evidence(receipt_now)
        and expense.status != "revisar"
    ):
        expense.status = "revisao_aprovador"
        await antifraud.refresh_divergence_alerts(db, expense, receipt_now)
        expense.ocr_corrections.append(ExpenseOcrCorrection(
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

    if (
        issuer_cnpj_changed
        and not receipt_replaced
        and not values_changed
        and receipt_now is not None
        and antifraud.has_ocr_evidence(receipt_now)
    ):
        await antifraud.refresh_divergence_alerts(db, expense, receipt_now)

    current_receipt = expense.receipt
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        if new_content_sha256 is not None:  # mesmo arquivo anexado em paralelo
            await _reject_duplicate_file(
                db, user.tenant_id, new_content_sha256, exclude_expense_id=expense_id
            )
        raise
    expense = await _reload_expense(db, expense)
    if body.object_key is not None and current_receipt is not None:
        enqueue_receipt_ocr(
            current_receipt.id,
            tenant_id=user.tenant_id,
            ocr_status=current_receipt.ocr_status,
            force=True,
        )

    return _to_expense_response(
        expense,
        receipt_override=current_receipt,
        view=await _antifraud_view(db, user, [expense]),
    )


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
        await antifraud.unflag_duplicates_of(db, user.tenant_id, expense.id)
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
