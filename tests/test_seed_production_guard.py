"""M4: seeds de demonstração recusam produção; o seed base exige senha explícita e forte."""
import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db import seed as seed_module
from app.db import seed_demo, seed_guard, seed_notifications
from app.db.postgres.models import (
    Base, Expense, ExpenseCategory, Tenant, Trip, TripStatus, User, UserRole,
)
from app.infrastructure.settings import Settings

STRONG = "uma-senha-bem-longa-9X"


def production(**extra) -> Settings:
    return Settings(environment="production", _env_file=None, **extra)


@pytest.fixture(autouse=True)
def clean_seed_env(monkeypatch):
    for name in ("CREDLY_SEED_PASSWORD", "CREDLY_SEED_DEMO_PASSWORD", "CREDLY_ALLOW_DEMO_SEED"):
        monkeypatch.delenv(name, raising=False)


def test_seed_demo_refuses_production_by_default(monkeypatch, capsys):
    monkeypatch.setattr(seed_guard, "get_settings", lambda: production())
    with pytest.raises(SystemExit, match="recusado"):
        asyncio.run(seed_demo._main([]))
    # nenhuma senha pública vaza na saída
    assert "Credly@Demo2026" not in capsys.readouterr().out


def test_seed_demo_dry_run_never_touches_the_database(monkeypatch, capsys):
    monkeypatch.setattr(seed_guard, "get_settings", lambda: production())
    asyncio.run(seed_demo._main(["--dry-run"]))
    assert "Aurora" in capsys.readouterr().out


def test_seed_demo_needs_explicit_flag_and_a_strong_password_in_production(monkeypatch):
    monkeypatch.setattr(seed_guard, "get_settings", lambda: production(allow_demo_seed=True))
    with pytest.raises(SystemExit, match="CREDLY_SEED_DEMO_PASSWORD"):
        asyncio.run(seed_demo._main([]))  # sem a variável: não cai na senha padrão pública
    monkeypatch.setenv("CREDLY_SEED_DEMO_PASSWORD", "Credly@Demo2026")
    with pytest.raises(SystemExit, match="CREDLY_SEED_DEMO_PASSWORD"):
        asyncio.run(seed_demo._main([]))


def test_seed_demo_guard_passes_with_flag_and_strong_password():
    seed_guard.assert_demo_seed_allowed(production(allow_demo_seed=True), STRONG)
    seed_guard.assert_demo_seed_allowed(Settings(environment="development", _env_file=None))


def test_seed_notifications_refuses_production(monkeypatch):
    monkeypatch.setattr(seed_notifications, "get_settings", lambda: production())
    with pytest.raises(SystemExit, match="recusado"):
        asyncio.run(seed_notifications.seed())


def test_allow_flag_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("CREDLY_ALLOW_DEMO_SEED", "1")
    assert Settings(environment="production", _env_file=None).allow_demo_seed is True
    monkeypatch.delenv("CREDLY_ALLOW_DEMO_SEED")
    assert Settings(environment="production", _env_file=None).allow_demo_seed is False


def test_base_seed_requires_an_explicit_strong_password_in_production():
    with pytest.raises(SystemExit, match="CREDLY_SEED_PASSWORD"):
        seed_module._ensure_seed_password_allowed(production())  # só o padrão 123456
    for weak in ("123456", "Credly@Demo2026", "111111111111", "aaaaaaaaaaaa", "curta"):
        with pytest.raises(SystemExit, match="CREDLY_SEED_PASSWORD"):
            seed_module._ensure_seed_password_allowed(production(seed_password=SecretStr(weak)))
    seed_module._ensure_seed_password_allowed(production(seed_password=SecretStr(STRONG)))


def test_base_seed_keeps_the_development_default():
    seed_module._ensure_seed_password_allowed(Settings(_env_file=None))


def test_notifications_only_cover_the_seed_tenants():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        real_tenant, real_admin, real_owner = uuid4(), uuid4(), uuid4()
        async with sessions() as session:
            await seed_module.seed_demo_data(session)
            session.add(Tenant(id=real_tenant, name="Empresa Real", cnpj="45723174000110",
                               status="ativo"))
            await session.flush()
            session.add_all([
                User(id=real_admin, tenant_id=real_tenant, name="Admin Real", role=UserRole.admin,
                     email="admin@real.example", hashed_password="x"),
                User(id=real_owner, tenant_id=real_tenant, name="Dono Real",
                     role=UserRole.colaborador, email="dono@real.example", hashed_password="x"),
            ])
            category = ExpenseCategory(id=uuid4(), tenant_id=real_tenant, name="Outros", active=True)
            session.add(category)
            await session.flush()
            trip = Trip(id=uuid4(), tenant_id=real_tenant, user_id=real_owner, origin_city="Rio",
                        status=TripStatus.aguardando_aprovacao, start_date=date(2026, 11, 1),
                        end_date=date(2026, 11, 3),
                        submitted_at=datetime.now(timezone.utc) - timedelta(days=1))
            session.add(trip)
            await session.flush()
            session.add(Expense(id=uuid4(), tenant_id=real_tenant, trip_id=trip.id,
                                category_id=category.id, amount=Decimal("10.00"),
                                expense_date=date(2026, 11, 2), status="registrada",
                                policy_status="conforme", policy_reasons=[]))
            await session.commit()
        async with sessions() as session:
            docs = await seed_notifications.build_notifications(session)
        await engine.dispose()
        return docs, real_tenant

    docs, real_tenant = asyncio.run(scenario())
    assert docs, "os tenants dos seeds continuam recebendo notificações"
    assert all(doc["tenant_id"] != str(real_tenant) for doc in docs)
