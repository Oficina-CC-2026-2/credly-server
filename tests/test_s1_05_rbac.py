import pytest
from httpx import AsyncClient, ASGITransport
from app.main import app
from app.core.middleware.tenant_context import get_current_user_mock
from app.presentation.http.test_s1_05_router import router as rbac_test_router

app.include_router(rbac_test_router)

def override_user_role(role: str | None):
    """
    Substitui a dependência de autenticação do FastAPI
    para simular diferentes papéis (roles) ou ausência de token.
    """
    async def _mock_user():
        if role is None:
            return None # Simula falta de token ou token inválido
        return {
            "sub": "b8a8b12f-9b1d-4826-8db7-3d9fc2c4b5d8",
            "tenant_id": "bc715849-43e7-4ffd-9a02-f1d886be6567",
            "role": role
        }
    app.dependency_overrides[get_current_user_mock] = _mock_user


@pytest.mark.anyio
async def test_rbac_unauthenticated_returns_401():
    """Critério: Requisição sem token (simulada por None) recebe 401."""
    override_user_role(None)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.get("/test-s1-05/colaborador")

    assert response.status_code == 401
    assert response.json()["detail"] == "Not authenticated"


@pytest.mark.anyio
async def test_rbac_colaborador_accessing_admin_returns_403():
    """Critério: Colaborador tentando acessar rota de gestor recebe 403."""
    override_user_role("colaborador")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.get("/test-s1-05/admin")

    assert response.status_code == 403
    assert response.json()["detail"] == "Operation not permitted"


@pytest.mark.anyio
async def test_rbac_admin_accessing_financeiro_returns_403():
    """Critério: Gestor tentando acessar rota de financeiro recebe 403."""
    override_user_role("admin")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.get("/test-s1-05/financeiro")

    assert response.status_code == 403
    assert response.json()["detail"] == "Operation not permitted"


@pytest.mark.anyio
async def test_rbac_financeiro_accessing_super_admin_returns_403():
    """Critério: Financeiro tentando acessar rota de super admin recebe 403."""
    override_user_role("financeiro")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.get("/test-s1-05/super-admin")

    assert response.status_code == 403
    assert response.json()["detail"] == "Operation not permitted"


@pytest.mark.anyio
async def test_rbac_super_admin_accessing_admin_returns_403():
    """Critério Crítico: O super_admin NÃO deve herdar automaticamente admin de tenant."""
    override_user_role("super_admin")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.get("/test-s1-05/admin")

    assert response.status_code == 403
    assert response.json()["detail"] == "Operation not permitted"


@pytest.mark.anyio
async def test_rbac_each_role_accesses_own_route_successfully():
    """Critério: Cada papel acessando sua própria rota com sucesso (200 OK)."""
    roles = ["colaborador", "admin", "financeiro", "super_admin"]

    # Mapeamento do role para a sua rota dedicada
    route_map = {
        "colaborador": "/test-s1-05/colaborador",
        "admin": "/test-s1-05/admin",
        "financeiro": "/test-s1-05/financeiro",
        "super_admin": "/test-s1-05/super-admin"
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        for role in roles:
            override_user_role(role)
            response = await ac.get(route_map[role])

            assert response.status_code == 200
            assert "Acesso liberado" in response.json()["msg"]
            assert response.json()["user"]["role"] == role

    # Importante limpar o override global ao final do teste
    app.dependency_overrides.clear()
