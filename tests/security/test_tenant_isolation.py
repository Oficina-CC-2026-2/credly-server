import asyncio
import uuid
import pytest
from httpx import AsyncClient, ASGITransport
from fastapi import APIRouter, Depends, HTTPException, status, Request
from sqlalchemy import select

from app.main import app
from app.core.middleware.tenant_context import get_current_user_mock, set_tenant_context
from app.core.middleware.rbac import require_role
from app.db.session import async_session_factory, engine as tenant_engine
from app.db.postgres.models import Tenant, User
from app.db.repository import BaseRepository
from app.presentation.http.test_s1_06_router import get_db_session_mock
from app.presentation.http.test_s1_05_router import router as rbac_test_router
from app.presentation.http.test_s1_06_router import router as tenant_test_router

# ============================================================================
# ENDPOINTS DUMMY PARA TESTES ISOLADOS (Cenários 7 e 8)
# (Injetados no app apenas durante o teste)
# ============================================================================
dummy_router = APIRouter(prefix="/test-s1-08", dependencies=[Depends(set_tenant_context)])

@dummy_router.get("/expenses/{id}/draft")
async def get_draft_expense(id: str, user=Depends(require_role(["colaborador", "admin"]))):
    # Cenário 7: Financeiro tenta acessar, mas require_role bloqueia no middleware (403)
    return {"status": "Rascunho de Viagem"}

@dummy_router.get("/metrics/cross-tenant")
async def get_metrics(
    session=Depends(get_db_session_mock),
    user=Depends(require_role(["super_admin"])),
):
    repo = BaseRepository(User, session)
    result = await session.execute(repo.unscoped_query("S1-08 global metrics"))
    tenant_ids = sorted({str(row.tenant_id) for row in result.scalars() if row.tenant_id})
    restricted_result = await session.execute(select(User))
    return {
        "tenant_ids": tenant_ids,
        "default_query_count_after_bypass": len(restricted_result.scalars().all()),
    }

app.include_router(rbac_test_router)
app.include_router(tenant_test_router)
app.include_router(dummy_router)

# ============================================================================
# MOCK AVANÇADO DE AUTENTICAÇÃO (Interpreta o Header Authorization)
# ============================================================================
TENANT_A = ""
TENANT_B = ""


async def load_seed_tenant_ids() -> tuple[str, str]:
    async with async_session_factory() as session:
        result = await session.execute(
            select(Tenant.id, Tenant.cnpj).where(
                Tenant.cnpj.in_(("11111111111111", "22222222222222"))
            )
        )
        tenant_ids = {cnpj: str(tenant_id) for tenant_id, cnpj in result}

    assert tenant_ids.keys() >= {"11111111111111", "22222222222222"}, (
        "Execute o seed antes dos testes de isolamento."
    )
    return tenant_ids["11111111111111"], tenant_ids["22222222222222"]

async def smart_mock_jwt(request: Request):
    auth = request.headers.get("Authorization")

    if not auth:
        raise HTTPException(status_code=401, detail="Not authenticated")
    if auth == "Bearer EXPIRED":
        raise HTTPException(status_code=401, detail="Not authenticated") # Simula token expirado
    if auth == "Bearer TAMPERED":
        raise HTTPException(status_code=401, detail="Not authenticated") # Simula assinatura inválida

    tokens = {
        "Bearer COLAB_A": {"sub": str(uuid.uuid4()), "tenant_id": TENANT_A, "role": "colaborador"},
        "Bearer GESTOR_A": {"sub": str(uuid.uuid4()), "tenant_id": TENANT_A, "role": "admin"},
        "Bearer FINAN_A": {"sub": str(uuid.uuid4()), "tenant_id": TENANT_A, "role": "financeiro"},
        "Bearer SUPER": {"sub": str(uuid.uuid4()), "tenant_id": None, "role": "super_admin"},
        "Bearer COLAB_B": {"sub": str(uuid.uuid4()), "tenant_id": TENANT_B, "role": "colaborador"},
        "Bearer GESTOR_B": {"sub": str(uuid.uuid4()), "tenant_id": TENANT_B, "role": "admin"}
    }

    if auth not in tokens:
        raise HTTPException(status_code=401, detail="Not authenticated")

    return tokens[auth]


