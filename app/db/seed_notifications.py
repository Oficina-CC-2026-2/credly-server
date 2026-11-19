"""Notificações in-app de demonstração (S5-12): o que o fluxo de aprovação teria gerado.

Não há tabela no Postgres: as notificações ficam na coleção Mongo `notifications`. Este script
lê as viagens já semeadas (`app.db.seed` e `app.db.seed_demo`) e grava, com o mesmo
`ApprovalNotifier` do fluxo real, para que título e texto sejam idênticos aos de produção:

- viagem enviada, para cada admin do tenant, uma por viagem em `aguardando_aprovacao`;
- viagem aprovada ou rejeitada, para o dono, nas `DECIDIDAS_POR_TENANT` mais recentes;
- despesa rejeitada, para o dono, nas viagens rejeitadas desse grupo.

Uso (depois do `app.db.seed`; o serviço `seed` do Compose já chama):

    uv run --no-sync python -m app.db.seed_notifications

Idempotente: o id é um uuid5 de (tipo, destinatário, viagem ou despesa), a gravação é um
upsert e uma notificação já lida continua lida. Se o Mongo estiver fora do ar, avisa e sai
com sucesso, porque as notificações são opcionais para a demonstração.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.application.notifications import ApprovalNotifier, ExpenseSnapshot
from app.db.postgres.models import Expense, ExpenseCategory, Trip, TripStatus, User
from app.db.seed import SEED_TENANT_A_ID, SEED_TENANT_B_ID
from app.db.seed_demo import TENANTS as DEMO_TENANTS
from app.db.seed_guard import assert_demo_seed_allowed
from app.infrastructure.settings import get_settings
from app.presentation.http.trips import _tenant_approvers, _trip_snapshot

NAMESPACE = UUID("3b0d5c1a-7e42-4f6b-9a18-5d2c8e4f7a10")
SEED_TENANT_IDS = (SEED_TENANT_A_ID, SEED_TENANT_B_ID, *(tenant.id for tenant in DEMO_TENANTS))
DECIDIDAS_POR_TENANT = 3
NAO_LIDAS_POR_TENANT = 2  # as decisões mais recentes ficam não lidas; as outras, lidas


class _Collector:
    def __init__(self) -> None:
        self.docs: list[dict[str, Any]] = []

    async def add_many(self, notifications: list[dict[str, Any]]) -> None:
        self.docs.extend(notifications)


class _NoEmail:
    async def send(self, *, to: str, subject: str, body: str) -> None:
        return None


def _stamp(docs: list[dict[str, Any]], at: datetime, read: bool = False) -> list[dict[str, Any]]:
    """Id estável, data do evento e estado de leitura."""
    for doc in docs:
        subject = doc["data"].get("expense_id") or doc["data"]["trip_id"]
        doc["id"] = str(uuid5(NAMESPACE, f"{doc['kind']}:{doc['user_id']}:{subject}"))
        doc["created_at"] = at
        doc["read_at"] = at + timedelta(hours=2) if read else None
    return docs


async def build_notifications(session: AsyncSession) -> list[dict[str, Any]]:
    collector = _Collector()
    notifier = ApprovalNotifier(collector, _NoEmail())
    now = datetime.now(timezone.utc)
    result: list[dict[str, Any]] = []

    async def emit(docs_from: int, at: datetime, read: bool = False) -> None:
        result.extend(_stamp(collector.docs[docs_from:], at, read))

    # Só os tenants dos seeds: rodar contra um banco com empresas reais não pode gerar
    # notificações sintéticas para os administradores e donos delas.
    tenant_ids = (await session.scalars(
        select(Trip.tenant_id).where(Trip.tenant_id.in_(SEED_TENANT_IDS)).distinct()
    )).all()
    for tenant_id in sorted(tenant_ids, key=str):
        approvers = await _tenant_approvers(session, tenant_id)
        pending = (await session.scalars(
            select(Trip)
            .where(Trip.tenant_id == tenant_id, Trip.status == TripStatus.aguardando_aprovacao)
            .order_by(Trip.submitted_at, Trip.id)
        )).all()
        for trip in pending:
            snapshot = await _trip_snapshot(session, trip)
            if snapshot is not None:
                start = len(collector.docs)
                await notifier.trip_submitted(snapshot, approvers)
                await emit(start, trip.submitted_at or now)

        decided = (await session.scalars(
            select(Trip)
            .where(
                Trip.tenant_id == tenant_id,
                Trip.status.in_((TripStatus.aprovada, TripStatus.rejeitada)),
                Trip.decided_at.is_not(None),
            )
            .order_by(Trip.decided_at.desc(), Trip.id)
            .limit(DECIDIDAS_POR_TENANT)
        )).all()
        for position, trip in enumerate(decided):
            snapshot = await _trip_snapshot(session, trip)
            if snapshot is None:
                continue
            approved = trip.status == TripStatus.aprovada
            decider = await session.scalar(select(User.name).where(
                User.id == trip.decided_by_user_id, User.tenant_id == tenant_id))
            read = position >= NAO_LIDAS_POR_TENANT
            start = len(collector.docs)
            await notifier.trip_decided(
                snapshot, approved=approved, reason=trip.rejection_reason,
                decided_by=decider or "o gestor",
            )
            if not approved:
                rejected = (await session.execute(
                    select(Expense, ExpenseCategory.name)
                    .join(ExpenseCategory, ExpenseCategory.id == Expense.category_id)
                    .where(Expense.trip_id == trip.id, Expense.tenant_id == tenant_id,
                           Expense.status == "rejeitada")
                    .order_by(Expense.id)
                )).all()
                for expense, category_name in rejected:
                    await notifier.expense_decided(
                        ExpenseSnapshot(
                            id=expense.id, trip_id=trip.id, tenant_id=tenant_id,
                            owner=snapshot.owner, category_name=category_name,
                            amount=expense.amount, expense_date=expense.expense_date,
                        ),
                        approved=False, reason=trip.rejection_reason,
                    )
            await emit(start, trip.decided_at, read)
    return result


async def save_notifications(collection: Any, docs: list[dict[str, Any]]) -> None:
    """Upsert por `_id`; `read_at` só vale na criação, para não reabrir o que já foi lido."""
    for doc in docs:
        fields = {key: value for key, value in doc.items() if key != "read_at"}
        await collection.update_one(
            {"_id": doc["id"]},
            {"$set": fields, "$setOnInsert": {"read_at": doc["read_at"]}},
            upsert=True,
        )


async def seed() -> int:
    settings = get_settings()
    assert_demo_seed_allowed(settings)
    engine = create_async_engine(settings.async_database_url, hide_parameters=True)
    try:
        async with AsyncSession(engine) as session:
            docs = await build_notifications(session)
    finally:
        await engine.dispose()

    from app.db.mongo.collections import _mongo_database

    await save_notifications(_mongo_database(settings)["notifications"], docs)
    return len(docs)


if __name__ == "__main__":
    try:
        total = asyncio.run(seed())
    except Exception as error:  # Mongo (ou o Postgres) fora do ar: opcional na demonstração
        print(f"[aviso] notificações de demonstração não semeadas: {type(error).__name__}", file=sys.stderr)
    else:
        print(f"{total} notificações de demonstração semeadas (pode rodar de novo, não duplica).")
