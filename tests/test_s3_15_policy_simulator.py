import asyncio
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from app.db.postgres.models import PolicyRuleType
from app.domain.auth import AuthenticatedUser
from app.main import create_app
from app.modules.policies.engine import EvaluationStatus, ExpenseInput
from app.modules.policies.service import PolicyVersionService
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.policies import (
    get_policy_audit_collection_dep,
    get_policy_repository,
)


TENANT_A = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
TENANT_B = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
FOOD = UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")
ALCOHOL = UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")
TODAY = date(2026, 10, 5)


class ReadOnlyPolicyRepository:
    """Fake que falha em qualquer escrita: o simulador não pode gravar nada."""

    def __init__(self):
        self.policies = {}
        self.categories = {(FOOD, TENANT_A): "Alimentação"}
        self.writes = []

    def add_policy(self, tenant_id, rules):
        policy = SimpleNamespace(
            id=uuid4(),
            tenant_id=tenant_id,
            nome="Política nacional",
            versao=1,
            vigente_desde=date(2026, 1, 1),
            ativa=True,
            rules=[
                SimpleNamespace(category_id=category, tipo=tipo, valor=valor)
                for category, tipo, valor in rules
            ],
        )
        self.policies[policy.id] = policy
        return policy

    async def get_policy(self, policy_id, tenant_id):
        policy = self.policies.get(policy_id)
        if policy is None or policy.tenant_id != tenant_id:
            raise HTTPException(404, "Política não encontrada")
        return policy

    async def get_effective_policy(self, tenant_id, expense_date):
        for policy in self.policies.values():
            if policy.tenant_id == tenant_id and policy.vigente_desde <= expense_date:
                return policy
        raise HTTPException(404, "Política não encontrada")

    async def get_category_name(self, category_id, tenant_id):
        return self.categories.get((category_id, tenant_id))

    def __getattr__(self, name):
        if name.startswith(("create_", "update_", "delete_")):
            async def write(*args, **kwargs):
                self.writes.append(name)
                raise AssertionError(f"simulação chamou escrita: {name}")

            return write
        raise AttributeError(name)


class FakeAuditCollection:
    def __init__(self):
        self.records = []

    async def record(self, **kwargs):
        self.records.append(kwargs)
        return kwargs

    async def find_by_tenant(self, tenant_id, policy_id=None):
        return []


def standard_policy(repository, tenant_id=TENANT_A):
    return repository.add_policy(
        tenant_id,
        [
            (FOOD, PolicyRuleType.limite_por_despesa, Decimal("80.00")),
            (FOOD, PolicyRuleType.comprovante_obrigatorio, Decimal("50.00")),
            (ALCOHOL, PolicyRuleType.categoria_nao_reembolsavel, None),
        ],
    )


async def client_for(repository, audit, *, role="admin", tenant_id=TENANT_A):
    async def current_user():
        return AuthenticatedUser(id=uuid4(), tenant_id=tenant_id, role=role)

    async def repository_override():
        return repository

    app = create_app()
    app.dependency_overrides[get_current_user] = current_user
    app.dependency_overrides[get_policy_repository] = repository_override
    app.dependency_overrides[get_policy_audit_collection_dep] = lambda: audit
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def body(category=FOOD, amount="80.00", receipt=True, **extra):
    return {
        "category_id": str(category),
        "amount": amount,
        "expense_date": TODAY.isoformat(),
        "has_receipt": receipt,
        **extra,
    }


def simulate(repository, audit, policy_id, payload, **client_kwargs):
    async def scenario():
        async with await client_for(repository, audit, **client_kwargs) as client:
            return await client.post(f"/policies/{policy_id}/simulate", json=payload)

    return asyncio.run(scenario())


