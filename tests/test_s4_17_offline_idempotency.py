import secrets
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.db.postgres.models import (
    Expense,
    Trip,
)
from app.modules.expenses.service import ExpenseRegistrationService, RegisterExpenseInput
from app.infrastructure.settings import Settings
from app.main import create_app

# Segredo descartável: gerado a cada execução, nunca versionado.
TEST_JWT_SECRET = secrets.token_urlsafe(48)


@pytest.mark.anyio
async def test_repeating_offline_operation_returns_existing_expense_without_write() -> None:
    tenant_id, user_id, trip_id, category_id, key = (uuid4() for _ in range(5))
    existing = Expense(
        id=uuid4(), tenant_id=tenant_id, trip_id=trip_id, category_id=category_id,
        amount=Decimal("42.50"), expense_date=date(2026, 10, 19),
        idempotency_key=key, policy_status="conforme", policy_reasons=[],
    )
    session = Mock()
    service = ExpenseRegistrationService(session)
    service._existing = AsyncMock(return_value=existing)
    command = RegisterExpenseInput(
        trip_id=trip_id, category_id=category_id, amount=Decimal("42.50"),
        expense_date=date(2026, 10, 19), idempotency_key=key, object_key=None,
    )

    result, replayed = await service.register(tenant_id, user_id, command)

    assert replayed is True
    assert result is existing
    session.add.assert_not_called()
    service._existing.assert_awaited_once_with(tenant_id, user_id, key)


def test_idempotency_migration_and_constraint_exist() -> None:
    constraints = {constraint.name for constraint in Expense.__table__.constraints}
    assert "uq_expense_tenant_idempotency" in constraints
    migration = Path(
        "alembic/versions/m4c29d63e0f7_s4_17_expense_idempotency.py"
    ).read_text(encoding="utf-8")
    assert 'down_revision = "l3b18c52d9e6"' in migration
    assert "idempotency_key" in migration


def test_trip_idempotency_constraint_matches_the_round_two_migration() -> None:
    """`POST /trips` (ver tests/test_trip_create_idempotency.py): o modelo e a migração concordam."""
    constraints = {constraint.name: constraint for constraint in Trip.__table__.constraints}
    declared = constraints["uq_trip_tenant_user_idempotency"]
    assert [column.name for column in declared.columns] == ["tenant_id", "user_id", "idempotency_key"]
    assert Trip.__table__.c.idempotency_key.nullable is True
    migration = Path(
        "alembic/versions/v3c7e1a9d5b2_round2_trip_idempotency_and_rls_hardening.py"
    ).read_text(encoding="utf-8")
    assert "uq_trip_tenant_user_idempotency" in migration
    assert '"idempotency_key"' in migration


@pytest.mark.anyio
async def test_expo_web_origin_can_call_the_private_api() -> None:
    app = create_app(Settings(
        jwt_secret=TEST_JWT_SECRET,
        database_url=None,
        _env_file=None,
    ))
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.options(
            "/trips",
            headers={
                "Origin": "http://localhost:8081",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization",
            },
        )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:8081"


@pytest.mark.anyio
async def test_expo_web_alternate_local_port_is_allowed_only_in_development() -> None:
    headers = {
        "Origin": "http://127.0.0.1:19006",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type",
    }
    development = create_app(Settings(
        jwt_secret=TEST_JWT_SECRET,
        database_url=None,
        _env_file=None,
    ))
    production = create_app(Settings(
        jwt_secret=TEST_JWT_SECRET,
        database_url=None,
        environment="production",
        _env_file=None,
    ))

    async with AsyncClient(
        transport=ASGITransport(app=development), base_url="http://test"
    ) as client:
        allowed = await client.options("/auth/login", headers=headers)
    async with AsyncClient(
        transport=ASGITransport(app=production), base_url="http://test"
    ) as client:
        rejected = await client.options("/auth/login", headers=headers)

    assert allowed.status_code == 200
    assert allowed.headers["access-control-allow-origin"] == headers["Origin"]
    assert rejected.status_code == 400
    assert "access-control-allow-origin" not in rejected.headers


def test_minio_cors_is_limited_to_local_expo_web_origins() -> None:
    compose = Path("docker-compose.yml").read_text(encoding="utf-8")
    expected = (
        "MINIO_API_CORS_ALLOW_ORIGIN: "
        "${MINIO_API_CORS_ALLOW_ORIGIN:-"
        "http://localhost:8081,http://127.0.0.1:8081,"
        "http://localhost:5173,http://127.0.0.1:5173}"
    )
    assert expected in compose
    assert "MINIO_API_CORS_ALLOW_ORIGIN: '*'" not in compose
    assert "mc cors set" not in compose
