from datetime import date, datetime, timezone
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
from app.modules.analytics.dashboard import InvalidPeriod, resolve_period
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.trips import (
    get_approval_audit_collection_dep,
    session as trips_session,
)


TENANT_A = UUID("a1111111-1111-1111-1111-111111111111")
TENANT_B = UUID("b2222222-2222-2222-2222-222222222222")
ADMIN_ID = UUID("a0000000-0000-0000-0000-00000000000a")
FINANCE_ID = UUID("a0000000-0000-0000-0000-00000000000f")
COLLAB_ID = UUID("a0000000-0000-0000-0000-00000000000c")
COLLAB_B_ID = UUID("b0000000-0000-0000-0000-00000000000c")
FOOD_ID = UUID("f0000000-0000-0000-0000-000000000001")
HOTEL_ID = UUID("f0000000-0000-0000-0000-000000000002")
FOOD_B_ID = UUID("f0000000-0000-0000-0000-0000000000b1")
PERIOD = "/analytics/dashboard?from=2026-06&to=2026-11"


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def _build_scenario():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    trips = {
        # nome: (tenant, dono, status, enviada, decidida)
        "approved": (TENANT_A, COLLAB_ID, TripStatus.aprovada, utc(2026, 10, 1, 12), utc(2026, 10, 2, 12)),
        "rejected": (TENANT_A, COLLAB_ID, TripStatus.rejeitada, utc(2026, 10, 10, 12), utc(2026, 10, 10, 18)),
        # Decidida às 01h UTC de 1/12, ou seja, 22h de 30/11 em São Paulo: conta em novembro.
        "late_night": (TENANT_A, COLLAB_ID, TripStatus.aprovada, utc(2026, 11, 30, 20), utc(2026, 12, 1, 1)),
        "legacy_decided": (TENANT_A, COLLAB_ID, TripStatus.aprovada, None, None),
        "pending_old": (TENANT_A, COLLAB_ID, TripStatus.aguardando_aprovacao, utc(2026, 11, 1, 10), None),
        "pending_new": (TENANT_A, COLLAB_ID, TripStatus.aguardando_aprovacao, utc(2026, 11, 5, 10), None),
        "pending_legacy": (TENANT_A, COLLAB_ID, TripStatus.aguardando_aprovacao, None, None),
        "open": (TENANT_A, COLLAB_ID, TripStatus.aberta, None, None),
        "other_tenant": (TENANT_B, COLLAB_B_ID, TripStatus.aprovada, utc(2026, 10, 1), utc(2026, 10, 30)),
    }
    trip_ids = {name: uuid4() for name in trips}
    expenses = [
        # viagem, categoria, valor, data, status da despesa
        ("approved", FOOD_ID, "100.00", date(2026, 10, 2), "aprovada"),
        ("approved", HOTEL_ID, "50.00", date(2026, 10, 2), "rejeitada"),
        ("rejected", FOOD_ID, "999.00", date(2026, 10, 11), "registrada"),
        ("legacy_decided", FOOD_ID, "10.00", date(2026, 9, 15), "registrada"),
        ("pending_old", FOOD_ID, "30.00", date(2026, 11, 1), "registrada"),
        ("pending_new", HOTEL_ID, "20.00", date(2026, 11, 4), "registrada"),
        ("legacy_decided", FOOD_ID, "70.00", date(2026, 4, 10), "registrada"),  # fora do período
        ("other_tenant", FOOD_B_ID, "5000.00", date(2026, 10, 5), "registrada"),
        # viagem aberta ainda fora de qualquer total; precisa de despesa para poder ser enviada
        ("open", FOOD_ID, "15.00", date(2026, 9, 2), "registrada"),
    ]
    async with sessions() as database:
        database.add_all([
            Tenant(id=TENANT_A, name="Tenant A", cnpj="11222333000181"),
            Tenant(id=TENANT_B, name="Tenant B", cnpj="11444777000161"),
        ])
        database.add_all([
            User(id=ADMIN_ID, tenant_id=TENANT_A, name="Gestora", email="admin@a.example",
                 hashed_password="hash", role=UserRole.admin),
            User(id=FINANCE_ID, tenant_id=TENANT_A, name="Financeiro", email="fin@a.example",
                 hashed_password="hash", role=UserRole.financeiro),
            User(id=COLLAB_ID, tenant_id=TENANT_A, name="Colaboradora", email="colab@a.example",
                 hashed_password="hash", role=UserRole.colaborador),
            User(id=COLLAB_B_ID, tenant_id=TENANT_B, name="Colaborador B", email="colab@b.example",
                 hashed_password="hash", role=UserRole.colaborador),
        ])
        database.add_all([
            ExpenseCategory(id=FOOD_ID, tenant_id=TENANT_A, name="Alimentação", active=True),
            ExpenseCategory(id=HOTEL_ID, tenant_id=TENANT_A, name="Hospedagem", active=True),
            ExpenseCategory(id=FOOD_B_ID, tenant_id=TENANT_B, name="Alimentação", active=True),
        ])
        for name, (tenant_id, user_id, trip_status, submitted_at, decided_at) in trips.items():
            database.add(Trip(
                id=trip_ids[name], tenant_id=tenant_id, user_id=user_id, origin_city="Brasília",
                start_date=date(2026, 9, 1),
                end_date=None if trip_status == TripStatus.aberta else date(2026, 9, 3),
                status=trip_status, submitted_at=submitted_at, decided_at=decided_at,
                created_at=utc(2026, 9, 1),
            ))
        await database.flush()
        for trip_name, category_id, amount, expense_date, expense_status in expenses:
            database.add(Expense(
                id=uuid4(), tenant_id=trips[trip_name][0], trip_id=trip_ids[trip_name],
                category_id=category_id, amount=Decimal(amount), expense_date=expense_date,
                status=expense_status, policy_reasons=[],
            ))
        await database.commit()

    current = {"user": AuthenticatedUser(id=ADMIN_ID, tenant_id=TENANT_A, role="admin")}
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
    return engine, sessions, client, current, trip_ids


