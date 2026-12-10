"""S6-02: JWT real, PostgreSQL/RLS e MongoDB reais nas rotas integradas."""
import os
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.db.postgres.models import Expense, Receipt, Trip, TripStatus, User, UserRole
from app.db.mongo.collections import MongoApprovalAuditCollection
from app.presentation.http.trips import get_approval_audit_collection_dep
from app.presentation.http.analytics import get_analytics_session
from test_s5_03_ocr_persistence import (
    case, client, persist, read_rows, correction_payload, anyio_backend,
)

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(os.getenv("S503_REAL_DATABASES") != "1", reason="Exige PostgreSQL/RLS e MongoDB reais"),
]


@pytest.fixture
async def isolated(case):
    foreign_owner = uuid4()
    foreign_trip = uuid4()
    foreign_expense = uuid4()
    foreign_receipt = uuid4()
    async with case.initial_data.begin() as db:
        db.add(User(
            id=foreign_owner, tenant_id=case.other_tenant, name="Pessoa B",
            email="s602@example.invalid", hashed_password="fixture", role=UserRole.colaborador,
        ))
        await db.flush()
        db.add(Trip(
            id=foreign_trip, tenant_id=case.other_tenant, user_id=foreign_owner,
            origin_city="Cidade B", start_date=date(2026, 11, 6), status=TripStatus.aberta,
            approval_status="pendente",
        ))
        await db.flush()
        db.add(Expense(
            id=foreign_expense, tenant_id=case.other_tenant, trip_id=foreign_trip,
            category_id=case.foreign_category, amount=Decimal("9876.54"),
            expense_date=date(2026, 11, 6), status="registrada", has_receipt=True,
        ))
        await db.flush()
        db.add(Receipt(
            id=foreign_receipt, tenant_id=case.other_tenant, expense_id=foreign_expense,
            object_key=f"{case.other_tenant}/receipts/b.jpg",
        ))
    case.foreign_owner = foreign_owner
    case.foreign_trip = foreign_trip
    case.foreign_expense = foreign_expense
    case.foreign_receipt = foreign_receipt
    yield case


async def api(case, role, tenant=None, owner=None):
    http = client(case, role, user_id=owner or uuid4(), tenant_id=tenant or case.tenant)
    # As rotas usam as mesmas sessões com role api_user e contexto do token.
    async def sessions():
        async with case.sessions() as db:
            yield db
    http._transport.app.dependency_overrides[get_analytics_session] = sessions
    return http


async def test_ocr_document_known_id_does_not_cross_tenants(isolated):
    c = isolated
    await persist(c)
    _, receipt = await read_rows(c)
    document = await c.raw_mongo.find_one({"_id": receipt.mongo_ref_id})
    async with await api(c, "admin") as http:
        response = await http.get(f"/expenses/{c.expense}/ocr")
        assert response.status_code == 200
        assert "ocr_text" not in response.json()
        assert "mongo_ref_id" not in response.json()
    async with await api(c, "admin", c.other_tenant) as http:
        assert (await http.get(f"/expenses/{c.expense}/ocr")).status_code == 404

    # Uma referência válida de A em nota de B também precisa ser rejeitada pelo Mongo.
    async with c.initial_data.begin() as db:
        (await db.get(Receipt, c.foreign_receipt)).mongo_ref_id = receipt.mongo_ref_id
    async with await api(c, "admin", c.other_tenant) as http:
        response = await http.get(f"/expenses/{c.foreign_expense}/ocr")
        assert response.status_code == 503
        assert "extraction" not in response.json()
    assert await c.raw_mongo.find_one({"_id": receipt.mongo_ref_id}) == document


async def test_correction_denies_other_owner_and_tenant_without_writes(isolated):
    c = isolated
    async with c.initial_data.begin() as db:
        (await db.get(Expense, c.expense)).status = "revisar"
    for role, tenant, owner in (
        ("admin", c.other_tenant, uuid4()),
        ("colaborador", c.tenant, uuid4()),
    ):
        async with await api(c, role, tenant, owner) as http:
            assert (await http.patch(
                f"/expenses/{c.expense}/ocr", json=correction_payload(c),
            )).status_code == 404
    expense, _ = await read_rows(c)
    assert (expense.status, expense.amount) == ("revisar", Decimal("50.00"))
    async with await api(c, "colaborador", owner=c.owner) as http:
        assert (await http.patch(
            f"/expenses/{c.expense}/ocr", json=correction_payload(c),
        )).status_code == 200


