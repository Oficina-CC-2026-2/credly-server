"""Lotes de pagamento e exportação contábil de reembolsos aprovados.

Ciclo financeiro depois da aprovação: a viagem aprovada nasce ``pendente`` (coluna
``trip.payment_status``, separada do enum de aprovação), o financeiro a agrupa num lote
(``em_lote``) e liquida o lote como ``paga`` ou ``falhou``. Uma viagem pertence a no máximo um lote
ativo (índice único parcial). Toda mutação grava a trilha de auditoria antes do commit, como na
aprovação: sem trilha, o pagamento não é alterado.
"""
from __future__ import annotations

import csv
import io
import json
import logging
from collections.abc import AsyncIterator
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Literal, NoReturn
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.approval_audit import RecordingAudit
from app.application.notifications import ApprovalNotifier, PaymentSnapshot, Recipient
from app.core.middleware.tenant_context import tenant_context
from app.db.mongo.collections import ApprovalAuditCollection, get_approval_audit_collection
from app.db.postgres.models import (
    Expense,
    ExpenseCategory,
    PaymentBatch,
    PaymentBatchTrip,
    PaymentStatus,
    Trip,
    TripStatus,
    User,
)
from app.db.session import async_session_factory
from app.domain.auth import AuthenticatedUser
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.notifications import get_approval_notifier


router = APIRouter(prefix="/payments", tags=["Pagamentos e contabilidade"])

Reference = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
FailureReason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
BatchStatus = Literal["em_lote", "paga", "falhou"]
MAX_BATCH_TRIPS = 100
CLOCK_SKEW = timedelta(minutes=5)
ZERO = Decimal("0.00")


async def session(request: Request) -> AsyncSession:
    # Mesma regra de trips.py: sessão com RLS (api_user + app.current_tenant); os testes injetam
    # outro factory em `app.state.tenant_sessions` ou sobrescrevem esta dependência.
    session_maker = getattr(request.app.state, "tenant_sessions", None) or async_session_factory
    async with session_maker() as database:
        yield database


Session = Annotated[AsyncSession, Depends(session)]


async def require_tenant_user(
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
) -> AuthenticatedUser:
    if user.tenant_id is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Perfil sem tenant")
    token = tenant_context.set(str(user.tenant_id))
    try:
        yield user
    finally:
        tenant_context.reset(token)


TenantUser = Annotated[AuthenticatedUser, Depends(require_tenant_user)]


async def require_financial(user: TenantUser) -> AuthenticatedUser:
    if user.role != "financeiro":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Apenas o financeiro pode operar pagamentos")
    return user


async def require_financial_reader(user: TenantUser) -> AuthenticatedUser:
    if user.role not in {"financeiro", "admin"}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Perfil sem acesso financeiro")
    return user


FinancialUser = Annotated[AuthenticatedUser, Depends(require_financial)]
FinancialReader = Annotated[AuthenticatedUser, Depends(require_financial_reader)]
Notifier = Annotated[ApprovalNotifier, Depends(get_approval_notifier)]


def get_payment_audit_collection() -> ApprovalAuditCollection:
    return get_approval_audit_collection()


PaymentAudit = Annotated[ApprovalAuditCollection, Depends(get_payment_audit_collection)]


# ----------------------------------------------------------------------------- schemas


class BatchCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "trip_ids": ["6f1c2a8e-3b4d-4c5e-9f60-7a8b9c0d1e2f"]
    }]})

    trip_ids: list[UUID] = Field(min_length=1, max_length=MAX_BATCH_TRIPS)

    @field_validator("trip_ids")
    @classmethod
    def unique_trip_ids(cls, value: list[UUID]) -> list[UUID]:
        if len(value) != len(set(value)):
            raise ValueError("trip_ids não pode conter itens repetidos")
        return value


class BatchSettlement(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "paid_at": "2026-12-09T14:30:00-03:00",
        "reference": "PIX-E2E-20261209-00042",
    }]})

    paid_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    reference: Reference

    @field_validator("paid_at")
    @classmethod
    def valid_paid_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("paid_at deve incluir fuso horário")
        if value > datetime.now(timezone.utc) + CLOCK_SKEW:
            raise ValueError("paid_at não pode estar no futuro")
        return value


class BatchFailure(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "reason": "Banco rejeitou a chave PIX"
    }]})

    reason: FailureReason


class BatchTripResponse(BaseModel):
    trip_id: UUID
    owner_id: UUID
    owner_name: str
    origin_city: str
    amount: Decimal
    approved_at: datetime | None
    approved_by_user_id: UUID | None
    payment_status: PaymentStatus