@pytest.mark.anyio
async def test_dashboard_aggregates_spending_pending_and_approval_time():
    engine, _, client, _, trip_ids = await _build_scenario()

    response = await client.get(PERIOD)

    assert response.status_code == 200
    body = response.json()
    assert body["period"] == {"start": "2026-06", "end": "2026-11", "timezone": "America/Sao_Paulo"}
    assert body["currency"] == "BRL"
    # Só viagens aprovadas: ficam de fora a despesa rejeitada (50), a viagem rejeitada (999),
    # as viagens aguardando aprovação (30 e 20), o mês fora do período (70) e o outro tenant (5000).
    assert body["amount"] == "110.00"
    assert body["expense_count"] == 2
    assert [(c["category_name"], c["amount"], c["expense_count"]) for c in body["by_category"]] == [
        ("Alimentação", "110.00", 2),
    ]
    assert [(m["month"], m["amount"]) for m in body["by_month"]] == [
        ("2026-06", "0.00"), ("2026-07", "0.00"), ("2026-08", "0.00"),
        ("2026-09", "10.00"), ("2026-10", "100.00"), ("2026-11", "0.00"),
    ]

    pending = body["pending_approval"]
    assert pending["count"] == 3
    assert pending["amount"] == "50.00"
    assert [UUID(t["trip_id"]) for t in pending["oldest"]] == [
        trip_ids["pending_legacy"], trip_ids["pending_old"], trip_ids["pending_new"],
    ]
    assert pending["oldest"][0]["waiting_seconds"] is None
    assert pending["oldest"][1]["user_name"] == "Colaboradora"
    assert pending["oldest"][1]["amount"] == "30.00"
    assert pending["oldest"][1]["waiting_seconds"] > 0

    approval = body["approval_time"]
    # 24 h (aprovada), 6 h (rejeitada) e 5 h (decidida em 30/11 no fuso de SP);
    # a viagem sem instantes, decidida antes da S6-06, fica fora.
    assert approval["decided_trips"] == 3
    assert approval["average_seconds"] == (86400 + 21600 + 18000) // 3
    by_month = {m["month"]: (m["average_seconds"], m["decided_trips"]) for m in approval["by_month"]}
    assert by_month["2026-10"] == (54000, 2)
    assert by_month["2026-11"] == (18000, 1)
    assert by_month["2026-06"] == (None, 0)
    await engine.dispose()


