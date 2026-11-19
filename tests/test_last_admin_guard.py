"""O tenant nunca fica sem admin ativo: desativar, rebaixar ou anonimizar o último admin dá 409."""
import asyncio
from uuid import UUID, uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.users import UserManagementService
from app.db.mongo.privacy_audit import InMemoryPrivacyAuditCollection
from app.db.postgres.models import Base, Tenant, User, UserRole
from app.domain.auth import AuthenticatedUser
from app.infrastructure.security import hash_password
from app.infrastructure.users import SqlAlchemyUserManagementRepository
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.users import get_user_management_service, router

TENANT_A = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
TENANT_B = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
DETAIL = "O tenant precisa de ao menos um admin ativo; promova outro usuário a admin antes"


async def _database(*, second_admin: str | None = None):
    """Tenant A: ``admin1`` e um colaborador (mais ``admin2``, ativo ou não); tenant B: um admin."""
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    ids = {key: uuid4() for key in ("admin1", "admin2", "colab", "admin_b")}
    password = hash_password("senha-de-teste")

    def user(key, tenant, role, **extra):
        return User(id=ids[key], tenant_id=tenant, name=key, email=f"{key}@empresa.com",
                    hashed_password=password, role=role, **extra)

    async with sessions() as db:
        db.add_all([Tenant(id=TENANT_A, name="A", cnpj="11222333000181"),
                    Tenant(id=TENANT_B, name="B", cnpj="11444777000161")])
        await db.flush()
        db.add_all([
            user("admin1", TENANT_A, UserRole.admin),
            user("colab", TENANT_A, UserRole.colaborador),
            user("admin_b", TENANT_B, UserRole.admin),
        ])
        if second_admin == "active":
            db.add(user("admin2", TENANT_A, UserRole.admin))
        elif second_admin == "inactive":
            db.add(user("admin2", TENANT_A, UserRole.admin, is_active=False))
        await db.commit()
    return engine, sessions, ids


def _client(sessions, actor: UUID, tenant: UUID = TENANT_A) -> AsyncClient:
    app = FastAPI()
    app.include_router(router)

    async def current_user():
        return AuthenticatedUser(id=actor, tenant_id=tenant, role="admin")

    async def service():
        async with sessions() as db:
            yield UserManagementService(
                SqlAlchemyUserManagementRepository(db), invitations=None,
                privacy_audit=InMemoryPrivacyAuditCollection(),
            )

    app.dependency_overrides[get_current_user] = current_user
    app.dependency_overrides[get_user_management_service] = service
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _state(sessions, user_id) -> tuple[bool, str]:
    async with sessions() as db:
        user = await db.get(User, user_id)
        return user.is_active, user.role.value


def run(coro):
    return asyncio.run(coro)


def test_sole_admin_cannot_deactivate_themselves():
    async def scenario():
        engine, sessions, ids = await _database()
        async with _client(sessions, ids["admin1"]) as client:
            response = await client.delete(f"/users/{ids['admin1']}/deactivate")
        assert (response.status_code, response.json()["detail"]) == (409, DETAIL)
        assert await _state(sessions, ids["admin1"]) == (True, "admin")
        await engine.dispose()

    run(scenario())


def test_sole_admin_cannot_demote_themselves():
    async def scenario():
        engine, sessions, ids = await _database()
        async with _client(sessions, ids["admin1"]) as client:
            for role in ("user", "financeiro"):
                response = await client.patch(f"/users/{ids['admin1']}", json={"role": role})
                assert (response.status_code, response.json()["detail"]) == (409, DETAIL)
        assert await _state(sessions, ids["admin1"]) == (True, "admin")
        await engine.dispose()

    run(scenario())


def test_sole_admin_can_still_be_renamed_and_keep_the_admin_role():
    async def scenario():
        engine, sessions, ids = await _database()
        async with _client(sessions, ids["admin1"]) as client:
            renamed = await client.patch(f"/users/{ids['admin1']}", json={"name": "Novo Nome"})
            same_role = await client.patch(f"/users/{ids['admin1']}", json={"role": "admin"})
        assert renamed.status_code == 200 and renamed.json()["name"] == "Novo Nome"
        assert same_role.status_code == 200 and same_role.json()["role"] == "admin"
        await engine.dispose()

    run(scenario())


