from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.db.postgres.models import Expense, PolicyRuleType
from app.presentation.http.policy_schemas import RuleCreate


def test_receipt_rule_requires_positive_value():
    valid = RuleCreate(
        category_id=uuid4(),
        tipo=PolicyRuleType.comprovante_obrigatorio,
        valor=Decimal("50.00"),
    )
    assert valid.valor == Decimal("50.00")
    with pytest.raises(ValidationError):
        RuleCreate(category_id=uuid4(), tipo=PolicyRuleType.comprovante_obrigatorio)


def test_non_reimbursable_rule_rejects_value():
    valid = RuleCreate(
        category_id=uuid4(), tipo=PolicyRuleType.categoria_nao_reembolsavel
    )
    assert valid.valor is None
    with pytest.raises(ValidationError):
        RuleCreate(
            category_id=uuid4(),
            tipo=PolicyRuleType.categoria_nao_reembolsavel,
            valor=Decimal("1.00"),
        )


def test_expense_mock_contains_policy_evaluation_fields():
    assert {"policy_status", "policy_reasons"} <= set(Expense.__table__.columns.keys())


def test_engine_rule_input_enforces_s3_11_invariants():
    from app.modules.policies.engine import RuleInput, RuleType

    category = uuid4()
    RuleInput(category, RuleType.comprovante_obrigatorio, Decimal("50.00"))
    RuleInput(category, RuleType.categoria_nao_reembolsavel)

    with pytest.raises(ValueError, match="valor positivo"):
        RuleInput(category, RuleType.comprovante_obrigatorio)
    with pytest.raises(ValueError, match="não aceita valor"):
        RuleInput(
            category,
            RuleType.categoria_nao_reembolsavel,
            Decimal("1.00"),
        )