def test_simulation_returns_same_result_as_evaluation_service():
    """Critério de aceite: mesmo resultado do serviço de avaliação (S3-12)."""
    repository, audit = ReadOnlyPolicyRepository(), FakeAuditCollection()
    policy = standard_policy(repository)
    cases = [
        (FOOD, "80.00", True),
        (FOOD, "120.00", True),
        (FOOD, "60.00", False),
        (ALCOHOL, "10.00", True),
    ]
    for category, amount, receipt in cases:
        response = simulate(
            repository, audit, policy.id, body(category, amount, receipt)
        )
        assert response.status_code == 200, response.text

        expense = ExpenseInput(
            category_id=category,
            category_name=repository.categories.get((category, TENANT_A), "Categoria"),
            amount=Decimal(amount),
            expense_date=TODAY,
            has_receipt=receipt,
        )
        expected = asyncio.run(
            PolicyVersionService(repository).evaluate_expense(TENANT_A, expense, [])
        )
        assert response.json()["status"] == expected.status.value
        assert response.json()["reasons"] == list(expected.reasons)


def test_simulation_covers_compliant_alert_and_violation():
    repository, audit = ReadOnlyPolicyRepository(), FakeAuditCollection()
    policy = standard_policy(repository)

    exact = simulate(repository, audit, policy.id, body(amount="80.00")).json()
    assert exact["status"] == EvaluationStatus.conforme
    assert exact["reasons"] == [] and exact["persisted"] is False

    alert = simulate(repository, audit, policy.id, body(amount="120.00")).json()
    assert alert["status"] == EvaluationStatus.alerta
    assert alert["reasons"] == ["Alimentação: R$ 120,00 acima do limite de R$ 80,00"]
    assert alert["warnings"] == alert["reasons"] and alert["violations"] == []

    no_receipt = simulate(
        repository, audit, policy.id, body(amount="60.00", receipt=False)
    ).json()
    assert no_receipt["status"] == EvaluationStatus.violacao
    assert no_receipt["violations"] == [
        "Alimentação: comprovante obrigatório acima de R$ 50,00"
    ]

    blocked = simulate(repository, audit, policy.id, body(ALCOHOL, "10.00")).json()
    assert blocked["status"] == EvaluationStatus.violacao
    assert blocked["reasons"] == ["Categoria: categoria não reembolsável"]


def test_category_name_comes_from_tenant_categories_not_description():
    repository, audit = ReadOnlyPolicyRepository(), FakeAuditCollection()
    policy = standard_policy(repository)
    result = simulate(
        repository,
        audit,
        policy.id,
        body(amount="120.00", description="Almoço com cliente"),
    ).json()
    assert result["reasons"][0].startswith("Alimentação:")


def test_simulation_does_not_persist_or_audit_anything():
    repository, audit = ReadOnlyPolicyRepository(), FakeAuditCollection()
    policy = standard_policy(repository)
    rules_before = list(policy.rules)

    response = simulate(repository, audit, policy.id, body(amount="120.00"))

    assert response.status_code == 200
    assert repository.writes == []
    assert audit.records == []
    assert policy.rules == rules_before


def test_admin_from_other_tenant_gets_404():
    repository, audit = ReadOnlyPolicyRepository(), FakeAuditCollection()
    policy = standard_policy(repository, tenant_id=TENANT_A)
    response = simulate(repository, audit, policy.id, body(), tenant_id=TENANT_B)
    assert response.status_code == 404


def test_only_admin_can_simulate():
    repository, audit = ReadOnlyPolicyRepository(), FakeAuditCollection()
    policy = standard_policy(repository)
    for role in ("colaborador", "financeiro"):
        response = simulate(repository, audit, policy.id, body(), role=role)
        assert response.status_code == 403


def test_invalid_payload_is_rejected():
    repository, audit = ReadOnlyPolicyRepository(), FakeAuditCollection()
    policy = standard_policy(repository)
    for payload in (
        body(amount="0"),
        body(amount="-5.00"),
        body(amount="10.001"),
        body(tenant_id=str(TENANT_B)),
    ):
        response = simulate(repository, audit, policy.id, payload)
        assert response.status_code == 422, payload
