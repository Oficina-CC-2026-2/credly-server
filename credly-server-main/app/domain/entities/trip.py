# Define a entidade pura da Viagem no domínio.
from dataclasses import dataclass, field
from datetime import date
from typing import Optional, List, Dict

@dataclass
class Trip:
    id: Optional[str]
    tenant_id: str
    user_id: str
    origin_city: str
    start_date: date
    end_date: Optional[date] = None
    status: str = "aberta"  # "aberta" ou "encerrada"
    expenses: List[Dict] = field(default_factory=list)