@pytest.mark.anyio
async def test_range_totals_ignore_open_pending_and_rejected_trips():
    engine, _, client, _, _ = await _build_scenario()

    # Novembro tem só viagens aguardando aprovação (30 + 20): nada de gasto aprovado.
    november = (await client.get("/analytics/dashboard?from=2026-11&to=2026-11")).json()
    assert (november["amount"], november["expense_count"]) == ("0.00", 0)
    assert november["by_category"] == []
    assert november["by_month"][0]["amount"] == "0.00"
    # O que está em análise continua visível, mas separado do gasto aprovado.
    assert november["pending_approval"]["count"] == 3
    assert november["pending_approval"]["amount"] == "50.00"

    # Outubro: só a viagem aprovada (100); a rejeitada (999) e a despesa rejeitada (50) ficam fora.
    october = (await client.get("/analytics/dashboard?from=2026-10&to=2026-10")).json()
    assert (october["amount"], october["expense_count"]) == ("100.00", 1)

    # Período inteiro: 100 (out) + 10 (set, viagem aprovada antiga); pendentes e rejeitada fora.
    full_period = (await client.get("/analytics/dashboard?from=2026-06&to=2026-11")).json()
    assert full_period["amount"] == "110.00"
    await engine.dispose()


@pytest.mark.anyio
async def test_dashboard_is_scoped_to_the_token_tenant():
    engine, _, client, current, _ = await _build_scenario()

    own = (await client.get(PERIOD)).json()
    forged = await client.get(f"{PERIOD}&tenant_id={TENANT_B}")
    assert forged.status_code == 200

    def _stable(payload: dict) -> dict:
        # waiting_seconds depende de "agora" e muda entre duas chamadas seguidas.
        for trip in payload["pending_approval"]["oldest"]:
            trip.pop("waiting_seconds", None)
        return payload

    assert _stable(forged.json()) == _stable(own)

    current["user"] = AuthenticatedUser(id=uuid4(), tenant_id=TENANT_B, role="admin")
    other = (await client.get(PERIOD)).json()
    assert other["amount"] == "5000.00"
    assert other["pending_approval"]["count"] == 0
    assert other["approval_time"]["decided_trips"] == 1
    await engine.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize(("role", "expected"), [
    ("admin", 200), ("financeiro", 200), ("colaborador", 403),
])
async def test_dashboard_is_limited_to_admin_and_finance(role, expected):
    engine, _, client, current, _ = await _build_scenario()
    current["user"] = AuthenticatedUser(id=FINANCE_ID, tenant_id=TENANT_A, role=role)

    assert (await client.get(PERIOD)).status_code == expected
    await engine.dispose()


@pytest.mark.anyio
async def test_super_admin_without_tenant_is_forbidden():
    engine, _, client, current, _ = await _build_scenario()
    current["user"] = AuthenticatedUser(id=uuid4(), tenant_id=None, role="super_admin")

    assert (await client.get(PERIOD)).status_code == 403
    await engine.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize("query", [
    "from=2026-11&to=2026-06",
    "from=2024-01&to=2026-01",
    "from=2026-13",
    "to=2026-6",
])
async def test_dashboard_rejects_invalid_periods(query):
    engine, _, client, _, _ = await _build_scenario()

    assert (await client.get(f"/analytics/dashboard?{query}")).status_code == 422
    await engine.dispose()


def test_period_defaults_to_last_six_months_in_sao_paulo():
    # 02h UTC de 1/12 ainda é 30/11 em São Paulo.
    period = resolve_period(None, None, utc(2026, 12, 1, 2))
    assert (period.first_month, period.last_month) == (date(2026, 6, 1), date(2026, 11, 1))
    assert len(resolve_period("2025-01", "2026-12", utc(2026, 1, 1)).months) == 24
    with pytest.raises(InvalidPeriod):
        resolve_period("2024-12", "2026-12", utc(2026, 1, 1))


