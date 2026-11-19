"""O seed base (Empresa A/B) grava viagens no fluxo real de aprovação, e a fila do gestor
concorda com o dashboard: o bug era o seed criar `encerrada` + `approval_status` (legado)."""
import asyncio
from uuid import UUID

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.mongo.collections import InMemoryApprovalAuditCollection
from app.db.postgres.models import Base, Expense, Trip, TripStatus
from app.db.seed import seed_demo_data
from app.domain.auth import AuthenticatedUser
from app.main import create_app
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.trips import get_approval_audit_collection_dep, session as trips_session

TENANT_A = UUID("bc715849-43e7-4ffd-9a02-f1d886be6567")
TENANT_B = UUID("74377a81-dd68-4f36-b2ef-09bbe9db260a")
ADMIN_A = UUID("00000000-0000-0000-0000-000000000101")
ADMIN_B = UUID("00000000-0000-0000-0000-000000000201")
EXPECTED = {
    # tenant: (admin, abertas, aguardando, aprovadas, rejeitadas)
    TENANT_A: (ADMIN_A, 1, 2, 6, 1),
    TENANT_B: (ADMIN_B, 1, 1, 6, 1),
}


async def _seeded_engine():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session:
        await seed_demo_data(session)
        await session.commit()
    return engine, sessions


def test_base_seed_uses_the_real_approval_model_for_every_trip():
    async def scenario():
        engine, sessions = await _seeded_engine()
        async with sessions() as db:
            trips = (await db.scalars(select(Trip))).all()
            expenses = (await db.scalars(select(Expense))).all()
        await engine.dispose()

        assert all(t.status != TripStatus.encerrada for t in trips)
        by_trip: dict[UUID, list[str]] = {}
        for e in expenses:
            by_trip.setdefault(e.trip_id, []).append(e.status)

        for tenant_id, (admin, abertas, aguardando, aprovadas, rejeitadas) in EXPECTED.items():
            mine = [t for t in trips if t.tenant_id == tenant_id]
            count = lambda status: [t for t in mine if t.status == status]  # noqa: E731
            assert len(count(TripStatus.aberta)) == abertas
            assert len(count(TripStatus.aguardando_aprovacao)) == aguardando
            assert len(count(TripStatus.aprovada)) == aprovadas
            assert len(count(TripStatus.rejeitada)) == rejeitadas

            for trip in count(TripStatus.aberta):
                assert trip.end_date is None and trip.submitted_at is None
                assert trip.approval_status == "pendente"
                assert set(by_trip[trip.id]) == {"registrada"}
            for trip in count(TripStatus.aguardando_aprovacao):
                assert trip.submitted_at is not None and trip.decided_at is None
                assert trip.decided_by_user_id is None and trip.rejection_reason is None
                assert (trip.approval_status, trip.closed_at) == ("aguardando_aprovacao", trip.submitted_at)
                assert set(by_trip[trip.id]) == {"registrada"}
            for trip in count(TripStatus.aprovada):
                assert trip.submitted_at <= trip.decided_at
                assert trip.decided_by_user_id == admin and trip.rejection_reason is None
                assert (trip.approval_status, trip.approved_at) == ("aprovada", trip.decided_at)
                assert set(by_trip[trip.id]) == {"aprovada"}
            for trip in count(TripStatus.rejeitada):
                assert trip.submitted_at <= trip.decided_at
                assert trip.decided_by_user_id == admin and trip.rejection_reason
                assert (trip.approval_status, trip.approved_at) == ("rejeitada", None)
                assert "rejeitada" in by_trip[trip.id]
                assert set(by_trip[trip.id]) <= {"rejeitada", "aprovada"}

    asyncio.run(scenario())


def test_base_seed_is_idempotent_for_the_real_model():
    async def scenario():
        engine, sessions = await _seeded_engine()
        async with sessions() as db:
            first = {t.id: (t.status, t.decided_at) for t in (await db.scalars(select(Trip))).all()}
            await seed_demo_data(db)
            await db.commit()
            again = {t.id: (t.status, t.decided_at) for t in (await db.scalars(select(Trip))).all()}
        await engine.dispose()
        assert first == again and len(first) == sum(sum(v[1:]) for v in EXPECTED.values())

    asyncio.run(scenario())


def test_seeded_approval_queue_matches_the_dashboard_pending_count():
    """O sintoma original: dashboard com 'aguardando aprovação: 2' e a fila vazia."""
    async def scenario():
        engine, sessions = await _seeded_engine()
        app = create_app()
        caller = {"user": None}

        async def user_override():
            return caller["user"]

        async def session_override():
            async with sessions() as db:
                yield db

        app.dependency_overrides[get_current_user] = user_override
        app.dependency_overrides[trips_session] = session_override
        app.dependency_overrides[get_approval_audit_collection_dep] = (
            lambda: InMemoryApprovalAuditCollection()
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for tenant_id, (admin, _, aguardando, _, _) in EXPECTED.items():
                caller["user"] = AuthenticatedUser(id=admin, tenant_id=tenant_id, role="admin")
                queue = (await client.get("/approvals/trips")).json()
                dashboard = (await client.get("/analytics/dashboard?months=6&horizon_months=3")).json()
                assert queue["total"] == len(queue["items"]) == aguardando
                assert dashboard["pending_approval_count"] == queue["total"]
                assert {i["id"] for i in queue["items"]} == {
                    str(i["trip_id"]) for i in dashboard["pending_approval_trips"]
                }

            rejected = (await client.get("/trips", params={"status": "rejeitada"})).json()
            assert rejected["total"] == 1, "a viagem rejeitada do seed aparece na listagem"
        await engine.dispose()

    asyncio.run(scenario())
