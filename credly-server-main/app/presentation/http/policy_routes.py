# Define as rotas do FastAPI para cadastro de regras pelo Admin e avaliação das políticas de despesas.
from fastapi import APIRouter, Depends, HTTPException, status
from app.presentation.http.policy_schemas import (
    CreatePolicyRuleRequest, ValidateExpenseRequest, ValidateExpenseResponse
)
from app.domain.entities.policy import PolicyRule, PolicyRuleType, PolicyEngine

router = APIRouter(prefix="/policies", tags=["Policies"])

# Mock da autenticação do Admin
def get_mock_admin():
    class MockAdmin:
        id = "admin_123"
        tenant_id = "tenant_abc"
        role = "admin"
    return MockAdmin()

@router.post("/rules", status_code=status.HTTP_201_CREATED)
def create_policy_rule(
    payload: CreatePolicyRuleRequest,
    current_user = Depends(get_mock_admin)
):
    """Admin cadastra regras de política por categoria (ex: nota fiscal obrigatória acima de R$ X ou categoria bloqueada)."""
    return {
        "message": "Regra de política criada com sucesso!",
        "tenant_id": current_user.tenant_id,
        "category_id": payload.category_id,
        "rule_type": payload.rule_type,
        "threshold_amount": payload.threshold_amount
    }

@router.post("/validate", response_model=ValidateExpenseResponse)
def validate_expense_policy(
    payload: ValidateExpenseRequest,
    current_user = Depends(get_mock_admin)
):
    """Avalia se uma despesa possui violação com base nas regras cadastradas."""
    
    # Mock de regras cadastradas no tenant para demonstração/testes
    mock_rules = [
        PolicyRule(
            id="rule_1",
            tenant_id=current_user.tenant_id,
            category_id="cat_alimentacao",
            rule_type=PolicyRuleType.RECEIPT_REQUIRED_ABOVE_AMOUNT,
            threshold_amount=50.0  # Exige nota acima de R$ 50,00
        ),
        PolicyRule(
            id="rule_2",
            tenant_id=current_user.tenant_id,
            category_id="cat_bebidas_alcoolicas",
            rule_type=PolicyRuleType.NON_REFUNDABLE_CATEGORY  # Categoria bloqueada
        )
    ]

    violations = PolicyEngine.evaluate_expense(
        expense_amount=payload.amount,
        category_id=payload.category_id,
        has_receipt=payload.has_receipt,
        rules=mock_rules
    )

    return {
        "is_valid": len(violations) == 0,
        "violations": violations
    }