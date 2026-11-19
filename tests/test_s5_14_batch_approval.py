"""S5-14 · Aprovação em lote das viagens conformes selecionadas no Kanban."""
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
    Receipt,
    ReceiptOcrStatus,
    Tenant,
    Trip,
    TripStatus,
    User,
    UserRole,
)
from app.domain.auth import AuthenticatedUser
from app.infrastructure.notifications import InMemoryNotificationStore
from app.main import create_app
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.notifications import get_email_sender, get_notification_store
from app.presentation.http.trips import get_approval_audit_collection_dep
from app.presentation.http.trips import session as trips_session

TENANT_A = UUID("a1111111-1111-1111-1111-111111111111")
TENANT_B = UUID("b2222222-2222-2222-2222-222222222222")
COLLAB = UUID("c3333333-3333-3333-3333-333333333333")
COLLAB_2 = UUID("c4444444-4444-4444-4444-444444444444")
ADMIN = UUID("d4444444-4444-4444-4444-444444444444")
ADMIN_B = UUID("d5555555-5555-5555-5555-555555555555")
CATEGORY = UUID("aaaaaaaa-0000-0000-0000-000000000001")
CATEGORY_B = UUID("aaaaaaaa-0000-0000-0000-000000000002")

# nome → (dono, tenant, status da viagem, despesas [(policy_status, status, ocr)])
TRIPS = {
    "ok_1": (COLLAB, TENANT_A, "aguardando_aprovacao", [("conforme", "registrada", None)] * 2),
    "ok_2": (COLLAB_2, TENANT_A, "aguardando_aprovacao",
             [("conforme", "validado", ReceiptOcrStatus.concluido)]),
    "alerta": (COLLAB, TENANT_A, "aguardando_aprovacao",
               [("conforme", "registrada", None), ("alerta", "registrada", None)]),
    "violacao": (COLLAB, TENANT_A, "aguardando_aprovacao", [("violacao", "registrada", None)]),
    "sem_politica": (COLLAB, TENANT_A, "aguardando_aprovacao", [(None, "registrada", None)]),
    "revisar": (COLLAB, TENANT_A, "aguardando_aprovacao", [("conforme", "revisar", None)]),
    "ocr": (COLLAB, TENANT_A, "aguardando_aprovacao",
            [("conforme", "registrada", ReceiptOcrStatus.processando)]),
    "despesa_rejeitada": (COLLAB, TENANT_A, "aguardando_aprovacao",
                          [("conforme", "rejeitada", None)]),
    "propria": (ADMIN, TENANT_A, "aguardando_aprovacao", [("conforme", "registrada", None)]),
    "aberta": (COLLAB, TENANT_A, "aberta", [("conforme", "registrada", None)]),
    "outro_tenant": (UUID("c9999999-9999-9999-9999-999999999999"), TENANT_B,
                     "aguardando_aprovacao", [("conforme", "registrada", None)]),
}
COMPLIANT = {"ok_1", "ok_2"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeEmail:
    def __init__(self):
        self.sent = []

    async def send(self, *, to, subject, body):
        self.sent.append(to)


class BrokenAudit:
    async def record(self, **fields):
        raise RuntimeError("mongo fora do ar")


async def _scenario():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    ids = {name: uuid4() for name in TRIPS}
    async with sessions() as db:
        db.add(Tenant(id=TENANT_A, name="A", cnpj="11222333000181"))
        db.add(Tenant(id=TENANT_B, name="B", cnpj="11444777000161"))
        for uid, tenant, name, role in (
            (COLLAB, TENANT_A, "Ana", UserRole.colaborador),
            (COLLAB_2, TENANT_A, "Bruno", UserRole.colaborador),
            (ADMIN, TENANT_A, "Gestor", UserRole.admin),
            (ADMIN_B, TENANT_B, "Gestor B", UserRole.admin),
            (TRIPS["outro_tenant"][0], TENANT_B, "Carla", UserRole.colaborador),
        ):
            db.add(User(id=uid, tenant_id=tenant, name=name, email=f"{uid.hex[:6]}@x.com",
                        hashed_password="h", role=role))
        db.add(ExpenseCategory(id=CATEGORY, tenant_id=TENANT_A, name="Alimentação", active=True))
        db.add(ExpenseCategory(id=CATEGORY_B, tenant_id=TENANT_B, name="Alimentação", active=True))
        await db.flush()
        for name, (owner, tenant, trip_status, expenses) in TRIPS.items():
            db.add(Trip(
                id=ids[name], tenant_id=tenant, user_id=owner, origin_city=name,
                start_date=date(2026, 11, 1),
                end_date=None if trip_status == "aberta" else date(2026, 11, 3),
                status=TripStatus(trip_status),
            ))
            await db.flush()
            for policy, exp_status, ocr in expenses:
                expense = Expense(
                    tenant_id=tenant, trip_id=ids[name],
                    category_id=CATEGORY if tenant == TENANT_A else CATEGORY_B,
                    amount=Decimal("50.00"), expense_date=date(2026, 11, 2),
                    status=exp_status, policy_status=policy,
                )
                db.add(expense)
                await db.flush()
                if ocr is not None:
                    db.add(Receipt(tenant_id=tenant, expense_id=expense.id,
                                   object_key=f"{tenant}/receipts/{uuid4()}.jpg", ocr_status=ocr))
        await db.commit()

    ctx = {
        "engine": engine, "sessions": sessions, "ids": ids,
        "user": AuthenticatedUser(id=ADMIN, tenant_id=TENANT_A, role="admin"),
        "audit": InMemoryApprovalAuditCollection(),
        "store": InMemoryNotificationStore(),
        "email": FakeEmail(),
    }
    app = create_app()

    async def user_override():
        return ctx["user"]

    async def session_override():
        async with sessions() as database:
            yield database

    app.dependency_overrides[get_current_user] = user_override
    app.dependency_overrides[trips_session] = session_override
    app.dependency_overrides[get_approval_audit_collection_dep] = lambda: ctx["audit"]
    app.dependency_overrides[get_notification_store] = lambda: ctx["store"]
    app.dependency_overrides[get_email_sender] = lambda: ctx["email"]
    ctx["app"] = app
    ctx["client"] = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    return ctx


async def _close(ctx):
    await ctx["client"].aclose()
    await ctx["engine"].dispose()


async def _status(ctx, name):
    async with ctx["sessions"]() as db:
        return (await db.get(Trip, ctx["ids"][name])).status.value


def _batch(ctx, *names):
    return ctx["client"].post(
        "/approvals/trips/approve", json={"trip_ids": [str(ctx["ids"][n]) for n in names]}
    )


# ------------------------------------------------------------------ lote


@pytest.mark.anyio
async def test_batch_approves_only_compliant_trips_and_explains_the_rest():
    ctx = await _scenario()
    order = list(TRIPS)

    response = await _batch(ctx, *order)

    assert response.status_code == 200
    body = response.json()
    assert {t["id"] for t in body["approved"]} == {str(ctx["ids"][n]) for n in COMPLIANT}
    assert all(t["status"] == "aprovada" for t in body["approved"])

    skipped = {item["trip_id"]: item for item in body["skipped"]}
    by_name = {name: skipped[str(ctx["ids"][name])] for name in order if name not in COMPLIANT}
    assert [i["trip_id"] for i in body["skipped"]] == [
        str(ctx["ids"][n]) for n in order if n not in COMPLIANT
    ]  # mesma ordem do pedido
    assert by_name["alerta"] == {
        "trip_id": str(ctx["ids"]["alerta"]), "code": "nao_conforme",
        "reason": "Há despesa com alerta ou violação de política",
    }
    assert by_name["violacao"]["code"] == "nao_conforme"
    assert by_name["sem_politica"]["reason"] == "Há despesa sem avaliação de política"
    assert by_name["revisar"]["reason"] == "Há despesa em processamento ou revisão"
    assert by_name["ocr"]["reason"] == "Há despesa em processamento ou revisão"
    assert by_name["despesa_rejeitada"]["reason"] == "Há despesa rejeitada"
    assert by_name["propria"]["code"] == "propria_viagem"
    assert by_name["aberta"]["code"] == "fora_da_fila"
    assert by_name["outro_tenant"]["code"] == "nao_encontrada"

    for name in TRIPS:
        expected = "aprovada" if name in COMPLIANT else TRIPS[name][2]
        assert await _status(ctx, name) == expected
    await _close(ctx)


@pytest.mark.anyio
async def test_each_approval_is_audited_with_the_same_batch_id_and_notified():
    ctx = await _scenario()

    body = (await _batch(ctx, "ok_1", "ok_2", "alerta")).json()

    logs = ctx["audit"].logs
    assert len(logs) == 2
    assert {log["resource_id"] for log in logs} == {str(ctx["ids"]["ok_1"]), str(ctx["ids"]["ok_2"])}
    assert {log["batch_id"] for log in logs} == {body["batch_id"]}
    assert all(log["action"] == "aprovacao" and log["user_id"] == str(ADMIN) for log in logs)
    assert all(log["antes"]["status"] == "aguardando_aprovacao" for log in logs)
    assert all(log["depois"]["status"] == "aprovada" for log in logs)

    owners = sorted(n["user_id"] for n in ctx["store"].items)
    assert owners == sorted([str(COLLAB), str(COLLAB_2)])
    assert all(n["kind"] == "viagem_aprovada" for n in ctx["store"].items)
    assert len(ctx["email"].sent) == 2
    await _close(ctx)


@pytest.mark.anyio
async def test_repeated_ids_are_approved_once_and_second_batch_is_out_of_queue():
    ctx = await _scenario()

    first = (await _batch(ctx, "ok_1", "ok_1")).json()
    assert len(first["approved"]) == 1 and first["skipped"] == []

    second = (await _batch(ctx, "ok_1")).json()
    assert second["approved"] == []
    assert second["skipped"][0]["code"] == "fora_da_fila"
    assert len(ctx["audit"].logs) == 1
    await _close(ctx)


@pytest.mark.anyio
async def test_batch_with_nothing_approvable_changes_nothing():
    ctx = await _scenario()

    body = (await _batch(ctx, "alerta", "propria", "outro_tenant")).json()

    assert body["approved"] == [] and len(body["skipped"]) == 3
    assert ctx["audit"].logs == [] and ctx["store"].items == [] and ctx["email"].sent == []
    await _close(ctx)


@pytest.mark.anyio
async def test_audit_failure_approves_nothing():
    ctx = await _scenario()
    ctx["app"].dependency_overrides[get_approval_audit_collection_dep] = BrokenAudit

    response = await _batch(ctx, "ok_1", "ok_2")

    assert response.status_code == 503
    assert await _status(ctx, "ok_1") == "aguardando_aprovacao"
    assert await _status(ctx, "ok_2") == "aguardando_aprovacao"
    assert ctx["store"].items == []
    await _close(ctx)


@pytest.mark.anyio
@pytest.mark.parametrize("role", ["colaborador", "financeiro"])
async def test_batch_is_admin_only(role):
    ctx = await _scenario()
    ctx["user"] = AuthenticatedUser(id=COLLAB, tenant_id=TENANT_A, role=role)

    assert (await _batch(ctx, "ok_1")).status_code == 403
    assert await _status(ctx, "ok_1") == "aguardando_aprovacao"
    await _close(ctx)


@pytest.mark.anyio
async def test_batch_requires_tenant_and_token():
    ctx = await _scenario()
    ctx["user"] = AuthenticatedUser(id=uuid4(), tenant_id=None, role="super_admin")
    assert (await _batch(ctx, "ok_1")).status_code == 403

    ctx["app"].dependency_overrides.pop(get_current_user)
    assert (await _batch(ctx, "ok_1")).status_code == 401
    await _close(ctx)


@pytest.mark.anyio
async def test_admin_of_other_tenant_cannot_approve_tenant_a_trips():
    ctx = await _scenario()
    ctx["user"] = AuthenticatedUser(id=ADMIN_B, tenant_id=TENANT_B, role="admin")

    body = (await _batch(ctx, "ok_1", "ok_2")).json()

    assert body["approved"] == []
    assert {i["code"] for i in body["skipped"]} == {"nao_encontrada"}
    assert await _status(ctx, "ok_1") == "aguardando_aprovacao"
    await _close(ctx)


@pytest.mark.anyio
@pytest.mark.parametrize("payload", [
    {"trip_ids": []},
    {"trip_ids": [str(uuid4()) for _ in range(51)]},
    {"trip_ids": ["nao-e-uuid"]},
    {"trip_ids": [str(uuid4())], "status": "aprovada"},
    {},
])
async def test_batch_body_validation(payload):
    ctx = await _scenario()
    response = await ctx["client"].post("/approvals/trips/approve", json=payload)
    assert response.status_code == 422
    await _close(ctx)


# ------------------------------------------------------------------ fila


@pytest.mark.anyio
async def test_queue_flags_compliance_and_filters_compliant_only():
    ctx = await _scenario()

    full = (await ctx["client"].get("/approvals/trips")).json()
    pending_a = {
        n for n, t in TRIPS.items()
        if t[1] == TENANT_A and t[2] == "aguardando_aprovacao" and t[0] != ADMIN
    }
    assert full["total"] == len(pending_a)
    flags = {item["origin_city"]: item for item in full["items"]}
    assert set(flags) == pending_a
    for name, item in flags.items():
        assert item["compliant"] is (name in COMPLIANT), name
        assert (item["noncompliance_reason"] is None) is (name in COMPLIANT)
    assert flags["ok_1"]["expense_count"] == 2
    assert Decimal(flags["ok_1"]["total"]) == Decimal("100.00")

    # O filtro SQL concorda com a regra usada no lote.
    only = (await ctx["client"].get("/approvals/trips", params={"compliant_only": True})).json()
    assert {item["origin_city"] for item in only["items"]} == COMPLIANT
    assert only["total"] == len(COMPLIANT)
    await _close(ctx)