class BatchResponse(BaseModel):
    id: UUID
    status: PaymentStatus
    created_by_user_id: UUID
    created_by_name: str | None
    created_at: datetime
    total: Decimal
    paid_at: datetime | None
    payment_reference: str | None
    paid_by_user_id: UUID | None
    paid_by_name: str | None
    failed_at: datetime | None
    failure_reason: str | None
    trips: list[BatchTripResponse]


class BatchListResponse(BaseModel):
    items: list[BatchResponse]
    page: int
    page_size: int
    total: int


class TripPaymentResponse(BaseModel):
    trip_id: UUID
    owner_id: UUID
    owner_name: str
    origin_city: str
    total: Decimal
    approved_at: datetime | None
    approved_by_user_id: UUID | None
    approved_by_name: str | None
    payment_status: PaymentStatus
    batch_id: UUID | None
    batch_status: PaymentStatus | None
    paid_at: datetime | None
    payment_reference: str | None
    paid_by_user_id: UUID | None
    paid_by_name: str | None
    failure_reason: str | None


class TripPaymentListResponse(BaseModel):
    items: list[TripPaymentResponse]
    page: int
    page_size: int
    total: int


class AccountingExpense(BaseModel):
    cost_center: str | None
    category: str
    employee: str
    issuer_cnpj: str | None
    expense_date: date
    amount: str
    trip_id: UUID
    trip_origin: str
    batch_id: UUID | None
    payment_status: PaymentStatus


# ----------------------------------------------------------------------------- helpers


async def _refuse(db: AsyncSession, code: int, detail: str) -> NoReturn:
    await db.rollback()  # libera os locks das linhas lidas com FOR UPDATE
    raise HTTPException(code, detail)


def _payment_status(trip: Trip) -> PaymentStatus:
    """Viagem aprovada sem situação (UPDATE fora do ORM) conta como pendente."""
    return trip.payment_status or PaymentStatus.pendente


def _money(value: object) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"))


async def _trip_totals(db: AsyncSession, tenant_id: UUID, trip_ids: list[UUID]) -> dict[UUID, Decimal]:
    """Valor a reembolsar por viagem: despesas não rejeitadas."""
    if not trip_ids:
        return {}
    rows = await db.execute(
        select(Expense.trip_id, func.coalesce(func.sum(Expense.amount), 0))
        .where(
            Expense.tenant_id == tenant_id,
            Expense.trip_id.in_(trip_ids),
            Expense.status != "rejeitada",
        )
        .group_by(Expense.trip_id)
    )
    return {trip_id: _money(total) for trip_id, total in rows.all()}


async def _user_names(db: AsyncSession, tenant_id: UUID, user_ids: set[UUID | None]) -> dict[UUID, str]:
    wanted = {user_id for user_id in user_ids if user_id is not None}
    if not wanted:
        return {}
    rows = await db.execute(select(User.id, User.name).where(User.tenant_id == tenant_id, User.id.in_(wanted)))
    return dict(rows.all())


async def _latest_batches(
    db: AsyncSession, tenant_id: UUID, trip_ids: list[UUID]
) -> dict[UUID, PaymentBatch]:
    """Lote mais recente de cada viagem (o ativo, se houver)."""
    if not trip_ids:
        return {}
    rows = (
        await db.execute(
            select(PaymentBatchTrip, PaymentBatch)
            .join(
                PaymentBatch,
                (PaymentBatch.id == PaymentBatchTrip.batch_id)
                & (PaymentBatch.tenant_id == PaymentBatchTrip.tenant_id),
            )
            .where(
                PaymentBatchTrip.tenant_id == tenant_id,
                PaymentBatchTrip.trip_id.in_(trip_ids),
            )
            .order_by(
                PaymentBatchTrip.active.desc(),
                PaymentBatchTrip.created_at.desc(),
                PaymentBatchTrip.id.desc(),
            )
        )
    ).all()
    result: dict[UUID, PaymentBatch] = {}
    for item, batch in rows:
        result.setdefault(item.trip_id, batch)
    return result


