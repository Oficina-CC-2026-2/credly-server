from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.mongo.collections import InMemoryApprovalAuditCollection
from app.db.postgres.models import (
    Base,
    Expense,
    ExpenseCategory,
    Tenant,
    Trip,
    TripStatus,
    User,
    UserRole,
)
from app.domain.auth import AuthenticatedUser
from app.main import create_app
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.trips import (
    get_approval_audit_collection_dep,
    session as trips_session,
)


TENANT_A = UUID("a1111111-1111-1111-1111-111111111111")
TENANT_B = UUID("b2222222-2222-2222-2222-222222222222")
COLLABORATOR_ID = UUID("c3333333-3333-3333-3333-333333333333")
ADMIN_ID = UUID("d4444444-4444-4444-4444-444444444444")
OWNER_ADMIN_ID = UUID("e5555555-5555-5555-5555-555555555555")
CATEGORY_ID = UUID("f6666666-6666-6666-6666-666666666666")


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def _build_scenario():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    trip_ids = {name: uuid4() for name in ("approve", "reject", "expenses", "own")}
    expense_ids = {name: uuid4() for name in ("approve", "reject")}
    async with sessions() as database:
        database.add(Tenant(id=TENANT_A, name="Tenant A", cnpj="11222333000181"))
        database.add_all(
            [
                User(
                    id=COLLABORATOR_ID,
                    tenant_id=TENANT_A,
                    name="Colaborador",
                    email="colaborador@example.com",
                    hashed_password="hash",
                    role=UserRole.colaborador,
                ),
                User(
                    id=ADMIN_ID,
                    tenant_id=TENANT_A,
                    name="Gestor",
                    email="gestor@example.com",
                    hashed_password="hash",
                    role=UserRole.admin,
                ),
                User(
                    id=OWNER_ADMIN_ID,
                    tenant_id=TENANT_A,
                    name="Gestor viajante",
                    email="gestor.viajante@example.com",
                    hashed_password="hash",
                    role=UserRole.admin,
                ),
            ]
        )
        database.add(
            ExpenseCategory(
                id=CATEGORY_ID,
                tenant_id=TENANT_A,
                name="Alimentação",
                active=True,
            )
        )
        for name, trip_id in trip_ids.items():
            database.add(
                Trip(
                    id=trip_id,
                    tenant_id=TENANT_A,
                    user_id=OWNER_ADMIN_ID if name == "own" else COLLABORATOR_ID,
                    origin_city="Brasília",
                    start_date=date(2026, 11, 1),
                    end_date=date(2026, 11, 3),
                    status=TripStatus.aguardando_aprovacao,
                )
            )
        database.add_all(
            [
                Expense(
                    id=expense_ids[name],
                    tenant_id=TENANT_A,
                    trip_id=trip_ids["expenses"],
                    category_id=CATEGORY_ID,
                    amount=Decimal("25.00"),
                    expense_date=date(2026, 11, 2),
                    status="registrada",
                    policy_reasons=[],
                )
                for name in expense_ids
            ]
        )
        await database.commit()

    current = {
        "user": AuthenticatedUser(
            id=ADMIN_ID, tenant_id=TENANT_A, role="admin"
        )
    }
    audit = InMemoryApprovalAuditCollection()
    app = create_app()

    async def user_override():
        return current["user"]

    async def session_override():
        async with sessions() as database:
            yield database

    app.dependency_overrides[get_current_user] = user_override
    app.dependency_overrides[trips_session] = session_override
    app.dependency_overrides[get_approval_audit_collection_dep] = lambda: audit
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    return engine, client, current, audit, trip_ids, expense_ids