@pytest.mark.anyio
async def test_submission_and_decision_record_their_timestamps():
    engine, sessions, client, current, trip_ids = await _build_scenario()
    before = datetime.now(timezone.utc)

    current["user"] = AuthenticatedUser(id=COLLAB_ID, tenant_id=TENANT_A, role="colaborador")
    closed = await client.patch(f"/trips/{trip_ids['open']}/close", json={"end_date": "2026-09-03"})
    assert closed.status_code == 200, closed.text

    current["user"] = AuthenticatedUser(id=ADMIN_ID, tenant_id=TENANT_A, role="admin")
    pending = await client.get("/analytics/dashboard?months=1&horizon_months=1")
    assert pending.status_code == 200, pending.text
    assert trip_ids["open"].hex in {item["trip_id"].replace("-", "") for item in pending.json()["pending_approval_trips"]}

    decided = await client.post(f"/trips/{trip_ids['open']}/approve")
    assert decided.status_code == 200, decided.text

    dashboard = await client.get("/analytics/dashboard?months=1&horizon_months=1")
    assert dashboard.status_code == 200, dashboard.text
    assert dashboard.json()["approved_trips_count"] == 4
    assert dashboard.json()["average_approval_time_hours"] > 8.0

    async with sessions() as database:
        trip = await database.get(Trip, trip_ids["open"])
    submitted_at = trip.submitted_at.replace(tzinfo=timezone.utc)
    decided_at = trip.decided_at.replace(tzinfo=timezone.utc)
    assert before <= submitted_at <= decided_at
    assert trip.approved_at is not None
    assert trip.approved_at.replace(tzinfo=timezone.utc) == decided_at
    await engine.dispose()


@pytest.mark.anyio
async def test_dashboard_contract_is_a_superset_for_both_frontend_query_shapes():
    engine, _, client, _, _ = await _build_scenario()

    indicator_response = await client.get("/analytics/dashboard?from=2026-06&to=2026-11")
    predictive_response = await client.get("/analytics/dashboard?months=6&horizon_months=3")

    assert indicator_response.status_code == predictive_response.status_code == 200
    indicators = indicator_response.json()
    predictive = predictive_response.json()

    assert {
        "period", "currency", "amount", "expense_count", "by_category", "by_month",
        "pending_approval", "approval_time", "tenant_id",
    } <= indicators.keys()
    assert {
        "tenant_id", "total_spent", "spending_by_category", "spending_by_month",
        "pending_approval_count", "pending_approval_trips", "average_approval_time_hours",
        "approved_trips_count", "forecasts", "forecast_by_category",
    } <= predictive.keys()
    assert {"month", "amount", "expense_count"} <= indicators["by_month"][0].keys()
    assert {"count", "amount", "oldest"} <= indicators["pending_approval"].keys()
    assert {
        "trip_id", "user_id", "user_name", "origin_city", "start_date", "end_date",
        "submitted_at", "waiting_seconds", "amount",
    } <= indicators["pending_approval"]["oldest"][0].keys()
    assert {"average_seconds", "decided_trips", "by_month"} <= indicators["approval_time"].keys()
    assert {"month", "total_amount", "by_category"} <= predictive["spending_by_month"][0].keys()
    assert {"category_id", "category_name", "total_amount", "percentage", "expense_count"} <= predictive["spending_by_category"][0].keys()
    assert {
        "trip_id", "user_id", "user_name", "origin_city", "start_date", "end_date",
        "closed_at", "total_amount", "expense_count",
    } <= predictive["pending_approval_trips"][0].keys()
    assert {"category_id", "category_name", "historical_monthly_average", "next_month_predicted_amount", "method", "window_months", "predictions"} <= predictive["forecast_by_category"][0].keys()
    assert {"month", "forecast_month", "predicted_amount"} <= predictive["forecast_by_category"][0]["predictions"][0].keys()
    await engine.dispose()


@pytest.mark.anyio
async def test_recalculate_excludes_rejected_trip_from_forecast():
    engine, _, client, _, _ = await _build_scenario()

    response = await client.post(
        "/analytics/forecasts/recalculate",
        json={
            "window_months": 1,
            "horizon_months": 1,
            "reference_month": "2026-10-01",
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["period"] is not None
    assert body["pending_approval"] is not None
    assert body["approval_time"] is not None
    assert len(body["by_month"]) == len(body["spending_by_month"]) == 1
    food = next(
        item for item in body["forecast_by_category"]
        if item["category_name"] == "Alimentação"
    )
    # Aprovada = R$ 100; rejeitada = R$ 999. The latter must not enter the WMA.
    assert food["next_month_predicted_amount"] == "100.00"
    await engine.dispose()