async def _batch_responses(
    db: AsyncSession, tenant_id: UUID, batches: list[PaymentBatch]
) -> list[BatchResponse]:
    """Monta os lotes com as viagens em consultas fixas (sem N+1 por lote)."""
    if not batches:
        return []
    by_id = {batch.id: batch for batch in batches}
    rows = (
        await db.execute(
            select(PaymentBatchTrip, Trip, User)
            .join(
                Trip,
                (Trip.id == PaymentBatchTrip.trip_id) & (Trip.tenant_id == PaymentBatchTrip.tenant_id),
            )
            .join(User, (User.id == Trip.user_id) & (User.tenant_id == Trip.tenant_id))
            .where(
                PaymentBatchTrip.tenant_id == tenant_id,
                PaymentBatchTrip.batch_id.in_(list(by_id)),
            )
            .order_by(Trip.created_at, Trip.id)
        )
    ).all()
    trips_by_batch: dict[UUID, list[BatchTripResponse]] = {batch_id: [] for batch_id in by_id}
    for item, trip, owner in rows:
        trips_by_batch[item.batch_id].append(BatchTripResponse(
            trip_id=trip.id,
            owner_id=owner.id,
            owner_name=owner.name,
            origin_city=trip.origin_city,
            amount=item.amount,
            approved_at=trip.approved_at,
            approved_by_user_id=trip.decided_by_user_id,
            # Situação da viagem dentro deste lote: a viagem de um lote que falhou e voltou a
            # outro lote já tem outra situação, mas neste lote continua "falhou".
            payment_status=by_id[item.batch_id].status,
        ))
    names = await _user_names(
        db,
        tenant_id,
        {batch.created_by_user_id for batch in batches} | {batch.paid_by_user_id for batch in batches},
    )
    return [
        BatchResponse(
            id=batch.id,
            status=batch.status,
            created_by_user_id=batch.created_by_user_id,
            created_by_name=names.get(batch.created_by_user_id),
            created_at=batch.created_at,
            total=sum((trip.amount for trip in trips_by_batch[batch.id]), ZERO),
            paid_at=batch.paid_at,
            payment_reference=batch.payment_reference,
            paid_by_user_id=batch.paid_by_user_id,
            paid_by_name=names.get(batch.paid_by_user_id) if batch.paid_by_user_id else None,
            failed_at=batch.failed_at,
            failure_reason=batch.failure_reason,
            trips=trips_by_batch[batch.id],
        )
        for batch in batches
    ]


async def _trip_payment_responses(
    db: AsyncSession, tenant_id: UUID, trips: list[Trip]
) -> list[TripPaymentResponse]:
    if not trips:
        return []
    trip_ids = [trip.id for trip in trips]
    totals = await _trip_totals(db, tenant_id, trip_ids)
    batches = await _latest_batches(db, tenant_id, trip_ids)
    names = await _user_names(
        db,
        tenant_id,
        {trip.user_id for trip in trips}
        | {trip.decided_by_user_id for trip in trips}
        | {batch.paid_by_user_id for batch in batches.values()},
    )
    responses = []
    for trip in trips:
        batch = batches.get(trip.id)
        responses.append(TripPaymentResponse(
            trip_id=trip.id,
            owner_id=trip.user_id,
            owner_name=names.get(trip.user_id, ""),
            origin_city=trip.origin_city,
            total=totals.get(trip.id, ZERO),
            approved_at=trip.approved_at,
            approved_by_user_id=trip.decided_by_user_id,
            approved_by_name=names.get(trip.decided_by_user_id) if trip.decided_by_user_id else None,
            payment_status=_payment_status(trip),
            batch_id=batch.id if batch is not None else None,
            batch_status=batch.status if batch is not None else None,
            paid_at=batch.paid_at if batch is not None else None,
            payment_reference=batch.payment_reference if batch is not None else None,
            paid_by_user_id=batch.paid_by_user_id if batch is not None else None,
            paid_by_name=(
                names.get(batch.paid_by_user_id)
                if batch is not None and batch.paid_by_user_id is not None
                else None
            ),
            failure_reason=batch.failure_reason if batch is not None else None,
        ))
    return responses


def _trip_audit(
    user: AuthenticatedUser,
    trip_id: UUID,
    batch_id: UUID,
    action: str,
    before: PaymentStatus,
    after: PaymentStatus,
    reason: str | None = None,
    **extra: object,
) -> dict[str, object]:
    return {
        "user_id": user.id,
        "tenant_id": user.tenant_id,
        "resource_type": "trip",
        "resource_id": trip_id,
        "action": action,
        "reason": reason,
        "antes": {"payment_status": before.value},
        "depois": {"payment_status": after.value, "payment_batch_id": str(batch_id), **extra},
        "batch_id": str(batch_id),
    }


async def _record_and_commit(
    db: AsyncSession,
    audit: RecordingAudit,
    entries: list[dict[str, object]],
) -> None:
    """Trilha antes do commit: se qualquer gravação falhar, nada é efetivado e o que já foi
    gravado é compensado."""
    try:
        for fields in entries:
            await audit.record(**fields)
    except Exception:
        await db.rollback()
        await audit.compensate()
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Trilha de auditoria indisponível; o pagamento não foi alterado",
        ) from None
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        await audit.compensate()
        raise


