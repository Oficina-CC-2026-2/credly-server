import asyncio
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.domain.auth import AuthenticatedUser
from app.db.mongo.collections import InMemoryPolicyAuditCollection
from app.db.postgres.models import PolicyRuleType, ReimbursementPolicy
from app.main import create_app
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.policies import (
    get_policy_audit_collection_dep,
    get_policy_repository,
)
from app.presentation.http.policy_schemas import RuleCreate


TENANT_A = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
TENANT_B = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
CATEGORY = UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")


class FakePolicyRepository:
    def __init__(self):
        self.policies = {}
        self.rules = {}

    async def list_policies(self, tenant_id):
        return [p for p in self.policies.values() if p.tenant_id == tenant_id]

    async def get_policy(self, policy_id, tenant_id):
        policy = self.policies.get(policy_id)
        if policy is None or policy.tenant_id != tenant_id:
            raise HTTPException(404, "Política não encontrada")
        return policy

    async def create_policy(self, tenant_id, values):
        if values["ativa"] and any(
            p.tenant_id == tenant_id and p.ativa for p in self.policies.values()
        ):
            raise HTTPException(409, "O tenant já possui uma política ativa")
        policy = SimpleNamespace(id=uuid4(), tenant_id=tenant_id, **values)
        self.policies[policy.id] = policy
        return policy

    async def update_policy(self, policy_id, tenant_id, values):
        policy = await self.get_policy(policy_id, tenant_id)
        if values.get("ativa") and any(
            p.id != policy_id and p.tenant_id == tenant_id and p.ativa
            for p in self.policies.values()
        ):
            raise HTTPException(409, "O tenant já possui uma política ativa")
        for key, value in values.items():
            setattr(policy, key, value)
        return policy

    async def delete_policy(self, policy_id, tenant_id):
        await self.get_policy(policy_id, tenant_id)
        del self.policies[policy_id]

    async def list_rules(self, policy_id, tenant_id):
        await self.get_policy(policy_id, tenant_id)
        return [r for r in self.rules.values() if r.policy_id == policy_id]

    async def get_rule(self, policy_id, rule_id, tenant_id):
        await self.get_policy(policy_id, tenant_id)
        rule = self.rules.get(rule_id)
        if rule is None or rule.policy_id != policy_id:
            raise HTTPException(404, "Regra não encontrada")
        return rule

    async def create_rule(self, policy_id, tenant_id, values):
        await self.get_policy(policy_id, tenant_id)
        rule = SimpleNamespace(id=uuid4(), policy_id=policy_id, **values)
        self.rules[rule.id] = rule
        return rule

    async def update_rule(self, policy_id, rule_id, tenant_id, values):
        rule = await self.get_rule(policy_id, rule_id, tenant_id)
        for key, value in values.items():
            setattr(rule, key, value)
        return rule

    async def delete_rule(self, policy_id, rule_id, tenant_id):
        rule = await self.get_rule(policy_id, rule_id, tenant_id)
        del self.rules[rule_id]
        return rule.policy_id


def user(role="admin", tenant_id=TENANT_A):
    async def override():
        return AuthenticatedUser(id=uuid4(), tenant_id=tenant_id, role=role)

    return override


async def client_for(repository, *, role="admin", tenant_id=TENANT_A):
    async def repository_override():
        return repository

    app = create_app()
    app.dependency_overrides[get_current_user] = user(role, tenant_id)
    app.dependency_overrides[get_policy_repository] = repository_override
    app.dependency_overrides[get_policy_audit_collection_dep] = (
        InMemoryPolicyAuditCollection
    )
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def policy_body(*, ativa=True):
    return {
        "nome": "Política nacional",
        "versao": 1,
        "vigente_desde": "2026-09-29",
        "ativa": ativa,
    }


def test_only_admin_can_create_or_edit_policy():
    async def scenario():
        repository = FakePolicyRepository()
        async with await client_for(repository, role="colaborador") as client:
            create = await client.post("/policies", json=policy_body())
            update = await client.patch(f"/policies/{uuid4()}", json={"nome": "X"})
        assert create.status_code == 403
        assert update.status_code == 403
        assert repository.policies == {}

    asyncio.run(scenario())


def test_policy_crud_uses_tenant_from_authenticated_user():
    async def scenario():
        repository = FakePolicyRepository()
        async with await client_for(repository) as client:
            created = await client.post("/policies", json=policy_body())
            assert created.status_code == 201
            policy_id = created.json()["id"]
            assert created.json()["tenant_id"] == str(TENANT_A)

            listed = await client.get("/policies")
            assert [item["id"] for item in listed.json()] == [policy_id]

            updated = await client.patch(
                f"/policies/{policy_id}", json={"nome": "Política revisada"}
            )
            assert updated.json()["nome"] == "Política revisada"

            deleted = await client.delete(f"/policies/{policy_id}")
            assert deleted.status_code == 204
            assert (await client.get("/policies")).json() == []

    asyncio.run(scenario())


