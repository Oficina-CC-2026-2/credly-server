"""Pure reimbursement policy evaluation engine."""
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
    # Identificador persistido da regra; só informativo (o simulador devolve nas regras aplicadas).
    id: UUID | None = None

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


RULE_APPROVED = "Aprovada"
RULE_WARNING = "Alerta"
RULE_VIOLATED = "Violada"


@dataclass(frozen=True)
class AppliedRule:
    """Resultado de uma regra da categoria da despesa (explica o status do simulador)."""

    rule: RuleInput
    label: str
    outcome: str  # RULE_APPROVED | RULE_WARNING | RULE_VIOLATED
    reason: str | None = None


# Trecho do motivo da regra "comprovante obrigatório": quem precisa saber se a falta do comprovante
# foi uma violação de política (o antifraude) reconhece o motivo por ele, sem repetir o texto.
RECEIPT_REQUIRED_REASON = "comprovante obrigatório acima de"


def receipt_required_in(reasons: list[str] | None) -> bool:
    """Os motivos da avaliação de política incluem a violação "comprovante obrigatório"."""
    return any(RECEIPT_REQUIRED_REASON in reason for reason in reasons or [])


def _brl(value: Decimal) -> str:
    rendered = f"{value:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    return f"R$ {rendered}"


def _rule_label(rule: RuleInput, expense: ExpenseInput) -> str:
    name = expense.category_name
    if rule.tipo == RuleType.categoria_nao_reembolsavel:
        return f"{name}: categoria não reembolsável"
    if rule.tipo == RuleType.comprovante_obrigatorio:
        return f"{name}: {RECEIPT_REQUIRED_REASON} {_brl(rule.valor)}"
    if rule.tipo == RuleType.limite_por_despesa:
        return f"{name}: limite por despesa de {_brl(rule.valor)}"
    if rule.tipo == RuleType.limite_por_dia:
        return f"{name}: limite diário de {_brl(rule.valor)}"
    return f"{name}: teto por viagem de {_brl(rule.valor)}"


def _check_rule(
    rule: RuleInput,
    expense: ExpenseInput,
    trip_expenses: tuple[ExpenseInput, ...] | list[ExpenseInput],
    same_category: list[ExpenseInput],
) -> tuple[str | None, bool] | None:
    """Devolve (motivo, é violação) da regra; ``None`` quando a regra não é avaliável."""
    if rule.tipo == RuleType.categoria_nao_reembolsavel:
        return f"{expense.category_name}: categoria não reembolsável", True

    if rule.valor is None:
        return None

    if rule.tipo == RuleType.comprovante_obrigatorio:
        if expense.amount > rule.valor and not expense.has_receipt:
            return (
                f"{expense.category_name}: {RECEIPT_REQUIRED_REASON} {_brl(rule.valor)}",
                True,
            )
    elif rule.tipo == RuleType.limite_por_despesa:
        if expense.amount > rule.valor:
            return (
                f"{expense.category_name}: {_brl(expense.amount)} acima do limite de {_brl(rule.valor)}",
                False,
            )
    elif rule.tipo == RuleType.limite_por_dia:
        daily_total = expense.amount + sum(
            (e.amount for e in same_category if e.expense_date == expense.expense_date),
            Decimal("0"),
        )
        if daily_total > rule.valor:
            return (
                f"{expense.category_name}: total diário de {_brl(daily_total)} acima do limite de {_brl(rule.valor)}",
                False,
            )
    elif rule.tipo == RuleType.teto_por_viagem:
        trip_total = expense.amount + sum((e.amount for e in trip_expenses), Decimal("0"))
        if trip_total > rule.valor:
            return (
                f"{expense.category_name}: total da viagem de {_brl(trip_total)} acima do teto de {_brl(rule.valor)}",
                False,
            )
    return None, False


def evaluate_with_rules(
    expense: ExpenseInput,
    trip_expenses: tuple[ExpenseInput, ...] | list[ExpenseInput],
    policy: PolicyInput,
) -> tuple[EvaluationResult, tuple[AppliedRule, ...]]:
    """Avalia a despesa e devolve, junto do resultado, o desfecho de cada regra da categoria."""
    reasons: list[str] = []
    violation = False
    applied: list[AppliedRule] = []
    category_rules = [r for r in policy.rules if r.category_id == expense.category_id]
    same_category = [e for e in trip_expenses if e.category_id == expense.category_id]

    for rule in category_rules:
        checked = _check_rule(rule, expense, trip_expenses, same_category)
        if checked is None:
            continue
        reason, is_violation = checked
        if reason is not None:
            reasons.append(reason)
        violation = violation or is_violation
        outcome = RULE_VIOLATED if is_violation else RULE_WARNING if reason else RULE_APPROVED
        applied.append(AppliedRule(rule, _rule_label(rule, expense), outcome, reason))

    if violation:
        status = EvaluationStatus.violacao
    elif reasons:
        status = EvaluationStatus.alerta
    else:
        status = EvaluationStatus.conforme
    return EvaluationResult(status=status, reasons=tuple(reasons)), tuple(applied)


def evaluate(
    expense: ExpenseInput,
    trip_expenses: tuple[ExpenseInput, ...] | list[ExpenseInput],
    policy: PolicyInput,
) -> EvaluationResult:
    """Evaluate without mutating the expense, trip expenses, or policy."""
    return evaluate_with_rules(expense, trip_expenses, policy)[0]
