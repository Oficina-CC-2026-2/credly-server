"""DELETE /categories/{id}: categoria usada por despesa devolve 409, nunca 500."""
import asyncio
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.postgres.models import (
    Base, Expense, ExpenseCategory, Tenant, Trip, TripStatus, User, UserRole,
)
from app.domain.auth import AuthenticatedUser
from app.presentation.http.sprint3 import delete_cat

IN_USE = "Categoria em uso não pode ser excluída; desative-a"


async def _scenario_data():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    tenant_a, tenant_b = uuid4(), uuid4()
    owner, used, unused, other_tenant_used = uuid4(), uuid4(), uuid4(), uuid4()
    async with sessions() as db:
        db.add_all([Tenant(id=tenant_a, name="A", cnpj="11222333000181"),
                    Tenant(id=tenant_b, name="B", cnpj="45723174000110")])
        await db.flush()
        db.add(User(id=owner, tenant_id=tenant_a, name="Dono", email="dono@a.com",
                    hashed_password="x", role=UserRole.colaborador))
        db.add_all([
            ExpenseCategory(id=used, tenant_id=tenant_a, name="Extra"),
            ExpenseCategory(id=unused, tenant_id=tenant_a, name="Livre"),
            ExpenseCategory(id=other_tenant_used, tenant_id=tenant_b, name="De B"),
        ])
        await db.flush()
        trip = Trip(tenant_id=tenant_a, user_id=owner, origin_city="Brasília",
                    start_date=date(2026, 11, 1), status=TripStatus.aberta)
        db.add(trip)
        await db.flush()
        db.add(Expense(tenant_id=tenant_a, trip_id=trip.id, category_id=used,
                       amount=Decimal("10.00"), expense_date=date(2026, 11, 2),
                       status="registrada", policy_reasons=[]))
        await db.commit()
    admin = AuthenticatedUser(id=uuid4(), tenant_id=tenant_a, role="admin")
    return engine, sessions, admin, used, unused


def test_category_used_by_an_expense_returns_409_and_is_kept():
    async def scenario():
        engine, sessions, admin, used, _ = await _scenario_data()
        async with sessions() as db:
            with pytest.raises(HTTPException) as exc:
                await delete_cat(used, admin, db)
        assert (exc.value.status_code, exc.value.detail) == (409, IN_USE)
        async with sessions() as db:
            assert await db.get(ExpenseCategory, used) is not None
        await engine.dispose()

    asyncio.run(scenario())


def test_unused_category_is_deleted():
    async def scenario():
        engine, sessions, admin, _, unused = await _scenario_data()
        async with sessions() as db:
            response = await delete_cat(unused, admin, db)
        assert response.status_code == 204
        async with sessions() as db:
            assert await db.get(ExpenseCategory, unused) is None
        await engine.dispose()

    asyncio.run(scenario())


def test_database_error_on_delete_becomes_409_not_500():
    async def scenario():
        engine, sessions, admin, _, unused = await _scenario_data()
        async with sessions() as db:
            async def failing_commit():
                raise DBAPIError("DELETE", {}, Exception("violates row-level security policy"))

            db.commit = failing_commit
            with pytest.raises(HTTPException) as exc:
                await delete_cat(unused, admin, db)
        assert (exc.value.status_code, exc.value.detail) == (409, IN_USE)
        async with sessions() as db:
            assert await db.get(ExpenseCategory, unused) is not None
        await engine.dispose()

    asyncio.run(scenario())
