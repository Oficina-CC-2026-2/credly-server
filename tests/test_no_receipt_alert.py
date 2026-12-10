"""Despesa sem comprovante gera sinal para o aprovador (item 6 da rodada 2).

Antes: sem nota não havia leitura, logo nenhum alerta; a despesa seguia limpa para o lote e o
aprovador não via nada. Agora o bloco antifraude traz o motivo, e a decisão sobre o lote é:

- a política EXIGE a nota (regra ``comprovante_obrigatorio`` violada): ``comprovante_obrigatorio_ausente``,
  alerta bloqueante. Mesmo tratamento dos demais alertas de risco: tira a viagem do lote e a aprovação
  individual exige decidir a despesa (aprovar ou rejeitar);
- a política NÃO exige a nota para o valor: ``sem_comprovante``, alerta informativo. Aparece para o
  aprovador, mas não conta como risco nem tira a viagem do lote (a política permite o gasto).
"""
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.db.postgres.models import PolicyRule, PolicyRuleType, ReimbursementPolicy
from app.modules.expenses import antifraud
from app.modules.policies.engine import RECEIPT_REQUIRED_REASON, receipt_required_in
from app.presentation.http import trips as trips_module

from test_antifraud_regressions import (  # noqa: F401
    EXPENSE_DAY,
    FOOD,
    TENANT,
    batch_approve,
    codes,
    read_receipt,
    register,
    scenario,
    submit,
    trip_detail,
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def require_receipt_above(s, value: str) -> None:
    async with s.sessions.begin() as database:
        policy = await database.scalar(
            select(ReimbursementPolicy).where(ReimbursementPolicy.tenant_id == TENANT)
        )
        database.add(PolicyRule(
            id=uuid4(), policy_id=policy.id, category_id=FOOD,
            tipo=PolicyRuleType.comprovante_obrigatorio, valor=Decimal(value), unidade="BRL",
        ))


async def without_receipt(s, amount: str, *, trip="main", day=None):
    return await s.client.post(
        f"/trips/{s.trips[trip]}/expenses",
        json={"category_id": str(FOOD), "amount": amount,
              "expense_date": (day or EXPENSE_DAY).isoformat()},
    )


async def admin_view(s, trip="main"):
    s.act_as("admin")
    return await trip_detail(s, trip)


def test_the_policy_reason_marker_is_shared_with_the_engine():
    assert receipt_required_in([f"Alimentação: {RECEIPT_REQUIRED_REASON} R$ 30,00"])
    assert not receipt_required_in(["Alimentação: R$ 90,00 acima do limite de R$ 80,00"])
    assert not receipt_required_in([]) and not receipt_required_in(None)


# ---------------------------------------------------------------------------------------------
# A política não exige a nota: informativo
# ---------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_expense_without_receipt_the_policy_does_not_require_is_informational(scenario):
    s = scenario
    created = await without_receipt(s, "20.00")
    assert created.status_code == 201, created.text
    assert created.json()["antifraud"] is None  # o colaborador não recebe o bloco antifraude

    detail = await admin_view(s)
    expense = detail["expenses"][0]
    assert codes(expense) == [antifraud.ALERT_NO_RECEIPT]
    alert = expense["antifraud"]["risk_alerts"][0]
    assert alert["severity"] == "informativo"
    assert "não exige" in alert["message"]
    assert alert["details"] == {"amount": "20.00"}
    # informa, mas não exige decisão
    assert expense["antifraud"]["requires_approver_review"] is False
    assert detail["antifraud"]["risk_alert_count"] == 0
    assert detail["antifraud"]["informational_alert_count"] == 1
    assert detail["antifraud"]["requires_approver_review"] is False


@pytest.mark.anyio
async def test_below_the_required_threshold_it_is_still_informational(scenario):
    s = scenario
    await require_receipt_above(s, "30.00")
    assert (await without_receipt(s, "20.00")).status_code == 201
    expense = (await admin_view(s))["expenses"][0]
    assert codes(expense) == [antifraud.ALERT_NO_RECEIPT]
    assert expense["policy_status"] == "conforme"


@pytest.mark.anyio
async def test_informational_alert_does_not_take_the_trip_out_of_the_batch(scenario):
    s = scenario
    assert (await without_receipt(s, "20.00")).status_code == 201
    await submit(s)

    s.act_as("admin")
    queue = (await s.client.get("/approvals/trips")).json()["items"][0]
    assert queue["compliant"] is True and queue["noncompliance_reason"] is None
    assert queue["antifraud"]["informational_alert_count"] == 1
    assert queue["antifraud"]["risk_alert_count"] == 0

    batch = await batch_approve(s, "main")
    assert [trip["id"] for trip in batch["approved"]] == [str(s.trips["main"])]
    assert batch["skipped"] == []


@pytest.mark.anyio
async def test_the_decision_audit_records_the_informational_alert_the_approver_saw(scenario):
    s = scenario
    created = await without_receipt(s, "20.00")
    expense_id = created.json()["id"]
    await submit(s)
    s.act_as("admin")
    approved = await s.client.post(f"/expenses/{expense_id}/approve")
    assert approved.status_code == 200, approved.text
    decision = next(log for log in s.audit.logs if log["resource_type"] == "expense")
    assert decision["antes"]["alertas_antifraude"] == [antifraud.ALERT_NO_RECEIPT]


# ---------------------------------------------------------------------------------------------
# A política exige a nota: bloqueante
# ---------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_required_and_missing_receipt_is_a_blocking_alert_for_the_approver(scenario):
    s = scenario
    await require_receipt_above(s, "30.00")
    created = await without_receipt(s, "50.00")
    assert created.status_code == 201, created.text
    assert created.json()["policy_status"] == "violacao"
    assert created.json()["antifraud"] is None

    detail = await admin_view(s)
    expense = detail["expenses"][0]
    assert codes(expense) == [antifraud.ALERT_RECEIPT_REQUIRED_MISSING]
    alert = expense["antifraud"]["risk_alerts"][0]
    assert alert["severity"] == "bloqueante"
    assert "exige comprovante" in alert["message"]
    assert expense["antifraud"]["requires_approver_review"] is True
    assert detail["antifraud"]["risk_alert_count"] == 1
    assert detail["antifraud"]["informational_alert_count"] == 0


@pytest.mark.anyio
async def test_required_and_missing_keeps_the_trip_out_of_the_batch_and_needs_an_explicit_decision(scenario):
    s = scenario
    await require_receipt_above(s, "30.00")
    expense_id = (await without_receipt(s, "50.00")).json()["id"]
    await submit(s)

    s.act_as("admin")
    queue = (await s.client.get("/approvals/trips")).json()["items"][0]
    assert queue["compliant"] is False
    assert queue["noncompliance_reason"] == trips_module.RISK_ALERT_REASON
    assert (await s.client.get("/approvals/trips?compliant_only=true")).json()["items"] == []

    batch = await batch_approve(s, "main")
    assert batch["approved"] == [] and batch["skipped"][0]["code"] == "nao_conforme"

    direct = await s.client.post(f"/trips/{s.trips['main']}/approve")
    assert direct.status_code == 409
    assert "decisão do gestor" in direct.json()["detail"]

    assert (await s.client.post(f"/expenses/{expense_id}/approve")).status_code == 200
    assert (await s.client.post(f"/trips/{s.trips['main']}/approve")).status_code == 200


@pytest.mark.anyio
async def test_python_and_sql_agree_on_which_trips_are_noncompliant(scenario):
    """A consulta SQL da fila (``compliant_only``) e a regra em Python dão o mesmo veredito."""
    s = scenario
    await require_receipt_above(s, "30.00")
    assert (await without_receipt(s, "50.00", trip="main")).status_code == 201     # exigida e ausente
    s.act_as("colab2")
    assert (await without_receipt(s, "20.00", trip="second")).status_code == 201   # não exigida
    await submit(s, "main")
    await submit(s, "second", as_user="colab2")

    s.act_as("admin")
    items = {item["id"]: item for item in (await s.client.get("/approvals/trips")).json()["items"]}
    assert items[str(s.trips["main"])]["compliant"] is False
    assert items[str(s.trips["second"])]["compliant"] is True
    only = (await s.client.get("/approvals/trips?compliant_only=true")).json()["items"]
    assert [item["id"] for item in only] == [str(s.trips["second"])]


# ---------------------------------------------------------------------------------------------
# Ciclo de vida: anexar a nota, editar o valor
# ---------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_attaching_the_receipt_removes_the_alert(scenario):
    s = scenario
    await require_receipt_above(s, "30.00")
    expense_id = (await without_receipt(s, "50.00")).json()["id"]
    assert codes((await admin_view(s))["expenses"][0]) == [antifraud.ALERT_RECEIPT_REQUIRED_MISSING]

    from receipt_ownership_support import owned_key

    s.act_as("colab")
    key = owned_key(s.app, s.current["user"])
    s.storage.contents[key] = b"nota-anexada-depois"
    attached = await s.client.patch(f"/expenses/{expense_id}", json={"object_key": key})
    assert attached.status_code == 200, attached.text

    expense = (await admin_view(s))["expenses"][0]
    assert antifraud.ALERT_RECEIPT_REQUIRED_MISSING not in codes(expense)
    assert antifraud.ALERT_NO_RECEIPT not in codes(expense)
    assert expense["policy_status"] == "conforme"


@pytest.mark.anyio
async def test_editing_the_amount_moves_the_alert_between_informational_and_blocking(scenario):
    s = scenario
    await require_receipt_above(s, "30.00")
    expense_id = (await without_receipt(s, "20.00")).json()["id"]
    assert codes((await admin_view(s))["expenses"][0]) == [antifraud.ALERT_NO_RECEIPT]

    s.act_as("colab")
    assert (await s.client.patch(f"/expenses/{expense_id}", json={"amount": "50.00"})).status_code == 200
    assert codes((await admin_view(s))["expenses"][0]) == [antifraud.ALERT_RECEIPT_REQUIRED_MISSING]

    s.act_as("colab")
    assert (await s.client.patch(f"/expenses/{expense_id}", json={"amount": "25.00"})).status_code == 200
    assert codes((await admin_view(s))["expenses"][0]) == [antifraud.ALERT_NO_RECEIPT]


@pytest.mark.anyio
async def test_expense_with_receipt_never_gets_the_missing_receipt_alert(scenario):
    s = scenario
    await require_receipt_above(s, "30.00")
    created = await register(s, content=b"nota-com-comprovante")
    await read_receipt(s, UUID(created.json()["id"]), amount="139.75", category=FOOD)
    expense = (await admin_view(s))["expenses"][0]
    assert codes(expense) == []


@pytest.mark.anyio
async def test_mixed_trip_only_the_blocking_expense_counts(scenario):
    s = scenario
    await require_receipt_above(s, "30.00")
    assert (await without_receipt(s, "20.00")).status_code == 201   # informativo
    assert (await without_receipt(s, "50.00")).status_code == 201   # bloqueante
    detail = await admin_view(s)
    assert detail["antifraud"]["risk_alert_count"] == 1
    assert detail["antifraud"]["informational_alert_count"] == 1
    assert detail["antifraud"]["expenses_to_review"] == 1


@pytest.mark.anyio
async def test_the_other_alerts_keep_their_severity_and_the_default_is_blocking(scenario):
    s = scenario
    created = await register(s, content=b"nota-divergente")
    await read_receipt(s, UUID(created.json()["id"]), amount="10.00", category=FOOD)
    alerts = (await admin_view(s))["expenses"][0]["antifraud"]["risk_alerts"]
    assert alerts and {alert["severity"] for alert in alerts} == {"bloqueante"}


def test_severity_is_declared_in_the_openapi_with_both_values():
    from app.main import create_app

    schemas = create_app().openapi()["components"]["schemas"]
    severity = schemas["RiskAlert"]["properties"]["severity"]
    assert severity["enum"] == ["bloqueante", "informativo"]
    assert "informational_alert_count" in schemas["TripAntifraudSummary"]["properties"]
