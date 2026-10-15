# Regras de negócio para criar, listar e buscar os detalhes de uma viagem com totais por categoria.
import uuid
from datetime import date
from typing import List, Dict, Any

class CreateTripUseCase:
    def __init__(self, trip_repository):
        self.trip_repo = trip_repository

    def execute(self, current_user, origin_city: str, start_date: date):
        trip = {
            "id": str(uuid.uuid4()),
            "tenant_id": current_user.tenant_id,
            "user_id": current_user.id,
            "origin_city": origin_city,
            "start_date": start_date,
            "end_date": None,
            "status": "aberta"
        }
        return self.trip_repo.save(trip)

class ListTripsUseCase:
    def __init__(self, trip_repository):
        self.trip_repo = trip_repository

    def execute(self, current_user) -> List[Dict]:
        # Se for admin, lista as viagens do tenant inteiro. Se for colaborador/user, apenas as suas.
        if current_user.role in ["admin", "super_admin"]:
            return self.trip_repo.get_all_by_tenant(current_user.tenant_id)
        return self.trip_repo.get_all_by_user(current_user.id, current_user.tenant_id)

class GetTripDetailsUseCase:
    def __init__(self, trip_repository):
        self.trip_repo = trip_repository

    def execute(self, current_user, trip_id: str) -> Dict[str, Any]:
        trip = self.trip_repo.get_by_id(trip_id)
        if not trip:
            raise ValueError("Viagem não encontrada.")
        
        # Teste de isolamento
        if current_user.role not in ["admin", "super_admin"] and trip["user_id"] != current_user.id:
            raise PermissionError("Acesso negado: esta viagem não pertence a você.")

        # Consolidação parcial por categoria
        totals_by_category: Dict[str, float] = {}
        total_general = 0.0

        for expense in trip.get("expenses", []):
            cat = expense.get("category_id", "outros")
            amt = float(expense.get("amount", 0.0))
            totals_by_category[cat] = totals_by_category.get(cat, 0.0) + amt
            total_general += amt

        trip["totals_by_category"] = totals_by_category
        trip["total_general"] = total_general
        return trip