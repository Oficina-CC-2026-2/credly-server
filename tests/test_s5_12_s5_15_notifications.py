"""S5-12 (notificações in-app) e S5-15 (e-mail) plugadas nos eventos da S5-07/S5-08."""
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.notifications import (
    CategoryLine,
    Recipient,
    TripSnapshot,
    category_summary_text,
    format_brl,
)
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
from app.infrastructure.notifications import (
    ConsoleEmailSender,
    InMemoryNotificationStore,
    SmtpEmailSender,
    email_sender_for,
)
from app.infrastructure.settings import Settings
from app.main import create_app
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.notifications import get_email_sender, get_notification_store
from app.presentation.http.trips import get_approval_audit_collection_dep
from app.presentation.http.trips import session as trips_session

TENANT_A = UUID("a1111111-1111-1111-1111-111111111111")
TENANT_B = UUID("b2222222-2222-2222-2222-222222222222")
COLLAB = UUID("c3333333-3333-3333-3333-333333333333")
ADMIN = UUID("d4444444-4444-4444-4444-444444444444")
ADMIN_2 = UUID("d5555555-5555-5555-5555-555555555555")
ADMIN_INACTIVE = UUID("d6666666-6666-6666-6666-666666666666")
FINANCE = UUID("e7777777-7777-7777-7777-777777777777")
ADMIN_B = UUID("f8888888-8888-8888-8888-888888888888")
FOOD = UUID("aaaaaaaa-0000-0000-0000-000000000001")
HOTEL = UUID("aaaaaaaa-0000-0000-0000-000000000002")


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeEmailSender:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[dict] = []
        self.fail = fail

    async def send(self, *, to: str, subject: str, body: str) -> None:
        if self.fail:
            raise ConnectionError("smtp fora do ar")
        self.sent.append({"to": to, "subject": subject, "body": body})


class BrokenStore(InMemoryNotificationStore):
    async def add_many(self, notifications):
        raise RuntimeError("mongo fora do ar")


def _user(uid, tenant, name, email, role, active=True):
    return User(
        id=uid, tenant_id=tenant, name=name, email=email, hashed_password="hash",
        role=role, is_active=active,
    )


