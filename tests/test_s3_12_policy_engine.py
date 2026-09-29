from datetime import date
from decimal import Decimal
from uuid import uuid4

from app.modules.policies.engine import (
    EvaluationStatus,
    ExpenseInput,
    PolicyInput,
    RuleInput,
    RuleType,
    evaluate,
)

CATEGORY = uuid4()
OTHER_CATEGORY = uuid4()
TODAY = date(2026, 10, 1)


def expense(amount, *, category=CATEGORY, day=TODAY, receipt=True):
    return ExpenseInput(
        category_id=category,
        category_name="Alimentação",
        amount=Decimal(amount),
        expense_date=day,
        has_receipt=receipt,
    )


def policy(*rules):
    return PolicyInput(tuple(rules))


def rule(kind, value=None, category=CATEGORY):
    return RuleInput(category, kind, Decimal(value) if value is not None else None)


def test_exact_limit_and_category_without_rule_are_compliant():
    exact = evaluate(
        expense("80.00"), [], policy(rule(RuleType.limite_por_despesa, "80.00"))
    )
    no_rule = evaluate(expense("999.00"), [], policy())
    assert exact == no_rule
    assert exact.status == EvaluationStatus.conforme
    assert exact.reasons == ()


def test_expense_limit_returns_readable_brl_reason():
    result = evaluate(
        expense("120.00"), [], policy(rule(RuleType.limite_por_despesa, "80.00"))
    )
    assert result.status == EvaluationStatus.alerta
    assert result.reasons == (
        "Alimentação: R$ 120,00 acima do limite de R$ 80,00",
    )


def test_daily_limit_sums_only_same_category_and_date():
    others = [
        expense("40.00"),
        expense("999.00", category=OTHER_CATEGORY),
        expense("999.00", day=date(2026, 9, 30)),
    ]
    result = evaluate(
        expense("70.00"), others, policy(rule(RuleType.limite_por_dia, "100.00"))
    )
    assert result.status == EvaluationStatus.alerta
    assert "total diário de R$ 110,00" in result.reasons[0]


def test_trip_limit_sums_other_expenses_from_same_category():
    result = evaluate(
        expense("100.00"),
        [expense("250.00"), expense("500.00", category=OTHER_CATEGORY)],
        policy(rule(RuleType.teto_por_viagem, "300.00")),
    )
    assert result.status == EvaluationStatus.alerta
    assert "total da viagem de R$ 350,00" in result.reasons[0]


def test_receipt_is_required_only_above_threshold():
    configured = policy(rule(RuleType.comprovante_obrigatorio, "50.00"))
    assert evaluate(expense("50.00", receipt=False), [], configured).status == EvaluationStatus.conforme
    result = evaluate(expense("50.01", receipt=False), [], configured)
    assert result.status == EvaluationStatus.violacao
    assert result.reasons == (
        "Alimentação: comprovante obrigatório acima de R$ 50,00",
    )


def test_non_reimbursable_category_is_always_violation_and_wins_over_alert():
    result = evaluate(
        expense("120.00"),
        [],
        policy(
            rule(RuleType.limite_por_despesa, "80.00"),
            rule(RuleType.categoria_nao_reembolsavel),
        ),
    )
    assert result.status == EvaluationStatus.violacao
    assert len(result.reasons) == 2


def test_evaluate_has_no_side_effects():
    current = expense("10.00")
    others = [expense("20.00")]
    configured = policy(rule(RuleType.teto_por_viagem, "100.00"))
    before = (current, tuple(others), configured)
    evaluate(current, others, configured)
    assert (current, tuple(others), configured) == before
