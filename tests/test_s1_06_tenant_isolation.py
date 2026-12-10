import asyncio
import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select
from app.core.middleware.tenant_context import get_current_user_mock
from app.main import create_app
from app.db.session import async_session_factory, engine as tenant_engine
from app.db.postgres.models import Tenant, User
from app.db.repository import BaseRepository
from credly_test_support.tenant_lookup import seed_tenant_ids
from credly_test_support.tenant_router import router as tenant_test_router


def test_unscoped_query_requires_reason_and_super_admin_context():
    repo = BaseRepository(User, None)

    with pytest.raises(ValueError):
        repo.unscoped_query("")

    with pytest.raises(HTTPException) as exc:
        repo.unscoped_query("unauthorized attempt")

    assert exc.value.status_code == 403

def test_s1_06_all_security_criteria():
    """
    Agrupa todos os critérios de segurança em um único loop de eventos assíncronos
    para evitar que o asyncpg reclame de 'different loop' ou 'another operation is in progress'.
    """
    app = create_app()
    app.include_router(tenant_test_router)

    async def run_all_tests():
        # `tenant` tem RLS: o seed é achado pelo caminho explícito de super admin.
        tenant_a = (await seed_tenant_ids("11111111111111")).get("11111111111111")
        assert tenant_a is not None, "Execute o seed antes dos testes de isolamento."

        async def tenant_a_user():
            return {
                "sub": "b8a8b12f-9b1d-4826-8db7-3d9fc2c4b5d8",
                "tenant_id": str(tenant_a),
                "role": "admin",
            }

        app.dependency_overrides[get_current_user_mock] = tenant_a_user
        transport = httpx.ASGITransport(app=app)

        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # =================================================================
            # CRITÉRIO 1: Query sem filtro manual já vem filtrada pelo tenant
            # =================================================================
            resp1 = await client.get("/test-s1-06/users")
            assert resp1.status_code == 200
            data1 = resp1.json()

            tenant_mockado = data1["tenant_id_injetado_via_token"]
            assert len(data1["users"]) > 0, "O banco precisa ter usuários da Empresa A para testar."

            for user in data1["users"]:
                assert str(user["tenant_id"]) == str(tenant_mockado), "Vazamento detectado!"

            # =================================================================
            # CRITÉRIO 2: Buscar por ID de outro tenant devolve 404 (Anti-IDOR)
            # =================================================================
            uuid_inexistente_ou_outra_empresa = "99999999-9999-9999-9999-999999999999"
            resp2 = await client.get(f"/test-s1-06/users/{uuid_inexistente_ou_outra_empresa}")
            assert resp2.status_code == 404, "A API deve retornar 404 para não vazar a existência!"

            # =================================================================
            # CRITÉRIO 3: tenant_id no body é ignorado em favor do token
            # =================================================================
            malicious_tenant = "22222222-2222-2222-2222-222222222222"
            resp3 = await client.post(f"/test-s1-06/users?malicious_tenant_id={malicious_tenant}")
            assert resp3.status_code == 200

            data3 = resp3.json()
            assert data3["tenant_enviado_no_payload"] == malicious_tenant
            assert str(data3["tenant_realmente_salvo_no_banco"]) != malicious_tenant, "Falha de Injeção!"

        app.dependency_overrides.clear()
        await tenant_engine.dispose()

    # Executa todos os testes dentro de um único event loop do Python
    async def run_with_cleanup():
        try:
            await run_all_tests()
        finally:
            app.dependency_overrides.clear()
            await tenant_engine.dispose()

    asyncio.run(run_with_cleanup())