async def _scenario(*, email_sender=None, store=None):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    open_trip, pending_trip = uuid4(), uuid4()
    expense_ids = [uuid4(), uuid4(), uuid4()]
    async with sessions() as db:
        db.add(Tenant(id=TENANT_A, name="Tenant A", cnpj="11222333000181"))
        db.add(Tenant(id=TENANT_B, name="Tenant B", cnpj="11444777000161"))
        db.add_all([
            _user(COLLAB, TENANT_A, "Ana Colaboradora", "ana@a.com", UserRole.colaborador),
            _user(ADMIN, TENANT_A, "Gestor Um", "gestor1@a.com", UserRole.admin),
            _user(ADMIN_2, TENANT_A, "Gestor Dois", "gestor2@a.com", UserRole.admin),
            _user(ADMIN_INACTIVE, TENANT_A, "Gestor Inativo", "inativo@a.com", UserRole.admin, False),
            _user(FINANCE, TENANT_A, "Financeiro", "fin@a.com", UserRole.financeiro),
            _user(ADMIN_B, TENANT_B, "Gestor B", "gestor@b.com", UserRole.admin),
        ])
        db.add_all([
            ExpenseCategory(id=FOOD, tenant_id=TENANT_A, name="Alimentação", active=True),
            ExpenseCategory(id=HOTEL, tenant_id=TENANT_A, name="Hospedagem", active=True),
        ])
        db.add(Trip(
            id=open_trip, tenant_id=TENANT_A, user_id=COLLAB, origin_city="Brasília",
            start_date=date(2026, 11, 1),
        ))
        db.add(Trip(
            id=pending_trip, tenant_id=TENANT_A, user_id=COLLAB, origin_city="Goiânia",
            start_date=date(2026, 11, 1), end_date=date(2026, 11, 3),
            status=TripStatus.aguardando_aprovacao,
        ))
        for trip_id in (open_trip, pending_trip):
            db.add_all([
                Expense(
                    id=uuid4() if trip_id == open_trip else expense_ids[0],
                    tenant_id=TENANT_A, trip_id=trip_id, category_id=FOOD,
                    amount=Decimal("45.50"), expense_date=date(2026, 11, 2), status="registrada",
                ),
                Expense(
                    id=uuid4() if trip_id == open_trip else expense_ids[1],
                    tenant_id=TENANT_A, trip_id=trip_id, category_id=FOOD,
                    amount=Decimal("74.50"), expense_date=date(2026, 11, 2), status="registrada",
                ),
                Expense(
                    id=uuid4() if trip_id == open_trip else expense_ids[2],
                    tenant_id=TENANT_A, trip_id=trip_id, category_id=HOTEL,
                    amount=Decimal("1200.00"), expense_date=date(2026, 11, 2), status="registrada",
                ),
            ])
        await db.commit()

    store = store if store is not None else InMemoryNotificationStore()
    email = email_sender if email_sender is not None else FakeEmailSender()
    current = {"user": AuthenticatedUser(id=COLLAB, tenant_id=TENANT_A, role="colaborador")}
    app = create_app()

    async def user_override():
        return current["user"]

    async def session_override():
        async with sessions() as database:
            yield database

    app.dependency_overrides[get_current_user] = user_override
    app.dependency_overrides[trips_session] = session_override
    app.dependency_overrides[get_approval_audit_collection_dep] = InMemoryApprovalAuditCollection
    app.dependency_overrides[get_notification_store] = lambda: store
    app.dependency_overrides[get_email_sender] = lambda: email
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    return {
        "engine": engine, "client": client, "current": current, "store": store,
        "email": email, "open_trip": open_trip, "pending_trip": pending_trip,
        "expenses": expense_ids, "app": app,
    }


def _as(ctx, uid, tenant, role):
    ctx["current"]["user"] = AuthenticatedUser(id=uid, tenant_id=tenant, role=role)


async def _close(ctx):
    await ctx["client"].aclose()
    await ctx["engine"].dispose()


def _for(store, uid):
    return [n for n in store.items if n["user_id"] == str(uid)]


# ------------------------------------------------------------ S5-07 → admins


@pytest.mark.anyio
async def test_submission_notifies_active_tenant_admins_in_app_and_by_email():
    ctx = await _scenario()

    response = await ctx["client"].patch(
        f"/trips/{ctx['open_trip']}/close", json={"end_date": "2026-11-03"}
    )
    assert response.status_code == 200

    notified = {n["user_id"] for n in ctx["store"].items}
    assert notified == {str(ADMIN), str(ADMIN_2)}  # sem inativo, financeiro, outro tenant
    note = _for(ctx["store"], ADMIN)[0]
    assert note["kind"] == "viagem_enviada"
    assert note["tenant_id"] == str(TENANT_A)
    assert "Ana Colaboradora" in note["body"]
    assert "- Alimentação: R$ 120,00 (2 despesas)" in note["body"]
    assert "- Hospedagem: R$ 1.200,00 (1 despesa)" in note["body"]
    assert "Total: R$ 1.320,00" in note["body"]
    assert note["data"]["totals_by_category"][0] == {
        "category_name": "Alimentação", "total": "120.00", "expense_count": 2,
    }

    assert sorted(m["to"] for m in ctx["email"].sent) == ["gestor1@a.com", "gestor2@a.com"]
    assert "Viagem aguardando aprovação" in ctx["email"].sent[0]["subject"]
    assert "R$ 1.200,00" in ctx["email"].sent[0]["body"]
    await _close(ctx)


