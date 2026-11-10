import asyncio
from types import SimpleNamespace
from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.postgres.models import Base, Tenant
from app.domain.auth import AuthenticatedUser
from app.main import create_app
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.sprint3 import session as tenant_session


TENANT_A = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
TENANT_B = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")


class FakeTenantSession:
    """Guarda dois tenants e registra quais ids foram lidos."""

    def __init__(self):
        self.tenants = {
            TENANT_A: SimpleNamespace(
                id=TENANT_A, name="Empresa A", cnpj="11111111000111",
                plan="pro", status="ativo",
            ),
            TENANT_B: SimpleNamespace(
                id=TENANT_B, name="Empresa B", cnpj="22222222000122",
                plan="free", status="ativo",
            ),
        }
        self.reads = []
        self.commits = 0

    async def get(self, model, tenant_id):
        assert model is Tenant
        self.reads.append(tenant_id)
        return self.tenants.get(tenant_id)

    async def commit(self):
        self.commits += 1

    async def refresh(self, _obj):
        return None


async def client_for(db, *, role="admin", tenant_id=TENANT_A, authenticated=True):
    async def current_user():
        return AuthenticatedUser(id=uuid4(), tenant_id=tenant_id, role=role)

    async def session_override():
        yield db

    app = create_app()
    if authenticated:
        app.dependency_overrides[get_current_user] = current_user
    app.dependency_overrides[tenant_session] = session_override
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def call(db, method, json=None, **client_kwargs):
    async def scenario():
        async with await client_for(db, **client_kwargs) as client:
            return await client.request(method, "/tenants/me", json=json)

    return asyncio.run(scenario())


def test_admin_reads_own_company_data():
    db = FakeTenantSession()
    response = call(db, "GET")
    assert response.status_code == 200
    assert response.json() == {
        "id": str(TENANT_A), "name": "Empresa A", "cnpj": "11111111000111",
        "plan": "pro", "status": "active",
    }


def test_admin_edits_name_and_cnpj_plan_stay_unchanged():
    db = FakeTenantSession()
    response = call(db, "PATCH", {"name": "  Empresa A Ltda  "})
    assert response.status_code == 200
    assert response.json()["name"] == "Empresa A Ltda"
    assert response.json()["cnpj"] == "11111111000111"
    assert response.json()["plan"] == "pro"
    assert db.tenants[TENANT_A].name == "Empresa A Ltda"
    assert db.commits == 1


def test_isolation_admin_only_reads_and_edits_own_tenant():
    """Critério de aceite: Admin de outro tenant não lê nem edita."""
    db = FakeTenantSession()

    read_b = call(db, "GET", tenant_id=TENANT_B)
    edit_b = call(db, "PATCH", {"name": "Empresa B Renomeada"}, tenant_id=TENANT_B)

    assert read_b.json()["id"] == str(TENANT_B)
    assert edit_b.json()["id"] == str(TENANT_B)
    assert db.tenants[TENANT_A].name == "Empresa A"
    assert db.reads == [TENANT_B, TENANT_B]


def test_admin_cannot_change_cnpj_plan_or_status():
    """Critério de aceite: CNPJ e plano só o Super Admin altera."""
    db = FakeTenantSession()
    for payload in (
        {"cnpj": "99999999000199"},
        {"plan": "enterprise"},
        {"status": "suspended"},
        {"name": "Empresa A", "cnpj": "99999999000199"},
        {"name": "Empresa A", "tenant_id": str(TENANT_B)},
    ):
        response = call(db, "PATCH", payload)
        assert response.status_code == 422, payload
    assert db.tenants[TENANT_A].cnpj == "11111111000111"
    assert db.tenants[TENANT_A].plan == "pro"
    assert db.commits == 0


def test_blank_or_missing_name_is_rejected():
    db = FakeTenantSession()
    for payload in ({}, {"name": ""}, {"name": "   "}, {"name": None}, {"name": "x" * 201}):
        response = call(db, "PATCH", payload)
        assert response.status_code == 422, payload
    assert db.tenants[TENANT_A].name == "Empresa A"


def test_only_tenant_admin_can_use_tenant_settings():
    db = FakeTenantSession()
    for role in ("colaborador", "financeiro"):
        assert call(db, "GET", role=role).status_code == 403
        assert call(db, "PATCH", {"name": "X"}, role=role).status_code == 403
    assert call(db, "GET", role="super_admin", tenant_id=None).status_code == 403
    assert db.tenants[TENANT_A].name == "Empresa A"


def test_requires_authentication():
    db = FakeTenantSession()
    assert call(db, "GET", authenticated=False).status_code == 401
    assert call(db, "PATCH", {"name": "X"}, authenticated=False).status_code == 401


def test_missing_tenant_returns_404():
    db = FakeTenantSession()
    missing = uuid4()
    assert call(db, "GET", tenant_id=missing).status_code == 404
    assert call(db, "PATCH", {"name": "X"}, tenant_id=missing).status_code == 404


def test_super_admin_updates_name_cnpj_and_plan_with_validation():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        tenant_a, tenant_b = uuid4(), uuid4()
        async with sessions() as database:
            database.add_all([
                Tenant(id=tenant_a, name="Empresa A", cnpj="11222333000181"),
                Tenant(id=tenant_b, name="Empresa B", cnpj="45723174000110"),
            ])
            await database.commit()

        async def session_override():
            async with sessions() as database:
                yield database

        async def super_admin():
            return AuthenticatedUser(id=uuid4(), tenant_id=None, role="super_admin")

        app = create_app()
        app.dependency_overrides[get_current_user] = super_admin
        app.dependency_overrides[tenant_session] = session_override
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            updated = await client.patch(
                f"/tenants/{tenant_a}",
                json={
                    "name": "Empresa A Premium",
                    "cnpj": "11.444.777/0001-61",
                    "plan": "enterprise",
                },
            )
            duplicate = await client.patch(
                f"/tenants/{tenant_a}", json={"cnpj": "45.723.174/0001-10"}
            )
            invalid = await client.patch(
                f"/tenants/{tenant_a}", json={"cnpj": "11.444.777/0001-62"}
            )
        assert updated.status_code == 200
        assert updated.json()["name"] == "Empresa A Premium"
        assert updated.json()["cnpj"] == "11444777000161"
        assert updated.json()["plan"] == "enterprise"
        assert duplicate.status_code == 409
        assert invalid.status_code == 422
        await engine.dispose()

    asyncio.run(scenario())


def test_admin_cannot_use_super_admin_tenant_update():
    async def scenario():
        db = FakeTenantSession()
        async with await client_for(db, role="admin", tenant_id=TENANT_A) as client:
            response = await client.patch(
                f"/tenants/{TENANT_A}", json={"plan": "enterprise"}
            )
        assert response.status_code == 403

    asyncio.run(scenario())
