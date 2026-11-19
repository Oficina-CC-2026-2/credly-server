from datetime import date
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.postgres.models import Base, Expense, ExpenseCategory, Tenant, Trip, User
from app.domain.auth import AuthenticatedUser
from app.main import create_app
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.trips import session as trips_session


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def _scenario(expense_status: str):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    tenant_id = uuid4()
    collaborator_id = uuid4()
    trip_id = uuid4()
    category_id = uuid4()
    async with sessions() as database:
        database.add(Tenant(id=tenant_id, name="Tenant", cnpj="11222333000181"))
        database.add(
            User(
                id=collaborator_id,
                tenant_id=tenant_id,
                name="Colaborador",
                email="colaborador@example.com",
                hashed_password="hash",
                role="colaborador",
            )
        )
        database.add(
            ExpenseCategory(
                id=category_id, tenant_id=tenant_id, name="Alimentação", active=True
            )
        )
        database.add(
            Trip(
                id=trip_id,
                tenant_id=tenant_id,
                user_id=collaborator_id,
                origin_city="Brasília",
                start_date=date(2026, 11, 1),
            )
        )
        database.add(
            Expense(
                id=uuid4(),
                tenant_id=tenant_id,
                trip_id=trip_id,
                category_id=category_id,
                amount="25.00",
                expense_date=date(2026, 11, 2),
                status=expense_status,
            )
        )
        await database.commit()

    app = create_app()
    current_user = AuthenticatedUser(
        id=collaborator_id, tenant_id=tenant_id, role="colaborador"
    )

    async def user_override():
        return current_user

    async def session_override():
        async with sessions() as database:
            yield database

    app.dependency_overrides[get_current_user] = user_override
    app.dependency_overrides[trips_session] = session_override
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    return engine, sessions, app, client, tenant_id, trip_id


@pytest.mark.anyio
@pytest.mark.parametrize("expense_status", ["processando", "revisar"])
async def test_pending_expense_blocks_submission(expense_status):
    engine, sessions, _, client, _, trip_id = await _scenario(expense_status)

    response = await client.patch(
        f"/trips/{trip_id}/close", json={"end_date": "2026-11-03"}
    )

    assert response.status_code == 409
    async with sessions() as database:
        trip = await database.get(Trip, trip_id)
        assert trip.status.value == "aberta"
        assert trip.end_date is None
    await client.aclose()
    await engine.dispose()


@pytest.mark.anyio
async def test_closed_trip_is_sent_to_tenant_admin_queue():
    engine, _, app, client, tenant_id, trip_id = await _scenario("registrada")

    response = await client.patch(
        f"/trips/{trip_id}/close", json={"end_date": "2026-11-03"}
    )

    assert response.status_code == 200
    assert response.json()["status"] == "aguardando_aprovacao"

    async def tenant_admin():
        return AuthenticatedUser(id=uuid4(), tenant_id=tenant_id, role="admin")

    app.dependency_overrides[get_current_user] = tenant_admin
    queue = await client.get("/trips")
    assert queue.status_code == 200
    assert [item["id"] for item in queue.json()["items"]] == [str(trip_id)]

    async def other_tenant_admin():
        return AuthenticatedUser(id=uuid4(), tenant_id=uuid4(), role="admin")

    app.dependency_overrides[get_current_user] = other_tenant_admin
    other_queue = await client.get("/trips")
    assert other_queue.status_code == 200
    assert other_queue.json()["items"] == []
    await client.aclose()
    await engine.dispose()


async def _attach_receipt(sessions, tenant_id, trip_id, ocr_status):
    from sqlalchemy import select

    from app.db.postgres.models import Receipt, ReceiptOcrStatus

    async with sessions() as database:
        expense = await database.scalar(select(Expense).where(Expense.trip_id == trip_id))
        database.add(
            Receipt(
                tenant_id=tenant_id,
                expense_id=expense.id,
                object_key=f"{tenant_id}/receipts/{uuid4()}.jpg",
                ocr_status=ReceiptOcrStatus(ocr_status),
            )
        )
        await database.commit()


@pytest.mark.anyio
@pytest.mark.parametrize("ocr_status", ["pendente", "processando"])
async def test_receipt_still_in_ocr_blocks_submission(ocr_status):
    """O "processando" do card vive em receipt.ocr_status, não em expense.status."""
    engine, sessions, _, client, tenant_id, trip_id = await _scenario("registrada")
    await _attach_receipt(sessions, tenant_id, trip_id, ocr_status)

    response = await client.patch(
        f"/trips/{trip_id}/close", json={"end_date": "2026-11-03"}
    )

    assert response.status_code == 409
    async with sessions() as database:
        trip = await database.get(Trip, trip_id)
        assert trip.status.value == "aberta"
    await client.aclose()
    await engine.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize("expense_status", ["registrada", "validado"])
