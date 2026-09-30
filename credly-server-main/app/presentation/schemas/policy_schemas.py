# Schemas de validação de entrada (Pydantic) para criação de regras e teste de despesa.
from pydantic import BaseModel, Field
from typing import Optional, List
from app.domain.entities.policy import PolicyRuleType

class CreatePolicyRuleRequest(BaseModel):
    category_id: str
    rule_type: PolicyRuleType
    threshold_amount: Optional[float] = Field(None, description="Valor limite acima do qual a nota fiscal é exigida")

class ValidateExpenseRequest(BaseModel):
    category_id: str
    amount: float
    has_receipt: bool

class PolicyViolationResponse(BaseModel):
    rule_type: str
    message: str
    severity: str

class ValidateExpenseResponse(BaseModel):
    is_valid: bool
    violations: List[PolicyViolationResponse]