def test_tenant_cannot_read_or_edit_another_tenants_policy():
    async def scenario():
        repository = FakePolicyRepository()
        policy = await repository.create_policy(
            TENANT_B,
            {
                "nome": "Tenant B",
                "versao": 1,
                "vigente_desde": date(2026, 9, 29),
                "ativa": True,
            },
        )
        async with await client_for(repository, tenant_id=TENANT_A) as client:
            assert (await client.get(f"/policies/{policy.id}")).status_code == 404
            assert (
                await client.patch(f"/policies/{policy.id}", json={"nome": "Invadida"})
            ).status_code == 404
            assert (await client.delete(f"/policies/{policy.id}")).status_code == 404
            assert (
                await client.get(f"/policies/{policy.id}/rules")
            ).status_code == 404
            assert (
                await client.post(
                    f"/policies/{policy.id}/rules",
                    json={
                        "category_id": str(CATEGORY),
                        "tipo": "limite_por_despesa",
                        "valor": "10.00",
                        "unidade": "BRL",
                    },
                )
            ).status_code == 404

    asyncio.run(scenario())


def test_only_one_active_policy_is_allowed_per_tenant():
    async def scenario():
        repository = FakePolicyRepository()
        async with await client_for(repository) as client:
            first = await client.post("/policies", json=policy_body())
            second = await client.post("/policies", json=policy_body())
        assert first.status_code == 201
        assert second.status_code == 409

    asyncio.run(scenario())


def test_rule_crud_supports_all_required_types():
    async def scenario():
        repository = FakePolicyRepository()
        async with await client_for(repository) as client:
            policy = (await client.post("/policies", json=policy_body())).json()
            for index, rule_type in enumerate(PolicyRuleType, start=1):
                response = await client.post(
                    f"/policies/{policy['id']}/rules",
                    json={
                        "category_id": str(UUID(int=index)),
                        "tipo": rule_type.value,
                        "valor": (
                            None
                            if rule_type == PolicyRuleType.categoria_nao_reembolsavel
                            else f"{index * 100}.50"
                        ),
                        "unidade": "BRL",
                    },
                )
                assert response.status_code == 201
                assert response.json()["tipo"] == rule_type.value
                assert response.headers["X-Policy-Id"] == policy["id"]
                assert response.headers["X-Policy-Version"] == "1"

            rules = (await client.get(f"/policies/{policy['id']}/rules")).json()
            assert {rule["tipo"] for rule in rules} == {item.value for item in PolicyRuleType}

            rule_id = rules[0]["id"]
            updated = await client.patch(
                f"/policies/{policy['id']}/rules/{rule_id}",
                json={"valor": "999.99"},
            )
            assert updated.status_code == 200
            assert Decimal(updated.json()["valor"]) == Decimal("999.99")
            assert updated.headers["X-Policy-Id"] == policy["id"]
            assert updated.headers["X-Policy-Version"] == "1"
            deleted = await client.delete(f"/policies/{policy['id']}/rules/{rule_id}")
            assert deleted.status_code == 204
            assert deleted.headers["X-Policy-Id"] == policy["id"]
            assert deleted.headers["X-Policy-Version"] == "1"

    asyncio.run(scenario())


def test_rule_value_must_be_positive_brl_with_two_decimal_places():
    valid = RuleCreate(
        category_id=CATEGORY,
        tipo=PolicyRuleType.limite_por_despesa,
        valor=Decimal("10.25"),
        unidade="BRL",
    )
    assert valid.valor == Decimal("10.25")

    for invalid_value in ("0", "-1.00", "10.999"):
        try:
            RuleCreate(
                category_id=CATEGORY,
                tipo=PolicyRuleType.limite_por_despesa,
                valor=invalid_value,
                unidade="BRL",
            )
        except ValidationError:
            pass
        else:
            raise AssertionError(f"valor inválido aceito: {invalid_value}")


def test_database_model_has_one_active_policy_index_per_tenant():
    indexes = {index.name: index for index in ReimbursementPolicy.__table__.indexes}
    active_index = indexes["uq_reimbursement_policy_one_active_per_tenant"]
    assert active_index.unique is True
    assert [column.name for column in active_index.columns] == ["tenant_id"]
    assert str(active_index.dialect_options["postgresql"]["where"]) == "ativa = true"


def test_http_rejects_invalid_money_and_whitespace_name():
    async def scenario():
        repository = FakePolicyRepository()
        async with await client_for(repository) as client:
            invalid_name = await client.post(
                "/policies", json={**policy_body(), "nome": "   "}
            )
            assert invalid_name.status_code == 422

            policy = (await client.post("/policies", json=policy_body())).json()
            for invalid_value in ("0", "-1.00", "10.999"):
                response = await client.post(
                    f"/policies/{policy['id']}/rules",
                    json={
                        "category_id": str(CATEGORY),
                        "tipo": "limite_por_despesa",
                        "valor": invalid_value,
                        "unidade": "BRL",
                    },
                )
                assert response.status_code == 422

    asyncio.run(scenario())


def test_patch_rejects_empty_body_and_explicit_null():
    async def scenario():
        repository = FakePolicyRepository()
        async with await client_for(repository) as client:
            policy = (await client.post("/policies", json=policy_body())).json()
            empty = await client.patch(f"/policies/{policy['id']}", json={})
            null_name = await client.patch(
                f"/policies/{policy['id']}", json={"nome": None}
            )
        assert empty.status_code == 422
        assert null_name.status_code == 422

    asyncio.run(scenario())


def test_admin_without_valid_tenant_is_rejected():
    async def scenario():
        repository = FakePolicyRepository()
        async with await client_for(repository, tenant_id=None) as client:
            response = await client.get("/policies")
        assert response.status_code == 401
        assert response.json()["detail"] == "Identidade autenticada sem tenant válido"

    asyncio.run(scenario())