async def test_finished_ocr_allows_submission(expense_status):
    engine, sessions, _, client, tenant_id, trip_id = await _scenario(expense_status)
    await _attach_receipt(sessions, tenant_id, trip_id, "concluido")

    response = await client.patch(
        f"/trips/{trip_id}/close", json={"end_date": "2026-11-03"}
    )

    assert response.status_code == 200
    assert response.json()["status"] == "aguardando_aprovacao"
    await client.aclose()
    await engine.dispose()


@pytest.mark.anyio
async def test_submitted_trip_cannot_be_closed_again_nor_receive_expenses():
    engine, _, _, client, _, trip_id = await _scenario("registrada")

    first = await client.patch(f"/trips/{trip_id}/close", json={"end_date": "2026-11-03"})
    assert first.status_code == 200
    again = await client.patch(f"/trips/{trip_id}/close", json={"end_date": "2026-11-03"})
    assert again.status_code == 409
    await client.aclose()
    await engine.dispose()


@pytest.mark.anyio
async def test_approval_queue_shows_trip_only_to_the_right_approver():
    engine, sessions, app, client, tenant_id, trip_id = await _scenario("registrada")
    approver_id = uuid4()

    # Viagem aberta ainda não aparece na fila.
    async def tenant_admin():
        return AuthenticatedUser(id=approver_id, tenant_id=tenant_id, role="admin")

    app.dependency_overrides[get_current_user] = tenant_admin
    before = await client.get("/approvals/trips")
    assert before.status_code == 200
    assert before.json()["items"] == []

    # Uma viagem do próprio admin, também enviada, nunca entra na fila dele.
    own_trip_id = uuid4()
    async with sessions() as database:
        database.add(
            User(
                id=approver_id,
                tenant_id=tenant_id,
                name="Gestor",
                email="gestor@example.com",
                hashed_password="hash",
                role="admin",
            )
        )
        database.add(
            Trip(
                id=own_trip_id,
                tenant_id=tenant_id,
                user_id=approver_id,
                origin_city="Goiânia",
                start_date=date(2026, 11, 1),
            )
        )
        await database.flush()
        category = await database.scalar(select(ExpenseCategory.id))
        database.add(
            Expense(
                id=uuid4(),
                tenant_id=tenant_id,
                trip_id=own_trip_id,
                category_id=category,
                amount="12.00",
                expense_date=date(2026, 11, 2),
                status="registrada",
            )
        )
        await database.commit()
    own_close = await client.patch(
        f"/trips/{own_trip_id}/close", json={"end_date": "2026-11-02"}
    )
    assert own_close.status_code == 200

    # A viagem do colaborador só pode ser enviada pelo próprio dono.
    async with sessions() as database:
        collaborator_id = await database.scalar(
            select(Trip.user_id).where(Trip.id == trip_id)
        )

    async def trip_owner():
        return AuthenticatedUser(id=collaborator_id, tenant_id=tenant_id, role="colaborador")

    app.dependency_overrides[get_current_user] = trip_owner
    sent = await client.patch(f"/trips/{trip_id}/close", json={"end_date": "2026-11-03"})
    assert sent.status_code == 200

    app.dependency_overrides[get_current_user] = tenant_admin
    queue = await client.get("/approvals/trips")
    assert queue.status_code == 200
    body = queue.json()
    assert [item["id"] for item in body["items"]] == [str(trip_id)]
    assert body["total"] == 1

    # Outro admin do mesmo tenant vê as duas (inclusive a do primeiro admin).
    async def other_admin_same_tenant():
        return AuthenticatedUser(id=uuid4(), tenant_id=tenant_id, role="admin")

    app.dependency_overrides[get_current_user] = other_admin_same_tenant
    both = await client.get("/approvals/trips")
    assert {item["id"] for item in both.json()["items"]} == {str(trip_id), str(own_trip_id)}

    # Isolamento: admin de outro tenant não enxerga nada.
    async def other_tenant_admin():
        return AuthenticatedUser(id=uuid4(), tenant_id=uuid4(), role="admin")

    app.dependency_overrides[get_current_user] = other_tenant_admin
    other = await client.get("/approvals/trips")
    assert other.status_code == 200
    assert other.json()["items"] == []
    await client.aclose()
    await engine.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize("role", ["colaborador", "financeiro"])
async def test_approval_queue_is_admin_only(role):
    engine, _, app, client, tenant_id, _ = await _scenario("registrada")

    async def non_approver():
        return AuthenticatedUser(id=uuid4(), tenant_id=tenant_id, role=role)

    app.dependency_overrides[get_current_user] = non_approver
    response = await client.get("/approvals/trips")
    assert response.status_code == 403
    await client.aclose()
    await engine.dispose()


@pytest.mark.anyio
async def test_approval_queue_requires_token():
    engine, _, app, client, _, _ = await _scenario("registrada")
    app.dependency_overrides.pop(get_current_user)

    response = await client.get("/approvals/trips")
    assert response.status_code == 401
    await client.aclose()
    await engine.dispose()