def test_non_admin_users_are_not_affected_by_the_guard():
    async def scenario():
        engine, sessions, ids = await _database()
        async with _client(sessions, ids["admin1"]) as client:
            promoted = await client.patch(f"/users/{ids['colab']}", json={"role": "financeiro"})
            deactivated = await client.delete(f"/users/{ids['colab']}/deactivate")
        assert promoted.status_code == 200
        assert deactivated.status_code == 204
        assert await _state(sessions, ids["colab"]) == (False, "financeiro")
        await engine.dispose()

    run(scenario())


def test_with_two_admins_one_can_leave_but_the_last_one_cannot():
    async def scenario():
        engine, sessions, ids = await _database(second_admin="active")
        async with _client(sessions, ids["admin1"]) as client:
            assert (await client.delete(f"/users/{ids['admin2']}/deactivate")).status_code == 204
            blocked = await client.delete(f"/users/{ids['admin1']}/deactivate")
        assert (blocked.status_code, blocked.json()["detail"]) == (409, DETAIL)
        assert await _state(sessions, ids["admin1"]) == (True, "admin")
        await engine.dispose()

    run(scenario())


def test_an_admin_may_deactivate_themselves_when_another_admin_remains():
    async def scenario():
        engine, sessions, ids = await _database(second_admin="active")
        async with _client(sessions, ids["admin1"]) as client:
            response = await client.delete(f"/users/{ids['admin1']}/deactivate")
        assert response.status_code == 204
        assert await _state(sessions, ids["admin1"]) == (False, "admin")
        await engine.dispose()

    run(scenario())


def test_with_two_admins_demoting_one_is_allowed_and_demoting_the_other_is_not():
    async def scenario():
        engine, sessions, ids = await _database(second_admin="active")
        async with _client(sessions, ids["admin1"]) as client:
            demoted = await client.patch(f"/users/{ids['admin2']}", json={"role": "user"})
            blocked = await client.patch(f"/users/{ids['admin1']}", json={"role": "user"})
        assert demoted.status_code == 200
        assert (blocked.status_code, blocked.json()["detail"]) == (409, DETAIL)
        assert await _state(sessions, ids["admin1"]) == (True, "admin")
        await engine.dispose()

    run(scenario())


def test_inactive_admins_and_admins_of_other_tenants_do_not_count():
    async def scenario():
        engine, sessions, ids = await _database(second_admin="inactive")
        # admin2 (inativo) e admin_b (outro tenant) não salvam o tenant A.
        async with _client(sessions, ids["admin1"]) as client:
            assert (await client.delete(f"/users/{ids['admin1']}/deactivate")).status_code == 409
            assert (await client.patch(
                f"/users/{ids['admin1']}", json={"role": "user"})).status_code == 409
        await engine.dispose()

    run(scenario())


def test_active_sole_admin_cannot_be_anonymized():
    async def scenario():
        engine, sessions, ids = await _database()
        async with _client(sessions, ids["admin1"]) as client:
            response = await client.post(f"/users/{ids['admin1']}/anonymize")
        assert response.status_code == 409
        async with sessions() as db:
            assert (await db.get(User, ids["admin1"])).name == "admin1"
        await engine.dispose()

    run(scenario())


def test_guard_works_through_the_repository_too():
    async def scenario():
        engine, sessions, ids = await _database()
        async with sessions() as db:
            repository = SqlAlchemyUserManagementRepository(db)
            from app.application.users import LastActiveAdmin
            for call in (
                lambda: repository.deactivate(TENANT_A, ids["admin1"]),
                lambda: repository.update(TENANT_A, ids["admin1"], {"role": "colaborador"}),
            ):
                try:
                    await call()
                except LastActiveAdmin:
                    pass
                else:
                    raise AssertionError("último admin ativo foi removido")
        await engine.dispose()

    run(scenario())