@pytest.mark.anyio
async def test_blocked_submission_does_not_notify():
    ctx = await _scenario()
    async with async_sessionmaker(ctx["engine"])() as db:
        db.add(Expense(
            tenant_id=TENANT_A, trip_id=ctx["open_trip"], category_id=FOOD,
            amount=Decimal("10.00"), expense_date=date(2026, 11, 2), status="revisar",
        ))
        await db.commit()

    response = await ctx["client"].patch(
        f"/trips/{ctx['open_trip']}/close", json={"end_date": "2026-11-03"}
    )
    assert response.status_code == 409
    assert ctx["store"].items == []
    assert ctx["email"].sent == []
    await _close(ctx)


# ---------------------------------------------------------- S5-08 → colaborador


@pytest.mark.anyio
async def test_trip_rejection_notifies_owner_with_reason_and_summary():
    ctx = await _scenario()
    _as(ctx, ADMIN, TENANT_A, "admin")

    response = await ctx["client"].post(
        f"/trips/{ctx['pending_trip']}/reject", json={"reason": "Hotel acima do teto"}
    )
    assert response.status_code == 200

    [note] = ctx["store"].items
    assert note["user_id"] == str(COLLAB)
    assert note["kind"] == "viagem_rejeitada"
    assert "foi rejeitada por Gestor Um" in note["body"]
    assert "Motivo: Hotel acima do teto" in note["body"]
    assert "- Hospedagem: R$ 1.200,00 (1 despesa)" in note["body"]
    assert note["data"]["reason"] == "Hotel acima do teto"

    [mail] = ctx["email"].sent
    assert mail["to"] == "ana@a.com"
    assert mail["subject"] == "[Credly] Viagem rejeitada: Goiânia"
    assert "Motivo: Hotel acima do teto" in mail["body"]
    await _close(ctx)


@pytest.mark.anyio
async def test_trip_approval_notifies_owner():
    ctx = await _scenario()
    _as(ctx, ADMIN_2, TENANT_A, "admin")

    response = await ctx["client"].post(f"/trips/{ctx['pending_trip']}/approve")
    assert response.status_code == 200

    [note] = ctx["store"].items
    assert note["kind"] == "viagem_aprovada"
    assert "foi aprovada por Gestor Dois" in note["body"]
    assert "Motivo" not in note["body"]
    assert [m["to"] for m in ctx["email"].sent] == ["ana@a.com"]
    await _close(ctx)


@pytest.mark.anyio
async def test_expense_decisions_are_in_app_only():
    ctx = await _scenario()
    _as(ctx, ADMIN, TENANT_A, "admin")
    first, second = ctx["expenses"][0], ctx["expenses"][2]

    assert (await ctx["client"].post(f"/expenses/{first}/approve")).status_code == 200
    rejected = await ctx["client"].post(
        f"/expenses/{second}/reject", json={"reason": "Sem nota fiscal"}
    )
    assert rejected.status_code == 200

    kinds = [n["kind"] for n in _for(ctx["store"], COLLAB)]
    assert kinds == ["despesa_aprovada", "despesa_rejeitada"]
    rejected_note = _for(ctx["store"], COLLAB)[1]
    assert "R$ 1.200,00 em Hospedagem (02/11/2026)" in rejected_note["body"]
    assert "Motivo: Sem nota fiscal" in rejected_note["body"]
    assert rejected_note["data"]["expense_id"] == str(second)
    assert ctx["email"].sent == []
    await _close(ctx)


@pytest.mark.anyio
async def test_denied_decisions_do_not_notify():
    ctx = await _scenario()
    _as(ctx, uuid4(), TENANT_A, "financeiro")
    assert (await ctx["client"].post(f"/trips/{ctx['pending_trip']}/approve")).status_code == 403
    _as(ctx, ADMIN_B, TENANT_B, "admin")
    assert (await ctx["client"].post(f"/trips/{ctx['pending_trip']}/approve")).status_code == 404
    assert ctx["store"].items == []
    assert ctx["email"].sent == []
    await _close(ctx)


# --------------------------------------------------------- resiliência


