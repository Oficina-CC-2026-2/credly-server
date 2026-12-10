"""Descoberta de tenants do seed pelos testes: o caminho explícito de super admin.

A tabela `tenant` tem RLS (migração v3c7e1a9d5b2): uma sessão sem tenant no contexto não enxerga nenhuma linha.
Quem precisa achar os tenants do seed (testes de isolamento) faz como a API do super admin: liga
`super_admin_context` e marca o statement com `credly_rls_bypass`.
"""
from sqlalchemy import select

from app.core.middleware.tenant_context import super_admin_context
from app.db.postgres.models import Tenant
from app.db.session import async_session_factory


async def seed_tenant_ids(*cnpjs: str) -> dict[str, str]:
    """`{cnpj: id}` dos tenants pedidos, lidos pelo caminho de super admin."""
    token = super_admin_context.set(True)
    try:
        async with async_session_factory() as session:
            result = await session.execute(
                select(Tenant.id, Tenant.cnpj).where(Tenant.cnpj.in_(cnpjs)).execution_options(credly_rls_bypass=True)
            )
            return {cnpj: str(tenant_id) for tenant_id, cnpj in result}
    finally:
        super_admin_context.reset(token)
