from datetime import date
from decimal import Decimal
from uuid import UUID

from app.modules.policies.engine import (
    EvaluationStatus,
    ExpenseInput,
    PolicyInput,
    RuleInput,
    RuleType,
    evaluate,
)

category = UUID("30000000-0000-0000-0000-000000000001")

expense = ExpenseInput(
    category_id=category,
    category_name="Alimentação",
    amount=Decimal("80.00"),
    expense_date=date.today(),
    has_receipt=False,
)

policy = PolicyInput(
    rules=(
        RuleInput(
            category_id=category,
            tipo=RuleType.categoria_nao_reembolsavel
        ),
    )
)

result = evaluate(expense, [], policy)

print("Status:", result.status.value)
print("Motivos:", result.reasons)

assert result.status == EvaluationStatus.violacao