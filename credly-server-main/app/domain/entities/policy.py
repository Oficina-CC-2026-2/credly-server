# Adiciona os novos tipos de regra ao Enum e define a lógica de verificação de violação de políticas.
from enum import Enum
from dataclasses import dataclass
from typing import Optional, List, Dict, Any

class PolicyRuleType(str, Enum):
    RECEIPT_REQUIRED_ABOVE_AMOUNT = "receipt_required_above_amount"  # Exige NF acima de R$ X
    NON_REFUNDABLE_CATEGORY = "non_refundable_category"            # Categoria não reembolsável
    MAX_AMOUNT_LIMIT = "max_amount_limit"                          # Limite máximo de valor (existente)

@dataclass
class PolicyRule:
    id: str
    tenant_id: str
    category_id: str
    rule_type: PolicyRuleType
    threshold_amount: Optional[float] = None  # Valor limite (ex: R$ 50,00)
    is_active: bool = True

class PolicyEngine:
    """Motor responsável por avaliar se uma despesa viola alguma regra de política."""
    
    @staticmethod
    def evaluate_expense(
        expense_amount: float,
        category_id: str,
        has_receipt: bool,
        rules: List[PolicyRule]
    ) -> List[Dict[str, Any]]:
        violations = []

        for rule in rules:
            if not rule.is_active or rule.category_id != category_id:
                continue

            # Regra 1: Categoria não reembolsável gera violação automática
            if rule.rule_type == PolicyRuleType.NON_REFUNDABLE_CATEGORY:
                violations.append({
                    "rule_type": rule.rule_type.value,
                    "message": "Esta categoria não é reembolsável pela política da empresa.",
                    "severity": "blocking"
                })

            # Regra 2: Comprovante obrigatório acima de R$ X
            elif rule.rule_type == PolicyRuleType.RECEIPT_REQUIRED_ABOVE_AMOUNT:
                if rule.threshold_amount is not None and expense_amount > rule.threshold_amount:
                    if not has_receipt:
                        violations.append({
                            "rule_type": rule.rule_type.value,
                            "message": f"Comprovante/Nota Fiscal é obrigatório para valores acima de R$ {rule.threshold_amount:.2f}.",
                            "severity": "blocking"
                        })

        return violations