# ----------------------------------------------------------------------------- lotes


@router.post(
    "/batches",
    response_model=BatchResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Criar lote de pagamento",
    description="Apenas `financeiro`. Agrupa viagens **aprovadas** do tenant, ainda `pendente` "
    "ou com pagamento `falhou`, em um lote `em_lote`. `409` se alguma viagem não existe no "
    "tenant, não está aprovada, já está em lote ativo ou paga, ou não tem valor a reembolsar; "
    "`403` se alguma for do próprio financeiro (quem paga não paga o próprio reembolso). Nada "
    "é criado se qualquer viagem falhar.",
    responses={
        403: {"description": "Não é financeiro, ou o lote inclui viagem do próprio usuário"},
        409: {"description": "Viagem indisponível para pagamento"},
        503: {"description": "Trilha de auditoria indisponível"},
    },
)
async def create_batch(
    body: BatchCreate,
    user: FinancialUser,
    db: Session,
    audit_collection: PaymentAudit,
) -> BatchResponse:
    trips = list((
        await db.scalars(
            select(Trip)
            .where(Trip.tenant_id == user.tenant_id, Trip.id.in_(body.trip_ids))
            .order_by(Trip.id)  # ordem estável nos locks evita deadlock entre dois lotes
            .with_for_update()
        )
    ).all())
    if any(trip.user_id == user.id for trip in trips):
        await _refuse(db, status.HTTP_403_FORBIDDEN, "O financeiro não pode pagar a própria viagem")

    totals = await _trip_totals(db, user.tenant_id, body.trip_ids)
    in_active_batch = set(
        await db.scalars(
            select(PaymentBatchTrip.trip_id).where(
                PaymentBatchTrip.tenant_id == user.tenant_id,
                PaymentBatchTrip.trip_id.in_(body.trip_ids),
                PaymentBatchTrip.active.is_(True),
            )
        )
    )
    found = {trip.id for trip in trips}
    unavailable = [trip_id for trip_id in body.trip_ids if trip_id not in found]
    unavailable.extend(
        trip.id
        for trip in trips
        if trip.status != TripStatus.aprovada
        or _payment_status(trip) not in {PaymentStatus.pendente, PaymentStatus.falhou}
        or trip.id in in_active_batch
        or totals.get(trip.id, ZERO) <= 0
    )
    if unavailable:
        ids = ", ".join(str(item) for item in dict.fromkeys(unavailable))
        await _refuse(db, status.HTTP_409_CONFLICT, f"Viagens indisponíveis para pagamento: {ids}")

    batch = PaymentBatch(
        id=uuid4(),
        tenant_id=user.tenant_id,
        status=PaymentStatus.em_lote,
        created_by_user_id=user.id,
    )
    db.add(batch)
    entries: list[dict[str, object]] = []
    before: dict[str, str] = {}
    for trip in trips:
        previous = _payment_status(trip)
        before[str(trip.id)] = previous.value
        trip.payment_status = PaymentStatus.em_lote
        db.add(PaymentBatchTrip(
            tenant_id=user.tenant_id,
            batch_id=batch.id,
            trip_id=trip.id,
            amount=totals[trip.id],
            active=True,
        ))
        entries.append(_trip_audit(
            user, trip.id, batch.id, "pagamento_em_lote", previous, PaymentStatus.em_lote,
            amount=str(totals[trip.id]),
        ))
    try:
        await db.flush()
    except IntegrityError:
        # Corrida com outro lote: o índice único parcial é a trava final.
        await _refuse(
            db, status.HTTP_409_CONFLICT, "Uma das viagens já pertence a um lote de pagamento ativo"
        )
    entries.insert(0, {
        "user_id": user.id,
        "tenant_id": user.tenant_id,
        "resource_type": "payment_batch",
        "resource_id": batch.id,
        "action": "criacao",
        "reason": None,
        "antes": {"trip_payment_statuses": before},
        "depois": {
            "status": PaymentStatus.em_lote.value,
            "trip_ids": [str(trip.id) for trip in trips],
            "total": str(sum((totals[trip.id] for trip in trips), ZERO)),
            "created_by_user_id": str(user.id),
        },
    })
    await _record_and_commit(db, RecordingAudit(audit_collection), entries)
    await db.refresh(batch)
    return (await _batch_responses(db, user.tenant_id, [batch]))[0]


