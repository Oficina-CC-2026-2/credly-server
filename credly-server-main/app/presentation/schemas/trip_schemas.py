# Schemas Pydantic para as rotas de viagem.
from pydantic import BaseModel
from datetime import date
from typing import Optional, List, Dict

class CreateTripRequest(BaseModel):
    origin_city: str
    start_date: date

class TripResponse(BaseModel):
    id: str
    tenant_id: str
    user_id: str
    origin_city: str
    start_date: date
    end_date: Optional[date] = None
    status: str
    totals_by_category: Optional[Dict[str, float]] = None
    total_general: Optional[float] = None