@pytest.mark.anyio
async def test_only_tenant_admin_can_approve_trip():
    engine, client, current, audit, trips, _ = await _build_scenario()

    current["user"] = AuthenticatedUser(
        id=COLLABORATOR_ID, tenant_id=TENANT_A, role="colaborador"
    )
    forbidden = await client.post(f"/trips/{trips['approve']}/approve")
    assert forbidden.status_code == 403

    current["user"] = AuthenticatedUser(
        id=uuid4(), tenant_id=TENANT_B, role="admin"
    )
    hidden = await client.post(f"/trips/{trips['approve']}/approve")
    assert hidden.status_code == 404

    current["user"] = AuthenticatedUser(id=ADMIN_ID, tenant_id=TENANT_A, role="admin")
    approved = await client.post(f"/trips/{trips['approve']}/approve")
    assert approved.status_code == 200
    assert approved.json()["status"] == "aprovada"

    log = audit.logs[-1]
    assert log["user_id"] == str(ADMIN_ID)
    assert log["tenant_id"] == str(TENANT_A)
    assert log["resource_type"] == "trip"
    assert log["antes"]["status"] == "aguardando_aprovacao"
    assert log["depois"]["status"] == "aprovada"
    assert log["data"]

    repeated = await client.post(f"/trips/{trips['approve']}/approve")
    assert repeated.status_code == 409
    await client.aclose()
    await engine.dispose()


