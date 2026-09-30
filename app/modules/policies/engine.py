"""Pure reimbursement policy evaluation engine (S3-12 mock)."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import Enum
from uuid import UUID


class EvaluationStatus(str, Enum):
    conforme = "conforme"
    alerta = "alerta"
    violacao = "violacao"


class RuleType(str, Enum):
    limite_por_despesa = "limite_por_despesa"
    limite_por_dia = "limite_por_dia"
    teto_por_viagem = "teto_por_viagem"
    comprovante_obrigatorio = "comprovante_obrigatorio"
    categoria_nao_reembolsavel = "categoria_nao_reembolsavel"


@dataclass(frozen=True)
class ExpenseInput:
    category_id: UUID
    category_name: str
    amount: Decimal
    expense_date: date
    has_receipt: bool


@dataclass(frozen=True)
class RuleInput:
    """Validated rule consumed by the side-effect-free policy engine."""

    category_id: UUID
    tipo: RuleType
    valor: Decimal | None = None

    def __post_init__(self) -> None:
        if self.tipo == RuleType.categoria_nao_reembolsavel:
            if self.valor is not None:
                raise ValueError("categoria não reembolsável não aceita valor")
        elif self.valor is None or self.valor <= 0:
            raise ValueError("esta regra exige um valor positivo")


@dataclass(frozen=True)
class PolicyInput:
    rules: tuple[RuleInput, ...]


@dataclass(frozen=True)
class EvaluationResult:
    status: EvaluationStatus
    reasons: tuple[str, ...]


def _brl(value: Decimal) -> str:
    rendered = f"{value:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    return f"R$ {rendered}"


def evaluate(
    expense: ExpenseInput,
    trip_expenses: tuple[ExpenseInput, ...] | list[ExpenseInput],
    policy: PolicyInput,
) -> EvaluationResult:
    """Evaluate without mutating the expense, trip expenses, or policy."""
    reasons: list[str] = []
    violation = False
    category_rules = [r for r in policy.rules if r.category_id == expense.category_id]
    same_category = [e for e in trip_expenses if e.category_id == expense.category_id]

    for rule in category_rules:
        if rule.tipo == RuleType.categoria_nao_reembolsavel:
            violation = True
            reasons.append(f"{expense.category_name}: categoria não reembolsável")
            continue

        if rule.valor is None:
            continue

        if rule.tipo == RuleType.comprovante_obrigatorio:
            if expense.amount > rule.valor and not expense.has_receipt:
                violation = True
                reasons.append(
                    f"{expense.category_name}: comprovante obrigatório acima de {_brl(rule.valor)}"
                )
        elif rule.tipo == RuleType.limite_por_despesa and expense.amount > rule.valor:
            reasons.append(
                f"{expense.category_name}: {_brl(expense.amount)} acima do limite de {_brl(rule.valor)}"
            )
        elif rule.tipo == RuleType.limite_por_dia:
            daily_total = expense.amount + sum(
                (e.amount for e in same_category if e.expense_date == expense.expense_date),
                Decimal("0"),
            )
            if daily_total > rule.valor:
                reasons.append(
                    f"{expense.category_name}: total diário de {_brl(daily_total)} acima do limite de {_brl(rule.valor)}"
                )
        elif rule.tipo == RuleType.teto_por_viagem:
            trip_total = expense.amount + sum(
                (e.amount for e in same_category), Decimal("0")
            )
            if trip_total > rule.valor:
                reasons.append(
                    f"{expense.category_name}: total da viagem de {_brl(trip_total)} acima do teto de {_brl(rule.valor)}"
                )

    if violation:
        status = EvaluationStatus.violacao
    elif reasons:
        status = EvaluationStatus.alerta
    else:
        status = EvaluationStatus.conforme
    return EvaluationResult(status=status, reasons=tuple(reasons))
