"""A política do seed base (Empresa A/B) cobre o período dos dados semeados.

A avaliação registrou "a política da Empresa A só vigora a partir de 01/12/2026 (despesas anteriores
dão 409)": o seed criava a política com `vigente_desde = hoje`, e lançar uma despesa na data de uma
viagem do histórico falhava com 409.
"""
import asyncio
from datetime import date
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from fastapi import HTTPException

from app.db.policy_repository import PolicyRepository
from app.db.postgres.models import Base, Expense, ReimbursementPolicy, Trip
from app.db.seed import DEMO_MONTHS, DEMO_POLICY_START, seed_demo_data

TENANT_A = UUID("bc715849-43e7-4ffd-9a02-f1d886be6567")
TENANT_B = UUID("74377a81-dd68-4f36-b2ef-09bbe9db260a")


async def _engine():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _seed(sessions):
    async with sessions() as session:
        await seed_demo_data(session)
        await session.commit()


def test_policy_starts_before_the_oldest_seeded_data():
    async def scenario():
        engine, sessions = await _engine()
        await _seed(sessions)
        async with sessions() as db:
            policies = (await db.scalars(select(ReimbursementPolicy))).all()
            oldest_trip = min((await db.scalars(select(Trip.start_date))).all())
            oldest_expense = min((await db.scalars(select(Expense.expense_date))).all())
        await engine.dispose()
        return policies, oldest_trip, oldest_expense

    policies, oldest_trip, oldest_expense = asyncio.run(scenario())

    assert DEMO_POLICY_START == date(DEMO_MONTHS[0][0], DEMO_MONTHS[0][1], 1)
    assert {p.tenant_id for p in policies} >= {TENANT_A, TENANT_B}
    for policy in policies:
        assert policy.vigente_desde <= oldest_trip
        assert policy.vigente_desde <= oldest_expense


@pytest.mark.parametrize("tenant", [TENANT_A, TENANT_B])
def test_every_seeded_expense_date_has_an_effective_policy(tenant):
    """O 409 saía de get_effective_policy: nenhuma data do histórico pode ficar sem política."""
    async def scenario():
        engine, sessions = await _engine()
        await _seed(sessions)
        async with sessions() as db:
            dates = sorted(set((await db.scalars(
                select(Expense.expense_date).where(Expense.tenant_id == tenant))).all()))
            repo = PolicyRepository(db)
            found = [await repo.get_effective_policy(tenant, d) for d in dates]
            with pytest.raises(HTTPException):
                await repo.get_effective_policy(tenant, date(DEMO_POLICY_START.year - 1, 12, 31))
        await engine.dispose()
        return dates, found

    dates, found = asyncio.run(scenario())
    assert dates and len(found) == len(dates)


def test_database_seeded_by_the_old_seed_is_repaired_on_the_next_run():
    """Banco que já tem a política "a partir de hoje": rodar o seed de novo recua a vigência."""
    async def scenario():
        engine, sessions = await _engine()
        await _seed(sessions)
        async with sessions() as db:
            for policy in (await db.scalars(select(ReimbursementPolicy))).all():
                policy.vigente_desde = date(2026, 12, 1)  # como o seed antigo deixava
            await db.commit()
            repo = PolicyRepository(db)
            with pytest.raises(HTTPException):
                await repo.get_effective_policy(TENANT_A, date(2026, 10, 20))
        await _seed(sessions)
        async with sessions() as db:
            policy = await PolicyRepository(db).get_effective_policy(TENANT_A, date(2026, 10, 20))
            revised = await PolicyRepository(db).get_effective_policy(TENANT_A, DEMO_POLICY_START)
        await engine.dispose()
        return policy, revised

    policy, revised = asyncio.run(scenario())
    assert policy.vigente_desde == DEMO_POLICY_START == revised.vigente_desde


def test_seed_does_not_touch_a_policy_revised_by_an_admin():
    async def scenario():
        engine, sessions = await _engine()
        await _seed(sessions)
        async with sessions() as db:
            policy = await db.scalar(select(ReimbursementPolicy).where(ReimbursementPolicy.tenant_id == TENANT_A))
            policy.versao = 2
            policy.vigente_desde = date(2026, 12, 1)
            await db.commit()
        await _seed(sessions)
        async with sessions() as db:
            policy = await db.scalar(select(ReimbursementPolicy).where(ReimbursementPolicy.tenant_id == TENANT_A))
        await engine.dispose()
        return policy

    policy = asyncio.run(scenario())
    assert policy.versao == 2 and policy.vigente_desde == date(2026, 12, 1)