@router.get(
    "/batches",
    response_model=BatchListResponse,
    summary="Listar lotes de pagamento",
    description="`financeiro` e `admin` (leitura). Mais recentes primeiro; filtro opcional por `status`.",
)
async def list_batches(
    user: FinancialReader,
    db: Session,
    page: int = Query(1, ge=1, le=100_000),
    page_size: int = Query(20, ge=1, le=100),
    batch_status: BatchStatus | None = Query(None, alias="status"),
) -> BatchListResponse:
    filters = [PaymentBatch.tenant_id == user.tenant_id]
    if batch_status is not None:
        filters.append(PaymentBatch.status == PaymentStatus(batch_status))
    total = await db.scalar(select(func.count(PaymentBatch.id)).where(*filters)) or 0
    batches = list((
        await db.scalars(
            select(PaymentBatch)
            .where(*filters)
            .order_by(PaymentBatch.created_at.desc(), PaymentBatch.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all())
    return BatchListResponse(
        items=await _batch_responses(db, user.tenant_id, batches),
        page=page,
        page_size=page_size,
        total=total,
    )


async def _tenant_batch(batch_id: UUID, tenant_id: UUID, db: AsyncSession, *, lock: bool) -> PaymentBatch:
    query = select(PaymentBatch).where(
        PaymentBatch.id == batch_id,
        PaymentBatch.tenant_id == tenant_id,
    )
    if lock:
        query = query.with_for_update()
    batch = await db.scalar(query)
    if batch is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Lote de pagamento não encontrado")
    return batch


@router.get(
    "/batches/{batch_id}",
    response_model=BatchResponse,
    summary="Consultar lote de pagamento",
    responses={404: {"description": "Lote não existe neste tenant"}},
)
async def get_batch(batch_id: UUID, user: FinancialReader, db: Session) -> BatchResponse:
    batch = await _tenant_batch(batch_id, user.tenant_id, db, lock=False)
    return (await _batch_responses(db, user.tenant_id, [batch]))[0]


async def _settle_batch(
    *,
    batch_id: UUID,
    user: AuthenticatedUser,
    db: AsyncSession,
    audit_collection: ApprovalAuditCollection,
    notifier: ApprovalNotifier,
    background: BackgroundTasks,
    paid_at: datetime | None,
    reference: str | None,
    failure_reason: str | None,
) -> BatchResponse:
    paid = reference is not None
    batch = await _tenant_batch(batch_id, user.tenant_id, db, lock=True)
    if batch.status != PaymentStatus.em_lote:
        await _refuse(db, status.HTTP_409_CONFLICT, "Lote de pagamento já finalizado")
    rows = list((
        await db.execute(
            select(PaymentBatchTrip, Trip, User)
            .join(
                Trip,
                (Trip.id == PaymentBatchTrip.trip_id) & (Trip.tenant_id == PaymentBatchTrip.tenant_id),
            )
            .join(User, (User.id == Trip.user_id) & (User.tenant_id == Trip.tenant_id))
            .where(
                PaymentBatchTrip.tenant_id == batch.tenant_id,
                PaymentBatchTrip.batch_id == batch.id,
                PaymentBatchTrip.active.is_(True),
            )
            .order_by(Trip.id)
            .with_for_update(of=(PaymentBatchTrip, Trip))  # sem travar as linhas de usuário
        )
    ).all())
    if not rows:
        await _refuse(db, status.HTTP_409_CONFLICT, "Lote sem viagens ativas")
    if any(trip.user_id == user.id for _, trip, _ in rows):
        await _refuse(db, status.HTTP_403_FORBIDDEN, "O financeiro não pode pagar a própria viagem")

    now = datetime.now(timezone.utc)
    target = PaymentStatus.paga if paid else PaymentStatus.falhou
    batch.status = target
    batch.paid_at = paid_at if paid else None
    batch.payment_reference = reference
    batch.paid_by_user_id = user.id if paid else None
    batch.failed_at = None if paid else now
    batch.failure_reason = failure_reason
    snapshots: list[PaymentSnapshot] = []
    entries: list[dict[str, object]] = []
    for item, trip, owner in rows:
        item.active = False
        previous = _payment_status(trip)
        trip.payment_status = target
        snapshots.append(PaymentSnapshot(
            trip_id=trip.id,
            batch_id=batch.id,
            tenant_id=trip.tenant_id,
            owner=Recipient(id=owner.id, name=owner.name, email=owner.email),
            origin_city=trip.origin_city,
            amount=item.amount,
        ))
        entries.append(_trip_audit(
            user, trip.id, batch.id,
            "pagamento_realizado" if paid else "pagamento_falhou",
            previous, target, failure_reason,
            payment_reference=reference,
            approved_by_user_id=str(trip.decided_by_user_id) if trip.decided_by_user_id else None,
        ))
    await db.flush()
    entries.insert(0, {
        "user_id": user.id,
        "tenant_id": user.tenant_id,
        "resource_type": "payment_batch",
        "resource_id": batch.id,
        "action": "pagamento" if paid else "falha",
        "reason": failure_reason,
        "antes": {"status": PaymentStatus.em_lote.value},
        "depois": {
            "status": target.value,
            "paid_at": paid_at if paid else None,
            "payment_reference": reference,
            "paid_by_user_id": str(user.id) if paid else None,
            "failure_reason": failure_reason,
            "trip_ids": [str(trip.id) for _, trip, _ in rows],
        },
    })
    await _record_and_commit(db, RecordingAudit(audit_collection), entries)
    await db.refresh(batch)
    for snapshot in snapshots:
        background.add_task(
            notifier.payment_updated,
            snapshot,
            paid=paid,
            reference=reference,
            reason=failure_reason,
        )
    return (await _batch_responses(db, user.tenant_id, [batch]))[0]


_SETTLE_RESPONSES: dict[int | str, dict[str, str]] = {
    403: {"description": "Não é financeiro, ou o lote inclui viagem do próprio usuário"},
    404: {"description": "Lote não existe neste tenant"},
    409: {"description": "Lote já finalizado"},
    503: {"description": "Trilha de auditoria indisponível"},
}


@router.post(
    "/batches/{batch_id}/paid",
    response_model=BatchResponse,
    summary="Marcar lote como pago",
    description="Apenas `financeiro`. Registra data (`paid_at`, com fuso, não futura; padrão "
    "agora), referência do pagamento e quem pagou; todas as viagens do lote passam a `paga` e "
    "cada colaborador é notificado (in-app e e-mail). Um lote só é finalizado uma vez.",
    responses=_SETTLE_RESPONSES,
)
async def mark_batch_paid(
    batch_id: UUID,
    body: BatchSettlement,
    user: FinancialUser,
    db: Session,
    audit_collection: PaymentAudit,
    notifier: Notifier,
    background: BackgroundTasks,
) -> BatchResponse:
    return await _settle_batch(
        batch_id=batch_id,
        user=user,
        db=db,
        audit_collection=audit_collection,
        notifier=notifier,
        background=background,
        paid_at=body.paid_at,
        reference=body.reference,
        failure_reason=None,
    )


@router.post(
    "/batches/{batch_id}/failed",
    response_model=BatchResponse,
    summary="Registrar falha do lote",
    description="Apenas `financeiro`. O lote vira `falhou` com o motivo; as viagens passam a "
    "`falhou`, saem do lote ativo e podem entrar em um novo lote. O colaborador é notificado.",
    responses=_SETTLE_RESPONSES,
)
async def mark_batch_failed(
    batch_id: UUID,
    body: BatchFailure,
    user: FinancialUser,
    db: Session,
    audit_collection: PaymentAudit,
    notifier: Notifier,
    background: BackgroundTasks,
) -> BatchResponse:
    return await _settle_batch(
        batch_id=batch_id,
        user=user,
        db=db,
        audit_collection=audit_collection,
        notifier=notifier,
        background=background,
        paid_at=None,
        reference=None,
        failure_reason=body.reason,
    )


# ----------------------------------------------------------------------------- viagens


@router.get(
    "/trips",
    response_model=TripPaymentListResponse,
    summary="Listar viagens aprovadas com a situação de pagamento",
    description="Viagens `aprovada` do tenant com `payment_status`, valor a reembolsar e último "
    "lote. `financeiro` e `admin` veem o tenant todo; `colaborador`, só as próprias. É a fila de "
    "origem do lote (`payment_status=pendente`). Complementa `GET /trips`, que não traz o "
    "pagamento.",
)
async def list_trip_payments(
    user: TenantUser,
    db: Session,
    payment_status: PaymentStatus | None = Query(None),
    page: int = Query(1, ge=1, le=100_000),
    page_size: int = Query(20, ge=1, le=100),
) -> TripPaymentListResponse:
    if user.role not in {"colaborador", "admin", "financeiro"}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Perfil sem acesso ao pagamento")
    filters = [Trip.tenant_id == user.tenant_id, Trip.status == TripStatus.aprovada]
    if user.role == "colaborador":
        filters.append(Trip.user_id == user.id)
    if payment_status == PaymentStatus.pendente:
        filters.append(or_(Trip.payment_status == PaymentStatus.pendente, Trip.payment_status.is_(None)))
    elif payment_status is not None:
        filters.append(Trip.payment_status == payment_status)
    total = await db.scalar(select(func.count(Trip.id)).where(*filters)) or 0
    trips = list((
        await db.scalars(
            select(Trip)
            .where(*filters)
            .order_by(Trip.approved_at.desc(), Trip.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all())
    return TripPaymentListResponse(
        items=await _trip_payment_responses(db, user.tenant_id, trips),
        page=page,
        page_size=page_size,
        total=total,
    )


@router.get(
    "/trips/{trip_id}",
    response_model=TripPaymentResponse,
    summary="Consultar situação de pagamento da viagem",
    description="`financeiro` e `admin` leem qualquer viagem do tenant; `colaborador`, só a própria "
    "(`404` nas demais). `409` enquanto a viagem não está aprovada.",
    responses={
        404: {"description": "Viagem não existe neste tenant (ou não é do colaborador)"},
        409: {"description": "Viagem ainda não foi aprovada"},
    },
)
async def get_trip_payment(trip_id: UUID, user: TenantUser, db: Session) -> TripPaymentResponse:
    if user.role not in {"colaborador", "admin", "financeiro"}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Perfil sem acesso ao pagamento")
    trip = await db.scalar(select(Trip).where(Trip.id == trip_id, Trip.tenant_id == user.tenant_id))
    if trip is None or (user.role == "colaborador" and trip.user_id != user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Viagem não encontrada")
    if trip.status != TripStatus.aprovada:
        raise HTTPException(status.HTTP_409_CONFLICT, "Viagem ainda não foi aprovada")
    return (await _trip_payment_responses(db, user.tenant_id, [trip]))[0]


# ----------------------------------------------------------------------------- exportação


_FORMULA_START = ("=", "+", "-", "@")


def _safe_csv_cell(value: object) -> str:
    """Neutraliza injeção de fórmula (CSV injection) em planilhas.

    Célula que começa com ``= + - @`` (ou com tab/CR/LF, ou com esses sinais depois de espaços)
    ganha um apóstrofo na frente, e o Excel/LibreOffice a tratam como texto.
    """
    text = "" if value is None else str(value)
    if text.startswith(_FORMULA_START + ("\t", "\r", "\n")) or text.lstrip(" ").startswith(_FORMULA_START):
        return "'" + text
    return text


# Linhas lidas do banco por consulta. A exportação percorre o período por cursor (data, id), então a
# memória fica limitada a um bloco, qualquer que seja o tamanho do período.
EXPORT_BATCH_SIZE = 1000
_logger = logging.getLogger("credly.payments")


async def _export_chunks(
    db: AsyncSession, tenant_id: UUID, filters: list
) -> AsyncIterator[list[AccountingExpense]]:
    """Linhas da exportação em blocos de ``EXPORT_BATCH_SIZE``, na ordem (data da despesa, id)."""
    cursor: tuple[date, UUID] | None = None
    while True:
        query = (
            select(Expense, ExpenseCategory, Trip, User)
            .join(Trip, (Trip.id == Expense.trip_id) & (Trip.tenant_id == Expense.tenant_id))
            .join(
                ExpenseCategory,
                (ExpenseCategory.id == Expense.category_id)
                & (ExpenseCategory.tenant_id == Expense.tenant_id),
            )
            .join(User, (User.id == Trip.user_id) & (User.tenant_id == Trip.tenant_id))
            .where(*filters)
        )
        if cursor is not None:
            query = query.where(tuple_(Expense.expense_date, Expense.id) > tuple_(*cursor))
        rows = (
            await db.execute(query.order_by(Expense.expense_date, Expense.id).limit(EXPORT_BATCH_SIZE))
        ).all()
        if not rows:
            return
        batches = await _latest_batches(db, tenant_id, list({trip.id for _, _, trip, _ in rows}))
        yield [
            AccountingExpense(
                cost_center=owner.department,
                category=category.name,
                employee=owner.name,
                issuer_cnpj=expense.issuer_cnpj,
                expense_date=expense.expense_date,
                amount=f"{_money(expense.amount):.2f}",
                trip_id=trip.id,
                trip_origin=trip.origin_city,
                batch_id=batches[trip.id].id if trip.id in batches else None,
                payment_status=_payment_status(trip),
            )
            for expense, category, trip, owner in rows
        ]
        if len(rows) < EXPORT_BATCH_SIZE:
            return
        last = rows[-1][0]
        cursor = (last.expense_date, last.id)


async def _csv_stream(
    first: list[AccountingExpense],
    chunks: AsyncIterator[list[AccountingExpense]],
    *,
    separator: str,
    decimal_separator: str,
    bom: bool,
) -> AsyncIterator[str]:
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(
        buffer, fieldnames=list(AccountingExpense.model_fields), delimiter=separator, lineterminator="\r\n"
    )

    def flush() -> str:
        text = buffer.getvalue()
        buffer.seek(0)
        buffer.truncate()
        return text

    writer.writeheader()
    yield ("\ufeff" if bom else "") + flush()
    try:
        async for rows in _with_first(first, chunks):
            for item in rows:
                values = item.model_dump(mode="json")
                values["amount"] = values["amount"].replace(".", decimal_separator)
                writer.writerow({key: _safe_csv_cell(value) for key, value in values.items()})
            yield flush()
    except Exception:
        # O status 200 já saiu: não dá para trocar por erro. Interrompe e registra, e o cliente vê o
        # arquivo truncado (sem a última linha completa de um bloco) em vez de um CSV "completo" errado.
        _logger.exception("Exportação contábil interrompida no meio do envio")
        raise


async def _json_stream(
    first: list[AccountingExpense], chunks: AsyncIterator[list[AccountingExpense]]
) -> AsyncIterator[str]:
    """Lista JSON enviada em partes: o mesmo array de objetos de antes, sem montá-lo na memória."""
    yield "["
    separator = ""
    try:
        async for rows in _with_first(first, chunks):
            text = ",".join(json.dumps(jsonable_encoder(item), ensure_ascii=False) for item in rows)
            yield separator + text
            separator = ","
    except Exception:
        _logger.exception("Exportação contábil interrompida no meio do envio")
        raise
    yield "]"


async def _with_first(
    first: list[AccountingExpense], rest: AsyncIterator[list[AccountingExpense]]
) -> AsyncIterator[list[AccountingExpense]]:
    """Primeiro bloco (lido antes do status 200, para a falha virar erro HTTP) e o restante."""
    if first:
        yield first
    async for rows in rest:
        yield rows


@router.get(
    "/accounting-export",
    summary="Exportar despesas aprovadas para o ERP",
    description="`financeiro` e `admin`. Despesas não rejeitadas de viagens **aprovadas** com "
    "`expense_date` entre `start_date` e `end_date` (inclusive), uma linha por despesa, ordenadas por "
    "data e id. `format=csv` (padrão pt-BR: `;` entre colunas e `,` decimal, UTF-8 com BOM, datas ISO) ou "
    "`format=json` (lista de objetos, `amount` como texto com ponto). `cost_center` é o "
    "departamento do colaborador. Células de texto que começam com `= + - @` ganham um "
    "apóstrofo (proteção contra injeção de fórmula). A resposta é enviada em partes (streaming), lida "
    "do banco em blocos de 1.000 linhas por cursor: períodos grandes não estouram a memória do "
    "servidor nem do cliente que lê aos poucos. Sem `Content-Length`.",
    responses={
        200: {"content": {"application/json": {}, "text/csv": {}}},
        422: {"description": "Período, separador ou formato inválido"},
    },
)
async def accounting_export(
    user: FinancialReader,
    db: Session,
    start_date: date = Query(...),
    end_date: date = Query(...),
    format: Literal["json", "csv"] = Query("csv"),
    separator: str = Query(";", min_length=1, max_length=1),
    decimal_separator: Literal[",", "."] = Query(","),
    bom: bool = Query(True, description="CSV: prefixa o BOM UTF-8 (o Excel pt-BR exige para acentos)"),
    payment_status: PaymentStatus | None = Query(None),
) -> StreamingResponse:
    if start_date > end_date:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Período inválido")
    if separator in {'"', "\r", "\n"} or separator.isalnum() or separator == decimal_separator:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Separador CSV inválido")
    filters = [
        Expense.tenant_id == user.tenant_id,
        Expense.expense_date >= start_date,
        Expense.expense_date <= end_date,
        Expense.status != "rejeitada",
        Trip.status == TripStatus.aprovada,
    ]
    if payment_status == PaymentStatus.pendente:
        filters.append(or_(Trip.payment_status == PaymentStatus.pendente, Trip.payment_status.is_(None)))
    elif payment_status is not None:
        filters.append(Trip.payment_status == payment_status)

    chunks = _export_chunks(db, user.tenant_id, filters)
    # O primeiro bloco é lido antes de responder: uma falha do banco vira erro HTTP, não um 200 vazio.
    first = await anext(chunks, [])
    headers = {"Cache-Control": "no-store"}
    if format == "json":
        return StreamingResponse(
            _json_stream(first, chunks), media_type="application/json", headers=headers
        )
    filename = f"despesas-aprovadas-{start_date.isoformat()}-{end_date.isoformat()}.csv"
    return StreamingResponse(
        _csv_stream(first, chunks, separator=separator, decimal_separator=decimal_separator, bom=bom),
        media_type="text/csv; charset=utf-8",
        headers={**headers, "Content-Disposition": f'attachment; filename="{filename}"'},
    )
