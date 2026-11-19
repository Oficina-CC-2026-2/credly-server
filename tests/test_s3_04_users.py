import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.users import InvalidManagedRole, UserAlreadyExists, UserManagementService
from app.db.postgres.models import Base, Tenant, User, UserRole
from app.domain.auth import AuthenticatedUser
from app.infrastructure.security import hash_password
from app.infrastructure.users import SqlAlchemyUserManagementRepository
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.users import get_user_management_service, router

TENANT_A = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
TENANT_B = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")


class FakeUsers:
    def __init__(self):
        self.existing = None
        self.last_tenant = None
        self.last_changes = None

    async def find_by_email(self, tenant_id, email):
        self.last_tenant = tenant_id
        return self.existing

    async def list_by_tenant(self, tenant_id):
        self.last_tenant = tenant_id
        return []

    async def update(self, tenant_id, user_id, changes):
        self.last_tenant = tenant_id
        self.last_changes = changes
        return SimpleNamespace(id=user_id, tenant_id=tenant_id, **changes)


class FakeInvitations:
    def __init__(self):
        self.calls = []

    async def issue(self, tenant_id, email, role, name=None):
        self.calls.append((tenant_id, email, role))
        return SimpleNamespace(id=uuid4(), email=email, role=role,
                               expires_at=datetime.now(timezone.utc))


def test_service_reuses_invitation_with_tenant_and_role():
    async def scenario():
        users = FakeUsers()
        invitations = FakeInvitations()
        service = UserManagementService(users, invitations)
        result = await service.invite(TENANT_A, "  PESSOA@EMPRESA.COM ", "user")
        assert result.email == "pessoa@empresa.com"
        assert invitations.calls == [(TENANT_A, "pessoa@empresa.com", "colaborador")]
        await service.update(TENANT_A, uuid4(), {"role": "user"})
        assert users.last_changes == {"role": "colaborador"}
        try:
            await service.invite(TENANT_A, "x@empresa.com", "super_admin")
        except InvalidManagedRole:
            pass
        else:
            raise AssertionError("admin atribuiu super_admin")
        await service.invite(TENANT_A, "financeiro@empresa.com", "financeiro")
        assert invitations.calls[-1] == (TENANT_A, "financeiro@empresa.com", "financeiro")
        for outside_contract in ("gestor", "colaborador", "super_admin"):
            try:
                await service.invite(TENANT_A, "x@empresa.com", outside_contract)
            except InvalidManagedRole:
                pass
            else:
                raise AssertionError(f"admin atribuiu role fora do contrato: {outside_contract}")
        users.existing = object()
        try:
            await service.invite(TENANT_A, "pessoa@empresa.com", "user")
        except UserAlreadyExists:
            pass
        else:
            raise AssertionError("usuário duplicado aceito")
    asyncio.run(scenario())


def test_repository_filters_updates_and_deactivates_by_tenant():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as session:
            session.add_all([
                Tenant(id=TENANT_A, name="A", cnpj="11111111111111"),
                Tenant(id=TENANT_B, name="B", cnpj="22222222222222"),
            ])
            await session.flush()
            a = User(tenant_id=TENANT_A, name="A", email="a@a.com",
                     hashed_password=hash_password("senha"), role=UserRole.colaborador)
            b = User(tenant_id=TENANT_B, name="B", email="b@b.com",
                     hashed_password=hash_password("senha"), role=UserRole.colaborador)
            session.add_all([a, b])
            await session.commit()
            repository = SqlAlchemyUserManagementRepository(session)
            assert [u.id for u in await repository.list_by_tenant(TENANT_A)] == [a.id]
            updated = await repository.update(TENANT_A, a.id, {"name": "Novo", "role": "financeiro"})
            assert updated.name == "Novo" and updated.role == UserRole.financeiro
            await repository.deactivate(TENANT_A, a.id)
            assert a.is_active is False
            from app.application.users import ManagedUserNotFound
            try:
                await repository.update(TENANT_A, b.id, {"name": "Invadido"})
            except ManagedUserNotFound:
                pass
            else:
                raise AssertionError("edição cross-tenant aceita")
            assert b.name == "B"
        await engine.dispose()
    asyncio.run(scenario())


def test_http_uses_authenticated_tenant_and_admin_rbac():
    async def scenario():
        users = FakeUsers()
        invitations = FakeInvitations()
        service = UserManagementService(users, invitations)
        app = FastAPI()
        app.include_router(router)

        async def service_override():
            return service

        async def collaborator():
            return AuthenticatedUser(id=uuid4(), tenant_id=TENANT_A, role="colaborador")

        app.dependency_overrides[get_user_management_service] = service_override
        app.dependency_overrides[get_current_user] = collaborator
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            denied = await client.get("/users")
        assert denied.status_code == 403

        async def admin():
            return AuthenticatedUser(id=uuid4(), tenant_id=TENANT_A, role="admin")

        app.dependency_overrides[get_current_user] = admin
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post("/users", json={
                "email": "new@empresa.com", "role": "user"
            })
            malicious = await client.post("/users", json={
                "email": "other@empresa.com", "role": "user",
                "tenant_id": str(TENANT_B),
            })
            invalid_role = await client.post("/users", json={
                "email": "root@empresa.com", "role": "super_admin"
            })
        assert created.status_code == 201
        assert invitations.calls[0][0] == TENANT_A
        assert invitations.calls[0][2] == "colaborador"
        assert malicious.status_code == 422
        assert invalid_role.status_code == 422
    asyncio.run(scenario())