@pytest.mark.anyio
async def test_trip_rejection_requires_reason_and_own_trip_is_forbidden():
    engine, client, current, audit, trips, _ = await _build_scenario()

    missing_reason = await client.post(f"/trips/{trips['reject']}/reject", json={})
    assert missing_reason.status_code == 422
    blank_reason = await client.post(
        f"/trips/{trips['reject']}/reject", json={"reason": "   "}
    )
    assert blank_reason.status_code == 422

    rejected = await client.post(
        f"/trips/{trips['reject']}/reject",
        json={"reason": "Falta comprovante"},
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejeitada"
    assert audit.logs[-1]["reason"] == "Falta comprovante"

    current["user"] = AuthenticatedUser(
        id=OWNER_ADMIN_ID, tenant_id=TENANT_A, role="admin"
    )
    own_trip = await client.post(f"/trips/{trips['own']}/approve")
    assert own_trip.status_code == 403
    await client.aclose()
    await engine.dispose()


@pytest.mark.anyio
async def test_admin_can_decide_individual_expenses_with_audit():
    engine, client, current, audit, _, expenses = await _build_scenario()

    current["user"] = AuthenticatedUser(
        id=uuid4(), tenant_id=TENANT_B, role="admin"
    )
    hidden = await client.post(f"/expenses/{expenses['approve']}/approve")
    assert hidden.status_code == 404

    current["user"] = AuthenticatedUser(id=ADMIN_ID, tenant_id=TENANT_A, role="admin")
    approved = await client.post(f"/expenses/{expenses['approve']}/approve")
    assert approved.status_code == 200
    assert approved.json()["status"] == "aprovada"

    missing_reason = await client.post(
        f"/expenses/{expenses['reject']}/reject", json={}
    )
    assert missing_reason.status_code == 422
    rejected = await client.post(
        f"/expenses/{expenses['reject']}/reject",
        json={"reason": "Valor incompatível com a nota"},
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejeitada"

    expense_logs = [
        log for log in audit.logs if log["resource_type"] == "expense"
    ]
    assert [log["action"] for log in expense_logs] == ["aprovacao", "rejeicao"]
    assert expense_logs[0]["antes"]["status"] == "registrada"
    assert expense_logs[0]["depois"]["status"] == "aprovada"
    assert expense_logs[1]["reason"] == "Valor incompatível com a nota"
    await client.aclose()
    await engine.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize("role", ["colaborador", "financeiro"])
async def test_non_approver_roles_cannot_decide_anything(role):
    engine, client, current, audit, trips, expenses = await _build_scenario()
    current["user"] = AuthenticatedUser(id=uuid4(), tenant_id=TENANT_A, role=role)

    calls = [
        client.post(f"/trips/{trips['approve']}/approve"),
        client.post(f"/trips/{trips['reject']}/reject", json={"reason": "x"}),
        client.post(f"/expenses/{expenses['approve']}/approve"),
        client.post(f"/expenses/{expenses['reject']}/reject", json={"reason": "x"}),
    ]
    for call in calls:
        assert (await call).status_code == 403
    assert audit.logs == []
    await client.aclose()
    await engine.dispose()


@pytest.mark.anyio
async def test_super_admin_without_tenant_cannot_decide():
    engine, client, current, audit, trips, _ = await _build_scenario()
    current["user"] = AuthenticatedUser(id=uuid4(), tenant_id=None, role="super_admin")

    response = await client.post(f"/trips/{trips['approve']}/approve")
    assert response.status_code == 403
    assert audit.logs == []
    await client.aclose()
    await engine.dispose()


@pytest.mark.anyio
async def test_admin_cannot_decide_expense_of_own_trip():
    engine, client, current, audit, trips, _ = await _build_scenario()
    from sqlalchemy.ext.asyncio import async_sessionmaker

    own_expense_id = uuid4()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as database:
        database.add(
            Expense(
                id=own_expense_id,
                tenant_id=TENANT_A,
                trip_id=trips["own"],
                category_id=CATEGORY_ID,
                amount=Decimal("10.00"),
                expense_date=date(2026, 11, 2),
                status="registrada",
            )
        )
        await database.commit()

    current["user"] = AuthenticatedUser(id=OWNER_ADMIN_ID, tenant_id=TENANT_A, role="admin")
    response = await client.post(f"/expenses/{own_expense_id}/approve")
    assert response.status_code == 403
    assert audit.logs == []
    await client.aclose()
    await engine.dispose()


@pytest.mark.anyio
async def test_expense_cannot_be_decided_twice_nor_after_trip_decision():
    engine, client, _, audit, trips, expenses = await _build_scenario()

    first = await client.post(f"/expenses/{expenses['approve']}/approve")
    assert first.status_code == 200
    twice = await client.post(
        f"/expenses/{expenses['approve']}/reject", json={"reason": "Mudei de ideia"}
    )
    assert twice.status_code == 409

    trip_decision = await client.post(f"/trips/{trips['expenses']}/approve")
    assert trip_decision.status_code == 200
    late = await client.post(f"/expenses/{expenses['reject']}/approve")
    assert late.status_code == 409

    assert [log["resource_type"] for log in audit.logs] == ["expense", "trip"]
    await client.aclose()
    await engine.dispose()


@pytest.mark.anyio
async def test_reject_body_rejects_extra_fields_and_long_reason():
    engine, client, _, audit, trips, _ = await _build_scenario()

    extra = await client.post(
        f"/trips/{trips['reject']}/reject",
        json={"reason": "ok", "status": "aprovada"},
    )
    assert extra.status_code == 422
    too_long = await client.post(
        f"/trips/{trips['reject']}/reject", json={"reason": "x" * 501}
    )
    assert too_long.status_code == 422
    assert audit.logs == []
    await client.aclose()
    await engine.dispose()


@pytest.mark.anyio
async def test_decision_is_not_applied_when_audit_trail_fails():
    engine, client, _, _, trips, _ = await _build_scenario()
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.presentation.http.trips import get_approval_audit_collection_dep

    class BrokenAudit:
        async def record(self, **fields):
            raise RuntimeError("mongo fora do ar")

    client._transport.app.dependency_overrides[get_approval_audit_collection_dep] = (
        lambda: BrokenAudit()
    )
    response = await client.post(f"/trips/{trips['approve']}/approve")
    assert response.status_code == 503

    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as database:
        trip = await database.get(Trip, trips["approve"])
        assert trip.status == TripStatus.aguardando_aprovacao
    await client.aclose()
    await engine.dispose()


@pytest.mark.anyio
async def test_audit_records_who_when_before_and_after():
    engine, client, _, audit, trips, _ = await _build_scenario()

    response = await client.post(
        f"/trips/{trips['reject']}/reject", json={"reason": "  Sem nota fiscal  "}
    )
    assert response.status_code == 200

    log = audit.logs[-1]
    assert log["user_id"] == str(ADMIN_ID)
    assert log["tenant_id"] == str(TENANT_A)
    assert log["resource_id"] == str(trips["reject"])
    assert log["action"] == "rejeicao"
    assert log["reason"] == "Sem nota fiscal"
    assert log["antes"]["status"] == "aguardando_aprovacao"
    assert log["depois"]["status"] == "rejeitada"
    assert log["antes"]["user_id"] == str(COLLABORATOR_ID)
    assert log["data"]
    await client.aclose()
    await engine.dispose()
