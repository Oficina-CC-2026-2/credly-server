# Schemas Pydantic para registrar despesas.
from pydantic import BaseModel, Field
from datetime import date
from typing import Optional, List

class CreateExpenseRequest(BaseModel):
    category_id: str
    amount: float = Field(..., gt=0, description="Valor digitado da despesa")
    expense_date: date
    object_key: str = Field(..., description="Chave da foto enviada ao S3/Object Storage")
    has_receipt: bool = True

class ExpenseResponse(BaseModel):
    id: str
    trip_id: str
    category_id: str
    amount: float
    expense_date: date
    policy_status: str
    policy_reasons: List[str]
    ocr_status: str