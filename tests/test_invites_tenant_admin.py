"""GET /invites e POST /invites/{id}/resend para o admin do tenant."""
import asyncio
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.invitations import hash_invitation_token
from app.db.postgres.models import Base, Invitation, InvitationStatus, Tenant, UserRole
from app.domain.auth import AuthenticatedUser
from app.infrastructure.settings import Settings
from app.presentation.http import invites as invites_module
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.invites import get_invitation_session, router

TENANT_A = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
TENANT_B = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
NOW = datetime.now(timezone.utc)


class CapturingNotifier:
    def __init__(self):
        self.messages = []

    async def send_invitation(self, email, acceptance_url):
        self.messages.append((email, acceptance_url))


def make_invitation(tenant_id, email, status, *, role=UserRole.colaborador, created_ago=1,
                    expires_in=48, name=None):
    return Invitation(
        id=uuid4(), tenant_id=tenant_id, email=email, name=name, role=role,
        token_hash=hash_invitation_token(uuid4().hex * 2), status=status,
        created_at=NOW - timedelta(hours=created_ago),
        expires_at=NOW + timedelta(hours=expires_in),
    )


async def build(monkeypatch, user: AuthenticatedUser):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    invitations = {
        "pending": make_invitation(TENANT_A, "pendente@a.com", InvitationStatus.pending,
                                   created_ago=1, name="Pendente"),
        "financeiro": make_invitation(TENANT_A, "fin@a.com", InvitationStatus.pending,
                                      role=UserRole.financeiro, created_ago=2),
        "accepted": make_invitation(TENANT_A, "aceito@a.com", InvitationStatus.accepted,
                                    role=UserRole.admin, created_ago=30),
        "expired": make_invitation(TENANT_A, "vencido@a.com", InvitationStatus.expired,
                                   created_ago=100, expires_in=-20),
        "stale": make_invitation(TENANT_A, "tardio@a.com", InvitationStatus.pending,
                                 created_ago=80, expires_in=-1),
        "revoked": make_invitation(TENANT_A, "pendente@a.com", InvitationStatus.revoked,
                                   created_ago=50),
        "other": make_invitation(TENANT_B, "outro@b.com", InvitationStatus.pending),
    }
    async with sessions() as db:
        db.add_all([Tenant(id=TENANT_A, name="A", cnpj="11111111111111", status="ativo"),
                    Tenant(id=TENANT_B, name="B", cnpj="22222222222222", status="ativo")])
        await db.flush()
        db.add_all(invitations.values())
        await db.commit()

    notifier = CapturingNotifier()
    monkeypatch.setattr(invites_module, "invitation_notifier_for", lambda settings: notifier)
    app = FastAPI()
    app.state.settings = Settings(_env_file=None)
    app.include_router(router)
    current = {"user": user}

    async def session_override():
        async with sessions() as db:
            yield db

    async def user_override():
        return current["user"]

    app.dependency_overrides[get_invitation_session] = session_override
    app.dependency_overrides[get_current_user] = user_override
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    return engine, sessions, client, notifier, invitations, current


ADMIN_A = AuthenticatedUser(id=uuid4(), tenant_id=TENANT_A, role="admin")


def run(coro):
    return asyncio.run(coro)


def test_admin_lists_only_own_tenant_invites_with_computed_status(monkeypatch):
    async def scenario():
        engine, _, client, _, invitations, _ = await build(monkeypatch, ADMIN_A)
        response = await client.get("/invites")
        assert response.status_code == 200
        body = response.json()

        assert [item["email"] for item in body] == [
            "pendente@a.com", "fin@a.com", "aceito@a.com", "tardio@a.com", "vencido@a.com",
        ]  # mais recentes primeiro; revogado e outro tenant ficam de fora
        by_email = {item["email"]: item for item in body}
        assert set(body[0]) == {"id", "email", "role", "status", "created_at", "expires_at"}
        assert by_email["pendente@a.com"]["status"] == "pending"
        assert by_email["pendente@a.com"]["id"] == str(invitations["pending"].id)
        assert by_email["aceito@a.com"]["status"] == "accepted"
        assert by_email["vencido@a.com"]["status"] == "expired"
        assert by_email["tardio@a.com"]["status"] == "expired"  # pendente vencido
        assert by_email["pendente@a.com"]["role"] == "user"
        assert by_email["fin@a.com"]["role"] == "financeiro"
        assert by_email["aceito@a.com"]["role"] == "admin"
        await client.aclose()
        await engine.dispose()

    run(scenario())