@pytest.mark.anyio
async def test_email_failure_does_not_undo_decision_nor_in_app(caplog):
    ctx = await _scenario(email_sender=FakeEmailSender(fail=True))
    _as(ctx, ADMIN, TENANT_A, "admin")

    response = await ctx["client"].post(f"/trips/{ctx['pending_trip']}/approve")
    assert response.status_code == 200
    assert response.json()["status"] == "aprovada"
    assert [n["kind"] for n in ctx["store"].items] == ["viagem_aprovada"]
    assert "Falha ao enviar e-mail" in caplog.text
    assert "ana@a.com" not in caplog.text  # S6-03: sem e-mail no log
    await _close(ctx)


@pytest.mark.anyio
async def test_store_failure_does_not_block_submission_nor_email():
    ctx = await _scenario(store=BrokenStore())

    response = await ctx["client"].patch(
        f"/trips/{ctx['open_trip']}/close", json={"end_date": "2026-11-03"}
    )
    assert response.status_code == 200
    assert len(ctx["email"].sent) == 2
    await _close(ctx)


# --------------------------------------------------------- API /notifications


@pytest.mark.anyio
async def test_user_lists_only_own_notifications_with_unread_count():
    ctx = await _scenario()
    await ctx["client"].patch(f"/trips/{ctx['open_trip']}/close", json={"end_date": "2026-11-03"})
    _as(ctx, ADMIN, TENANT_A, "admin")
    await ctx["client"].post(f"/trips/{ctx['pending_trip']}/reject", json={"reason": "x"})

    _as(ctx, COLLAB, TENANT_A, "colaborador")
    mine = (await ctx["client"].get("/notifications")).json()
    assert [n["kind"] for n in mine["items"]] == ["viagem_rejeitada"]
    assert mine["unread_count"] == 1 and mine["total"] == 1
    assert mine["items"][0]["read"] is False

    _as(ctx, ADMIN, TENANT_A, "admin")
    admin = (await ctx["client"].get("/notifications")).json()
    assert [n["kind"] for n in admin["items"]] == ["viagem_enviada"]

    # Mesmo id de usuário com outro tenant no token não enxerga nada.
    _as(ctx, ADMIN, TENANT_B, "admin")
    assert (await ctx["client"].get("/notifications")).json()["items"] == []
    await _close(ctx)


@pytest.mark.anyio
async def test_mark_read_is_scoped_to_owner():
    ctx = await _scenario()
    await ctx["client"].patch(f"/trips/{ctx['open_trip']}/close", json={"end_date": "2026-11-03"})
    note_id = _for(ctx["store"], ADMIN)[0]["id"]

    _as(ctx, ADMIN_2, TENANT_A, "admin")
    assert (await ctx["client"].post(f"/notifications/{note_id}/read")).status_code == 404
    _as(ctx, ADMIN, TENANT_B, "admin")
    assert (await ctx["client"].post(f"/notifications/{note_id}/read")).status_code == 404

    _as(ctx, ADMIN, TENANT_A, "admin")
    assert (await ctx["client"].post(f"/notifications/{note_id}/read")).status_code == 204
    after = (await ctx["client"].get("/notifications")).json()
    assert after["unread_count"] == 0 and after["items"][0]["read"] is True
    unread = (await ctx["client"].get("/notifications", params={"unread_only": True})).json()
    assert unread["items"] == [] and unread["total"] == 0

    # A notificação do outro admin continua não lida.
    _as(ctx, ADMIN_2, TENANT_A, "admin")
    assert (await ctx["client"].get("/notifications")).json()["unread_count"] == 1
    await _close(ctx)


