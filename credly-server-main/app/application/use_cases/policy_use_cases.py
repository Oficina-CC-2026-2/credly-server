# Caso de uso que executa a validação e permite ao Admin cadastrar as regras por categoria.
from typing import List, Dict, Any
from app.domain.entities.policy import PolicyRule, PolicyRuleType, PolicyEngine

class EvaluateExpensePolicyUseCase:
    def __init__(self, policy_repository):
        self.policy_repo = policy_repository

    def execute(
        self,
        tenant_id: str,
        category_id: str,
        amount: float,
        has_receipt: bool
    ) -> Dict[str, Any]:
        # Busca apenas as regras ativas do tenant atual (Isolamento garantido)
        rules = self.policy_repo.get_rules_by_tenant(tenant_id)
        
        violations = PolicyEngine.evaluate_expense(
            expense_amount=amount,
            category_id=category_id,
            has_receipt=has_receipt,
            rules=rules
        )

        return {
            "is_valid": len(violations) == 0,
            "violations": violations
        }

class CreatePolicyRuleUseCase:
    def __init__(self, policy_repository):
        self.policy_repo = policy_repository

    def execute(
        self,
        current_user,
        category_id: str,
        rule_type: PolicyRuleType,
        threshold_amount: float = None
    ) -> PolicyRule:
        if current_user.role not in ["admin", "super_admin"]:
            raise PermissionError("Apenas administradores podem criar regras de políticas.")

        rule = PolicyRule(
            id="rule_" + str(category_id),
            tenant_id=current_user.tenant_id,
            category_id=category_id,
            rule_type=rule_type,
            threshold_amount=threshold_amount
        )
        return self.policy_repo.save(rule)