@pytest.mark.parametrize("role,tenant", [
    ("colaborador", TENANT_A), ("financeiro", TENANT_A), ("super_admin", None),
])
def test_only_tenant_admin_can_list_and_resend(monkeypatch, role, tenant):
    async def scenario():
        user = AuthenticatedUser(id=uuid4(), tenant_id=tenant, role=role)
        engine, _, client, notifier, invitations, _ = await build(monkeypatch, user)
        assert (await client.get("/invites")).status_code == 403
        denied = await client.post(f"/invites/{invitations['pending'].id}/resend")
        assert denied.status_code == 403
        assert notifier.messages == []
        await client.aclose()
        await engine.dispose()

    run(scenario())


def test_resend_replaces_pending_invite_and_emails_a_new_link(monkeypatch):
    async def scenario():
        engine, sessions, client, notifier, invitations, _ = await build(monkeypatch, ADMIN_A)
        old = invitations["pending"]
        response = await client.post(f"/invites/{old.id}/resend")
        assert response.status_code == 202
        item = response.json()
        assert item["id"] != str(old.id)
        assert item["email"] == "pendente@a.com"
        assert item["role"] == "user"
        assert item["status"] == "pending"

        email, url = notifier.messages[0]
        assert email == "pendente@a.com"
        assert url.startswith("http://localhost:5173/accept-invite?token=")
        token = url.split("?token=")[1]
        async with sessions() as db:
            replaced = await db.get(Invitation, old.id)
            created = await db.get(Invitation, UUID(item["id"]))
            assert replaced.status == InvitationStatus.revoked
            assert created.status == InvitationStatus.pending
            assert created.token_hash == hash_invitation_token(token)
            assert created.name == "Pendente"  # nome do convite original é mantido
            assert created.tenant_id == TENANT_A
        # o link antigo deixou de valer; o convite novo aparece na listagem
        listed = {i["id"]: i["status"] for i in (await client.get("/invites")).json()}
        assert listed[item["id"]] == "pending" and str(old.id) not in listed
        await client.aclose()
        await engine.dispose()

    run(scenario())


def test_resend_keeps_the_role_and_works_for_expired_invites(monkeypatch):
    async def scenario():
        engine, sessions, client, notifier, invitations, _ = await build(monkeypatch, ADMIN_A)
        fin = await client.post(f"/invites/{invitations['financeiro'].id}/resend")
        assert fin.status_code == 202 and fin.json()["role"] == "financeiro"
        for key in ("expired", "stale"):
            response = await client.post(f"/invites/{invitations[key].id}/resend")
            assert response.status_code == 202
            assert response.json()["status"] == "pending"
        assert len(notifier.messages) == 3
        async with sessions() as db:
            pending = (await db.scalars(
                select(Invitation).where(Invitation.tenant_id == TENANT_A,
                                         Invitation.status == InvitationStatus.pending)
            )).all()
        assert all(i.expires_at.replace(tzinfo=timezone.utc) > datetime.now(timezone.utc)
                   for i in pending if i.email in {"fin@a.com", "vencido@a.com", "tardio@a.com"})
        await client.aclose()
        await engine.dispose()

    run(scenario())


def test_resend_refuses_accepted_revoked_unknown_and_other_tenant_invites(monkeypatch):
    async def scenario():
        engine, _, client, notifier, invitations, _ = await build(monkeypatch, ADMIN_A)
        accepted = await client.post(f"/invites/{invitations['accepted'].id}/resend")
        assert accepted.status_code == 409
        revoked = await client.post(f"/invites/{invitations['revoked'].id}/resend")
        assert revoked.status_code == 409
        other = await client.post(f"/invites/{invitations['other'].id}/resend")
        assert other.status_code == 404
        unknown = await client.post(f"/invites/{uuid4()}/resend")
        assert unknown.status_code == 404
        malformed = await client.post("/invites/nao-e-uuid/resend")
        assert malformed.status_code == 422
        assert notifier.messages == []
        await client.aclose()
        await engine.dispose()

    run(scenario())
