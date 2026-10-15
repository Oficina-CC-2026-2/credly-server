# Endpoint POST /trips/{id}/expenses que valida regras de viagem aberta, dispara o motor de políticas e cria o registro com ocr_status = "pendente".
import uuid
from fastapi import APIRouter, Depends, HTTPException, status
from app.presentation.schemas.expense_schemas import CreateExpenseRequest, ExpenseResponse
from app.domain.entities.policy import PolicyEngine, PolicyRule, PolicyRuleType

router = APIRouter(prefix="/trips", tags=["Expenses (S4-04)"])

def get_mock_user():
    class MockUser:
        id = "usr_colaborador_123"
        tenant_id = "tenant_abc"
        role = "user"
    return MockUser()

@router.post("/{trip_id}/expenses", response_model=ExpenseResponse, status_code=status.HTTP_201_CREATED)
def register_expense(
    trip_id: str,
    payload: CreateExpenseRequest,
    current_user = Depends(get_mock_user)
):
    """S4-04: Cadastra despesa em viagem aberta, avalia política e salva nota com ocr_status='pendente'."""
    
    # Mock de verificação de viagem (Na integração real: buscar do banco de dados)
    mock_trip = {
        "id": trip_id,
        "user_id": current_user.id,
        "status": "aberta",
        "start_date": payload.expense_date  # Validação de data
    }

    # 1. Regra: Só aceita despesa em viagem aberta
    if mock_trip["status"] != "aberta":
        raise HTTPException(status_code=400, detail="Não é possível adicionar despesas a uma viagem encerrada.")

    # 2. Regra: Pertence ao próprio colaborador
    if mock_trip["user_id"] != current_user.id:
        raise HTTPException(status_code=403, detail="Você só pode cadastrar despesas em suas próprias viagens.")

    # 3. Avaliação da Política (S3-12)
    rules = [
        PolicyRule(
            id="r1",
            tenant_id=current_user.tenant_id,
            category_id="alimentacao",
            rule_type=PolicyRuleType.RECEIPT_REQUIRED_ABOVE_AMOUNT,
            threshold_amount=50.0
        )
    ]

    violations = PolicyEngine.evaluate_expense(
        expense_amount=payload.amount,
        category_id=payload.category_id,
        has_receipt=payload.has_receipt,
        rules=rules
    )

    # Determina o status da política
    if not violations:
        policy_status = "conforme"
        policy_reasons = []
    else:
        policy_status = "violacao"
        policy_reasons = [v["message"] for v in violations]

    expense_id = f"exp_{uuid.uuid4().hex[:8]}"

    return {
        "id": expense_id,
        "trip_id": trip_id,
        "category_id": payload.category_id,
        "amount": payload.amount,
        "expense_date": payload.expense_date,
        "policy_status": policy_status,
        "policy_reasons": policy_reasons,
        "ocr_status": "pendente"  # Salvo para OCR da Sprint 5
    }