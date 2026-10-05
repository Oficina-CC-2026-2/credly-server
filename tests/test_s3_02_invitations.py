import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.invitations import (
    InvitationAlreadyUsed, InvitationExpired, InvitationService,
    hash_invitation_token,
)
from app.db.postgres.models import Base, Invitation, InvitationStatus, Tenant, User, UserRole
from app.domain.auth import AuthenticatedUser
from app.infrastructure.invitations import SqlAlchemyInvitationRepository
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.invites import get_invitation_service, router


class CapturingNotifier:
    def __init__(self):
        self.messages = []

    async def send_invitation(self, email, acceptance_url):
        self.messages.append((email, acceptance_url))


class FakeRepository:
    def __init__(self):
        self.issued = []

    async def issue(self, tenant_id, email, role, token_hash, expires_at, name=None):
        item = SimpleNamespace(id=uuid4(), tenant_id=tenant_id, email=email,
                               role=SimpleNamespace(value=role),
                               token_hash=token_hash, expires_at=expires_at)
        self.issued.append(item)
        return item


def test_issue_uses_72_hours_hashes_token_and_normalizes_email():
    async def scenario():
        repository = FakeRepository()
        notifier = CapturingNotifier()
        service = InvitationService(repository, notifier, "http://web/accept")
        before = datetime.now(timezone.utc)
        created = await service.issue(uuid4(), "  RESPONSAVEL@Empresa.COM ")
        assert created.email == "responsavel@empresa.com"
        assert timedelta(hours=71, minutes=59) < created.expires_at - before < timedelta(hours=72, seconds=1)
        assert repository.issued[0].token_hash == hash_invitation_token(created.raw_token)
        assert created.raw_token not in repository.issued[0].token_hash
        assert created.raw_token in notifier.messages[0][1]
    asyncio.run(scenario())


def test_accept_creates_admin_activates_tenant_and_is_single_use():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        tenant_id = uuid4()
        raw_token = "a" * 43
        async with sessions() as session:
            session.add(Tenant(id=tenant_id, name="Empresa", cnpj="12345678901234"))
            session.add(Invitation(
                tenant_id=tenant_id, email="admin@empresa.com",
                token_hash=hash_invitation_token(raw_token),
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                status=InvitationStatus.pending,
            ))
            await session.commit()
            repository = SqlAlchemyInvitationRepository(session)
            user = await repository.accept(hash_invitation_token(raw_token), "Admin", "senha-segura")
            assert user.role == UserRole.admin
            assert user.tenant_id == tenant_id
            assert user.hashed_password != "senha-segura"
            assert (await session.get(Tenant, tenant_id)).status == "ativo"
            invite = await session.scalar(select(Invitation))
            assert invite.status == InvitationStatus.accepted
            try:
                await repository.accept(hash_invitation_token(raw_token), "Admin", "senha-segura")
            except InvitationAlreadyUsed:
                pass
            else:
                raise AssertionError("convite reutilizado")
        await engine.dispose()
    asyncio.run(scenario())


def test_expired_invitation_has_clear_error_and_persisted_status():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        raw_token = "b" * 43
        async with sessions() as session:
            tenant = Tenant(name="Empresa", cnpj="22345678901234")
            session.add(tenant)
            await session.flush()
            session.add(Invitation(
                tenant_id=tenant.id, email="admin@empresa.com",
                token_hash=hash_invitation_token(raw_token),
                expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
                status=InvitationStatus.pending,
            ))
            await session.commit()
            try:
                await SqlAlchemyInvitationRepository(session).accept(
                    hash_invitation_token(raw_token), "Admin", "senha-segura"
                )
            except InvitationExpired as exc:
                assert "reenvio" in str(exc)
            else:
                raise AssertionError("convite expirado aceito")
            invite = await session.scalar(select(Invitation))
            assert invite.status == InvitationStatus.expired
        await engine.dispose()
    asyncio.run(scenario())


def test_routes_require_super_admin_and_accept_is_public():
    async def scenario():
        tenant_id = uuid4()
        repository = FakeRepository()
        notifier = CapturingNotifier()
        service = InvitationService(repository, notifier, "http://web/accept")
        app = FastAPI()
        app.include_router(router)

        async def service_override():
            return service

        async def admin_override():
            return AuthenticatedUser(id=uuid4(), tenant_id=tenant_id, role="admin")

        app.dependency_overrides[get_invitation_service] = service_override
        app.dependency_overrides[get_current_user] = admin_override
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            denied = await client.post("/invites", json={
                "tenant_id": str(tenant_id), "email": "admin@empresa.com"
            })
        assert denied.status_code == 403

        async def super_override():
            return AuthenticatedUser(id=uuid4(), tenant_id=None, role="super_admin")

        app.dependency_overrides[get_current_user] = super_override
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post("/invites", json={
                "tenant_id": str(tenant_id), "email": "admin@empresa.com"
            })
            resent = await client.post("/invites/resend", json={
                "tenant_id": str(tenant_id), "email": "admin@empresa.com"
            })
        assert created.status_code == 201
        assert resent.status_code == 200
        assert len(repository.issued) == 2
    asyncio.run(scenario())
