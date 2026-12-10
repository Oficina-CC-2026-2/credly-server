import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.mongo.collections import (
    InMemoryPolicyAuditCollection,
    serialize_audit_data,
)
from app.db.policy_repository import PolicyRepository
from app.db.postgres.models import (
    Base,
    ExpenseCategory,
    PolicyRule,
    PolicyRuleType,
    ReimbursementPolicy,
    Tenant,
)
from app.domain.auth import AuthenticatedUser
from app.modules.policies.service import PolicyVersionService
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.policies import (
    get_policy_audit_collection_dep,
    get_policy_repository,
    router,
)
from app.domain.clock import today_sao_paulo

TENANT_ID = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
ADMIN_USER_ID = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")


def test_serialize_audit_data_converts_complex_types():
    raw = {
        "uuid": UUID("33333333-3333-3333-3333-333333333333"),
        "decimal": Decimal("123.45"),
        "date": date(2026, 10, 1),
        "datetime": datetime(2026, 10, 1, 12, 0, 0, tzinfo=timezone.utc),
        "nested": [{"val": Decimal("10.00")}],
    }
    serialized = serialize_audit_data(raw)
    assert serialized["uuid"] == "33333333-3333-3333-3333-333333333333"
    assert serialized["decimal"] == "123.45"
    assert serialized["date"] == "2026-10-01"
    assert "2026-10-01T12:00:00" in serialized["datetime"]
    assert serialized["nested"][0]["val"] == "10.00"


def test_audit_log_on_policy_creation():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        audit_collection = InMemoryPolicyAuditCollection()

        async with sessions() as session:
            tenant = Tenant(id=TENANT_ID, name="Audit Tenant", cnpj="11223344000199")
            session.add(tenant)
            await session.commit()

            repo = PolicyRepository(session)
            service = PolicyVersionService(repo, audit_collection=audit_collection)

            policy = await service.create_policy(
                TENANT_ID,
                ADMIN_USER_ID,
                {
                    "nome": "Política Inicial",
                    "versao": 1,
                    "vigente_desde": today_sao_paulo(),
                    "ativa": True,
                },
            )

            logs = await audit_collection.find_by_tenant(TENANT_ID)
            assert len(logs) == 1

            log = logs[0]
            assert log["user_id"] == str(ADMIN_USER_ID)
            assert log["tenant_id"] == str(TENANT_ID)
            assert log["policy_id"] == str(policy.id)
            assert log["action"] == "criacao"
            assert log["antes"] is None
            assert log["depois"] is not None
            assert log["depois"]["nome"] == "Política Inicial"
            assert log["depois"]["versao"] == 1
            assert log["depois"]["ativa"] is True
            assert "data" in log

        await engine.dispose()

    asyncio.run(scenario())


def test_audit_log_on_policy_edition():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        audit_collection = InMemoryPolicyAuditCollection()

        async with sessions() as session:
            tenant = Tenant(id=TENANT_ID, name="Audit Tenant 2", cnpj="22334455000188")
            session.add(tenant)
            await session.commit()

            repo = PolicyRepository(session)
            service = PolicyVersionService(repo, audit_collection=audit_collection)

            # 1. Criação inicial
            original = await service.create_policy(
                TENANT_ID,
                ADMIN_USER_ID,
                {
                    "nome": "Versão 1 Original",
                    "versao": 1,
                    "vigente_desde": date(2026, 1, 1),
                    "ativa": True,
                },
            )

            # 2. Edição de política ativa cria nova versão
            edited = await service.edit_active_policy(
                original.id,
                TENANT_ID,
                {"nome": "Versão 2 Editada", "vigente_desde": date(2026, 6, 1)},
                user_id=ADMIN_USER_ID,
            )

            logs = await audit_collection.find_by_tenant(TENANT_ID)
            assert len(logs) == 2

            edit_log = logs[0]  # Ordem decrescente de inserção
            assert edit_log["action"] == "edicao"
            assert edit_log["user_id"] == str(ADMIN_USER_ID)
            assert edit_log["tenant_id"] == str(TENANT_ID)
            assert edit_log["antes"]["nome"] == "Versão 1 Original"
            assert edit_log["antes"]["versao"] == 1
            assert edit_log["depois"]["nome"] == "Versão 2 Editada"
            assert edit_log["depois"]["versao"] == 2

        await engine.dispose()

    asyncio.run(scenario())


def test_audit_log_on_policy_deactivation_and_deletion():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        audit_collection = InMemoryPolicyAuditCollection()

        async with sessions() as session:
            tenant = Tenant(id=TENANT_ID, name="Audit Tenant 3", cnpj="33445566000177")
            session.add(tenant)
            await session.commit()

            repo = PolicyRepository(session)
            service = PolicyVersionService(repo, audit_collection=audit_collection)

            # 1. Desativação explícita
            draft = await service.create_policy(
                TENANT_ID,
                ADMIN_USER_ID,
                {
                    "nome": "Rascunho",
                    "versao": 1,
                    "vigente_desde": date(2026, 1, 1),
                    "ativa": False,
                },
            )

            deactivated = await service.deactivate_policy(
                draft.id, TENANT_ID, user_id=ADMIN_USER_ID
            )
            assert deactivated.ativa is False

            logs = await audit_collection.find_by_tenant(TENANT_ID)
            deact_log = logs[0]
            assert deact_log["action"] == "desativacao"
            assert deact_log["user_id"] == str(ADMIN_USER_ID)
            assert deact_log["antes"]["id"] == str(draft.id)

            # 2. Exclusão de rascunho
            await service.delete_policy(draft.id, TENANT_ID, user_id=ADMIN_USER_ID)

            logs_after_delete = await audit_collection.find_by_tenant(TENANT_ID)
            delete_log = logs_after_delete[0]
            assert delete_log["action"] == "desativacao"
            assert delete_log["user_id"] == str(ADMIN_USER_ID)
            assert delete_log["antes"]["id"] == str(draft.id)
            assert delete_log["depois"] is None

        await engine.dispose()

    asyncio.run(scenario())


