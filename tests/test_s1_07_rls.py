import asyncio
import re

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from app.db.session import async_session_factory, engine as tenant_engine
from app.core.middleware.tenant_context import super_admin_context, tenant_context
from app.db.postgres.models import Tenant, User

def test_s1_07_all_rls_criteria():
    """Agrupa os testes de RLS num único loop asyncio."""
    async def run_tests():
        tenant_context.set(None)
        async with async_session_factory() as session:
            result = await session.execute(
                select(Tenant.id, Tenant.cnpj).where(
                    Tenant.cnpj.in_(("11111111111111", "22222222222222"))
                )
            )
            tenant_ids = {cnpj: str(tenant_id) for tenant_id, cnpj in result}

        assert tenant_ids.keys() >= {"11111111111111", "22222222222222"}, (
            "Execute o seed antes dos testes de RLS."
        )
        tenant_a = tenant_ids["11111111111111"]
        tenant_b = tenant_ids["22222222222222"]

        # ---------------------------------------------------------
        # CRITÉRIO 1: SELECT cru sem variável setada não devolve linhas
        # ---------------------------------------------------------
        tenant_context.set(None)
        async with async_session_factory() as session:
            result = await session.execute(text('SELECT * FROM "user"'))
            rows = result.fetchall()
            assert len(rows) == 0, "FALHA GRAVE: RLS não barrou uma consulta sem tenant_id setado!"

        # ---------------------------------------------------------
        # CRITÉRIO 2: SELECT com Tenant A retorna só linhas do Tenant A
        # ---------------------------------------------------------
        tenant_context.set(tenant_a)
        async with async_session_factory() as session:
            result = await session.execute(text('SELECT * FROM "user"'))
            rows = result.fetchall()
            assert len(rows) > 0, "O banco de testes precisa ter dados da Empresa A."

            # Verificamos se todas as linhas possuem o tenant_a
            for row in rows:
                assert str(row.tenant_id) == tenant_a, "Vazamento! RLS retornou dados de outro tenant."

        # ---------------------------------------------------------
        # CRITÉRIO 3: EXPLAIN usa o índice composto
        # ---------------------------------------------------------
        tenant_context.set(tenant_a)
        async with async_session_factory() as session:
            # Desliga Seq Scan para forçar o planner a usar o índice num dataset minúsculo de testes
            await session.execute(text("SET enable_seqscan = OFF;"))
            result = await session.execute(text(
                f"EXPLAIN SELECT * FROM \"user\" WHERE tenant_id = '{tenant_a}' AND email = 'admin@empresaa.com'"
            ))
            explain_output = "\\n".join(row[0] for row in result.fetchall())
            assert "Index Scan" in explain_output or "Bitmap Index Scan" in explain_output
            result = await session.execute(text("""
                SELECT indexname, indexdef
                FROM pg_indexes
                WHERE schemaname = current_schema() AND tablename = 'user'
            """))
            tenant_first_indexes = {
                index_name
                for index_name, index_definition in result
                if re.search(r"\(\s*tenant_id\s*(?:,|\))", index_definition)
            }
            assert tenant_first_indexes
            assert any(index_name in explain_output for index_name in tenant_first_indexes), (
                "Planner não usou nenhum índice iniciado por tenant_id!"
            )

        # ---------------------------------------------------------
        # CRITÉRIO 4: Teste de Leak no Connection Pool
        # ---------------------------------------------------------
        tenant_context.set(tenant_a)
        async with async_session_factory() as session_a:
            res_a = await session_a.execute(text('SELECT * FROM "user"'))
            rows_a = res_a.fetchall()
            assert all(str(r.tenant_id) == tenant_a for r in rows_a)

        tenant_context.set(None)

        tenant_context.set(tenant_b)
        async with async_session_factory() as session_b:
            res_b = await session_b.execute(text('SELECT * FROM "user"'))
            rows_b = res_b.fetchall()
            assert all(str(r.tenant_id) == tenant_b for r in rows_b)

        tenant_context.set(None)

        async with async_session_factory() as session_c:
            res_c = await session_c.execute(text('SELECT * FROM "user"'))
            rows_c = res_c.fetchall()
            assert len(rows_c) == 0, "POOL LEAK! A conexão foi devolvida suja ao pool."

        # A opção interna sozinha não libera o bypass sem contexto autenticado.
        ordinary_token = super_admin_context.set(False)
        try:
            async with async_session_factory() as session_d:
                with pytest.raises(PermissionError):
                    await session_d.execute(
                        select(User).execution_options(credly_rls_bypass=True)
                    )
        finally:
            super_admin_context.reset(ordinary_token)

        # Uma consulta liberada que falha também não deixa o bypass ativo.
        super_token = super_admin_context.set(True)
        try:
            async with async_session_factory() as session_e:
                with pytest.raises(SQLAlchemyError):
                    await session_e.execute(
                        text("SELECT * FROM missing_table").execution_options(
                            credly_rls_bypass=True,
                        )
                    )
                await session_e.rollback()
                result = await session_e.execute(select(User))
                assert result.scalars().all() == []
        finally:
            super_admin_context.reset(super_token)

        await tenant_engine.dispose()

    asyncio.run(run_tests())