async def test_approval_denies_foreign_read_and_decisions_without_audit(isolated):
    c = isolated
    async with c.initial_data.begin() as db:
        trip = await db.get(Trip, c.foreign_trip)
        trip.status = TripStatus.aguardando_aprovacao
        trip.end_date = date(2026, 11, 8)
    audit_raw = c.raw_mongo.database["s602_audit_" + uuid4().hex]
    audit = MongoApprovalAuditCollection(audit_raw)
    try:
        async with await api(c, "admin") as http:
            http._transport.app.dependency_overrides[get_approval_audit_collection_dep] = lambda: audit
            listing = await http.get("/trips")
            assert listing.status_code == 200
            assert str(c.foreign_trip) not in str(listing.json())
            assert (await http.get(f"/trips/{c.foreign_trip}")).status_code == 404
            assert (await http.post(f"/trips/{c.foreign_trip}/approve")).status_code == 404
            assert (await http.post(f"/trips/{c.foreign_trip}/reject", json={"reason": "Teste"})).status_code == 404
        assert await audit_raw.count_documents({}) == 0
        async with c.initial_data() as db:
            assert (await db.get(Trip, c.foreign_trip)).status == TripStatus.aguardando_aprovacao
        async with await api(c, "admin", c.other_tenant) as http:
            http._transport.app.dependency_overrides[get_approval_audit_collection_dep] = lambda: audit
            assert (await http.post(f"/trips/{c.foreign_trip}/approve")).status_code == 200
        assert await audit_raw.count_documents({"tenant_id": str(c.other_tenant)}) == 1
    finally:
        await audit_raw.drop()


async def test_dashboard_ignores_foreign_tenant_values_and_filters(isolated):
    c = isolated
    # O dashboard só soma viagens aprovadas (commit 19b0129); as duas do cenário nascem abertas.
    async with c.initial_data.begin() as db:
        for trip_id in (c.trip, c.foreign_trip):
            trip = await db.get(Trip, trip_id)
            trip.status = TripStatus.aprovada
            trip.end_date = date(2026, 11, 8)
    async with await api(c, "admin") as http:
        before = await http.get("/analytics/dashboard")
        assert before.status_code == 200
        assert Decimal(str(before.json()["total_spent"])) == Decimal("50.00")
        assert str(c.foreign_trip) not in str(before.json())
        async with c.initial_data.begin() as db:
            (await db.get(Expense, c.foreign_expense)).amount = Decimal("99999.99")
        after = await http.get(f"/analytics/dashboard?tenant_id={c.other_tenant}")
        assert after.status_code == 200
        expected = before.json()
        observed = after.json()
        # A primeira resposta usa objetos recém-criados; a seguinte os relê do banco.
        # Normalizar só a representação de fuso do timestamp calculado.
        from datetime import datetime, timezone
        for response in (expected, observed):
            response["forecasts"].sort(key=lambda forecast: forecast["id"])
            for forecast in response["forecasts"]:
                timestamp = datetime.fromisoformat(forecast["calculated_at"].replace("Z", "+00:00"))
                forecast["calculated_at"] = timestamp.replace(tzinfo=timezone.utc).isoformat()
        assert observed == expected
    async with await api(c, "admin", c.other_tenant) as http:
        own = await http.get("/analytics/dashboard")
        assert own.status_code == 200
        assert Decimal(str(own.json()["total_spent"])) == Decimal("99999.99")
    async with await api(c, "colaborador", owner=c.owner) as http:
        assert (await http.get("/analytics/dashboard")).status_code == 403
    from app.core.middleware.tenant_context import tenant_context
    tenant_token = tenant_context.set(str(c.tenant))
    try:
        async with c.sessions() as db:
            assert await db.scalar(text("SELECT current_user")) == "api_user"
            assert await db.get(Expense, c.foreign_expense) is None
            assert await db.get(Trip, c.foreign_trip) is None
    finally:
        tenant_context.reset(tenant_token)