def test_http_audit_endpoints():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        audit_collection = InMemoryPolicyAuditCollection()

        app = FastAPI()
        app.include_router(router)

        async def session_override():
            async with sessions() as session:
                yield session

        async def admin_override():
            return AuthenticatedUser(id=ADMIN_USER_ID, tenant_id=TENANT_ID, role="admin")

        def audit_collection_override():
            return audit_collection

        app.dependency_overrides[get_current_user] = admin_override
        app.dependency_overrides[get_policy_audit_collection_dep] = audit_collection_override

        async with sessions() as session:
            tenant = Tenant(id=TENANT_ID, name="HTTP Audit Empresa", cnpj="44556677000166")
            session.add(tenant)
            await session.commit()

            repo = PolicyRepository(session)
            app.dependency_overrides[get_policy_repository] = lambda: repo

            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                # 1. POST /policies cria e gera log de auditoria
                res_create = await client.post(
                    "/policies",
                    json={
                        "nome": "Política HTTP Teste",
                        "versao": 1,
                        "vigente_desde": "2026-10-01",
                        "ativa": True,
                    },
                )
                assert res_create.status_code == 201
                policy_data = res_create.json()
                policy_id = policy_data["id"]

                # 2. PATCH /policies/{id} altera e gera log de edição
                res_patch = await client.patch(
                    f"/policies/{policy_id}",
                    json={"nome": "Política HTTP Alterada"},
                )
                assert res_patch.status_code == 200

                # 3. GET /policies/audit retorna os logs do tenant
                res_audit = await client.get("/policies/audit")
                assert res_audit.status_code == 200
                logs = res_audit.json()
                assert len(logs) == 2

                # O mais recente é a edição
                assert logs[0]["action"] == "edicao"
                assert logs[0]["user_id"] == str(ADMIN_USER_ID)
                assert logs[0]["tenant_id"] == str(TENANT_ID)

                # O primeiro é a criação
                assert logs[1]["action"] == "criacao"
                assert logs[1]["antes"] is None
                assert logs[1]["depois"]["nome"] == "Política HTTP Teste"

                # 4. GET /policies/{policy_id}/audit filtra por política
                res_policy_audit = await client.get(f"/policies/{policy_id}/audit")
                assert res_policy_audit.status_code == 200
                policy_logs = res_policy_audit.json()
                assert len(policy_logs) >= 1

        await engine.dispose()

    asyncio.run(scenario())


def test_rule_mutations_generate_audit_logs():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        audit = InMemoryPolicyAuditCollection()

        async with sessions() as session:
            tenant = Tenant(name="Rule Audit", cnpj="55667788000155")
            session.add(tenant)
            await session.flush()
            policy = ReimbursementPolicy(
                tenant_id=tenant.id,
                nome="Policy",
                versao=1,
                vigente_desde=today_sao_paulo(),
                ativa=False,
            )
            session.add(policy)
            category = ExpenseCategory(
                tenant_id=tenant.id,
                name="Categoria auditada",
            )
            session.add(category)
            await session.commit()
            service = PolicyVersionService(PolicyRepository(session), audit)
            rule = await service.create_rule(
                policy.id,
                tenant.id,
                ADMIN_USER_ID,
                {
                    "category_id": category.id,
                    "tipo": PolicyRuleType.limite_por_despesa,
                    "valor": Decimal("100.00"),
                    "unidade": "BRL",
                },
            )
            updated = await service.update_rule(
                policy.id, rule.id, tenant.id, ADMIN_USER_ID,
                {"valor": Decimal("120.00")},
            )
            await service.delete_rule(policy.id, updated.id, tenant.id, ADMIN_USER_ID)
            logs = await audit.find_by_tenant(tenant.id)
            assert [item["action"] for item in logs] == [
                "regra_desativacao", "regra_edicao", "regra_criacao"
            ]
            assert logs[1]["antes"]["valor"] == "100.00"
            assert logs[1]["depois"]["valor"] == "120.00"
        await engine.dispose()

    asyncio.run(scenario())


def test_active_policy_deactivation_is_real_and_audited():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        audit = InMemoryPolicyAuditCollection()
        async with sessions() as session:
            tenant = Tenant(name="Deactivate Audit", cnpj="66778899000144")
            session.add(tenant)
            await session.flush()
            policy = ReimbursementPolicy(
                tenant_id=tenant.id, nome="Active", versao=1,
                vigente_desde=today_sao_paulo(), ativa=True,
            )
            session.add(policy)
            await session.commit()
            service = PolicyVersionService(PolicyRepository(session), audit)
            result = await service.deactivate_policy(policy.id, tenant.id, ADMIN_USER_ID)
            assert result.id == policy.id
            assert result.ativa is False
            logs = await audit.find_by_tenant(tenant.id)
            assert logs[0]["action"] == "desativacao"
            assert logs[0]["antes"]["ativa"] is True
            assert logs[0]["depois"]["ativa"] is False
        await engine.dispose()

    asyncio.run(scenario())
