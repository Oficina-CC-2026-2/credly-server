# Define as entidades de Despesa e Nota Fiscal (Receipt).
from dataclasses import dataclass
from datetime import date
from typing import Optional, List

@dataclass
class Expense:
    id: Optional[str]
    tenant_id: str
    trip_id: str
    category_id: str
    amount: float
    expense_date: date
    status: str = "registrada"
    policy_status: str = "conforme"  # "conforme", "alerta", "violacao"
    policy_reasons: Optional[List[str]] = None

@dataclass
class Receipt:
    id: Optional[str]
    tenant_id: str
    expense_id: str
    object_key: str
    ocr_status: str = "pendente"  # Pronta para o OCR da Sprint 5
    mongo_ref_id: Optional[str] = None