@pytest.mark.anyio
async def test_read_all_and_pagination():
    ctx = await _scenario()
    _as(ctx, ADMIN, TENANT_A, "admin")
    for expense_id in ctx["expenses"]:
        await ctx["client"].post(f"/expenses/{expense_id}/approve")

    _as(ctx, COLLAB, TENANT_A, "colaborador")
    page = (await ctx["client"].get("/notifications", params={"page_size": 2})).json()
    assert len(page["items"]) == 2 and page["total"] == 3 and page["unread_count"] == 3

    done = await ctx["client"].post("/notifications/read-all")
    assert done.json() == {"updated": 3}
    assert (await ctx["client"].post("/notifications/read-all")).json() == {"updated": 0}
    await _close(ctx)


@pytest.mark.anyio
async def test_notifications_require_token_and_tenant():
    ctx = await _scenario()
    _as(ctx, uuid4(), None, "super_admin")
    assert (await ctx["client"].get("/notifications")).status_code == 403

    ctx["app"].dependency_overrides.pop(get_current_user)
    assert (await ctx["client"].get("/notifications")).status_code == 401
    assert (await ctx["client"].post("/notifications/read-all")).status_code == 401
    await _close(ctx)


# --------------------------------------------------------- unidades


def test_format_brl_and_category_summary():
    assert format_brl(Decimal("1234.5")) == "R$ 1.234,50"
    assert format_brl(0) == "R$ 0,00"
    assert format_brl(Decimal("1000000")) == "R$ 1.000.000,00"
    owner = Recipient(id=uuid4(), name="Ana", email="ana@a.com")
    empty = TripSnapshot(
        id=uuid4(), tenant_id=uuid4(), owner=owner, origin_city="X",
        start_date=date(2026, 1, 1), end_date=None, total=Decimal("0"),
    )
    assert category_summary_text(empty) == "- Nenhuma despesa registrada"
    full = TripSnapshot(
        id=uuid4(), tenant_id=uuid4(), owner=owner, origin_city="X",
        start_date=date(2026, 1, 1), end_date=None, total=Decimal("30"),
        categories=[CategoryLine("Táxi", Decimal("30"), 1)],
    )
    assert category_summary_text(full) == "- Táxi: R$ 30,00 (1 despesa)\nTotal: R$ 30,00"


def test_email_sender_selection_and_smtp_message(monkeypatch):
    assert isinstance(email_sender_for(Settings(environment="test")), ConsoleEmailSender)
    assert isinstance(email_sender_for(Settings(environment="test", smtp_host="")), ConsoleEmailSender)

    settings = Settings(
        environment="test", smtp_host="smtp.example.com", smtp_port=2525,
        smtp_username="credly", smtp_password="segredo", smtp_from="Credly <no@credly.com>",
    )
    sender = email_sender_for(settings)
    assert isinstance(sender, SmtpEmailSender)

    calls = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            calls["server"] = (host, port, timeout)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def starttls(self, *, context=None):
            calls["tls"] = True
            calls["tls_context"] = context

        def login(self, user, password):
            calls["login"] = (user, password)

        def send_message(self, message):
            calls["message"] = message

    monkeypatch.setattr("app.infrastructure.notifications.smtplib.SMTP", FakeSMTP)
    # M7: o STARTTLS recebe o contexto de `ssl.create_default_context()` (valida cadeia e nome do
    # servidor); sem contexto o smtplib usaria o stdlib sem checagem. Um sentinela evita depender
    # da configuração do OpenSSL do host para criar o contexto real.
    verifying_context = object()
    monkeypatch.setattr(
        "app.infrastructure.notifications.ssl.create_default_context",
        lambda *args, **kwargs: verifying_context,
    )
    import asyncio

    asyncio.run(sender.send(to="ana@a.com", subject="Assunto", body="Corpo"))
    assert calls["server"] == ("smtp.example.com", 2525, 10)
    assert calls["tls"] is True
    assert calls["tls_context"] is verifying_context
    assert calls["login"] == ("credly", "segredo")
    assert calls["message"]["To"] == "ana@a.com"
    assert calls["message"]["From"] == "Credly <no@credly.com>"
    assert calls["message"].get_content().strip() == "Corpo"