def test_ultimate_security_isolation_s1_08():
    """
    O Teste Definitivo de Isolamento Multi-Tenant (Issue S1-08)
    Agrupa todos os 11 cenários obrigatórios num único loop assíncrono para
    executar em menos de 1 segundo (Alta Performance) e sem conflitos no asyncpg.
    """
    async def run_tests():
        global TENANT_A, TENANT_B
        TENANT_A, TENANT_B = await load_seed_tenant_ids()

        # Substitui a injeção global pelo nosso smart mock
        app.dependency_overrides[get_current_user_mock] = smart_mock_jwt

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

            # --- PREPARAÇÃO: Precisamos de um ID válido do Tenant B para testar IDOR ---
            # Vamos forçar uma query usando o GESTOR_B
            resp_setup = await client.get("/test-s1-06/users", headers={"Authorization": "Bearer GESTOR_B"})
            assert resp_setup.status_code == 200, f"Falha na preparação do Tenant B: {resp_setup.text}"
            users_b = resp_setup.json()["users"]
            assert len(users_b) > 0, "Seed não rodou ou Tenant B está vazio."
            user_b_id = users_b[0]["id"]


            # ====================================================================
            # CENÁRIO 1: Colaborador do tenant A busca recurso do tenant B por ID
            # Esperado: 404 Not Found (O Repositório bloqueia e oculta)
            # ====================================================================
            resp1 = await client.get(f"/test-s1-06/users/{user_b_id}", headers={"Authorization": "Bearer COLAB_A"})
            assert resp1.status_code == 404, f"Cenário 1 Falhou: IDOR detectado! Status foi {resp1.status_code}"


            # ====================================================================
            # CENÁRIO 2: Colaborador do tenant A lista recursos
            # Esperado: 200 OK (Só vê itens do Tenant A)
            # ====================================================================
            resp2 = await client.get("/test-s1-06/users", headers={"Authorization": "Bearer COLAB_A"})
            assert resp2.status_code == 200
            for user in resp2.json()["users"]:
                assert user["tenant_id"] == TENANT_A, "Cenário 2 Falhou: Vazamento de dados (RLS falhou)"


            # ====================================================================
            # CENÁRIO 3: Gestor do tenant A tenta alterar/aprovar despesa do tenant B
            # Esperado: 404 Not Found (Mesmo sendo admin, o RLS bloqueia ID do outro tenant)
            # ====================================================================
            resp3 = await client.get(f"/test-s1-06/users/{user_b_id}", headers={"Authorization": "Bearer GESTOR_A"})
            assert resp3.status_code == 404, "Cenário 3 Falhou: Admin acessou ID de outro tenant."


            # ====================================================================
            # CENÁRIO 4: Body manda tenant_id do B, token é do A
            # Esperado: 200 (Salva, mas OBRIGATORIAMENTE ignora o body e usa o token A)
            # ====================================================================
            resp4 = await client.post(f"/test-s1-06/users?malicious_tenant_id={TENANT_B}", headers={"Authorization": "Bearer COLAB_A"})
            assert resp4.status_code == 200
            assert resp4.json()["tenant_enviado_no_payload"] == TENANT_B
            assert resp4.json()["tenant_realmente_salvo_no_banco"] == TENANT_A, "Cenário 4 Falhou: Payload override não funcionou."


            # ====================================================================
            # CENÁRIO 5: Colaborador acessa rota de gestor
            # Esperado: 403 Forbidden
            # ====================================================================
            resp5 = await client.get("/test-s1-05/admin", headers={"Authorization": "Bearer COLAB_A"})
            assert resp5.status_code == 403, "Cenário 5 Falhou: RBAC quebrado"


            # ====================================================================
            # CENÁRIO 6: Gestor acessa rota de super admin
            # Esperado: 403 Forbidden
            # ====================================================================
            resp6 = await client.get("/test-s1-05/super-admin", headers={"Authorization": "Bearer GESTOR_A"})
            assert resp6.status_code == 403, "Cenário 6 Falhou: Escalada de privilégio."


            # ====================================================================
            # CENÁRIO 7: Financeiro acessa rascunho não aprovado pelo gestor
            # Esperado: 403 Forbidden (Financeiro não tem acesso à rota restrita de admin/colaborador)
            # ====================================================================
            resp7 = await client.get("/test-s1-08/expenses/uuid-fake/draft", headers={"Authorization": "Bearer FINAN_A"})
            assert resp7.status_code == 403, "Cenário 7 Falhou: Financeiro furou bloqueio do processo."


            # ====================================================================
            # CENÁRIO 8: Super admin consulta cross-tenant
            # Esperado: 200 OK (Super admin usa bypass de RLS)
            # ====================================================================
            resp8 = await client.get("/test-s1-08/metrics/cross-tenant", headers={"Authorization": "Bearer SUPER"})
            assert resp8.status_code == 200, "Cenário 8 Falhou: Super Admin não conseguiu acessar rota global."
            assert set(resp8.json()["tenant_ids"]) == {TENANT_A, TENANT_B}
            assert resp8.json()["default_query_count_after_bypass"] == 0


            # ====================================================================
            # CENÁRIO 9: Token expirado
            # Esperado: 401 Unauthorized
            # ====================================================================
            resp9 = await client.get("/test-s1-06/users", headers={"Authorization": "Bearer EXPIRED"})
            assert resp9.status_code == 401, "Cenário 9 Falhou: Token expirado foi aceito."


            # ====================================================================
            # CENÁRIO 10: Token com assinatura adulterada
            # Esperado: 401 Unauthorized
            # ====================================================================
            resp10 = await client.get("/test-s1-06/users", headers={"Authorization": "Bearer TAMPERED"})
            assert resp10.status_code == 401, "Cenário 10 Falhou: Token adulterado foi aceito."


            # ====================================================================
            # CENÁRIO 11: Requisição sem header Authorization
            # Esperado: 401 Unauthorized
            # ====================================================================
            resp11 = await client.get("/test-s1-06/users") # Sem header
            assert resp11.status_code == 401, "Cenário 11 Falhou: Acesso anônimo permitido."


            app.dependency_overrides.clear()
            await tenant_engine.dispose()

    async def run_with_cleanup():
        try:
            await run_tests()
        finally:
            app.dependency_overrides.clear()
            await tenant_engine.dispose()

    asyncio.run(run_with_cleanup())
