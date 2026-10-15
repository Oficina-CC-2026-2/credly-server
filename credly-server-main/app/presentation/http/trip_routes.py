# Endpoints /trips (POST, GET, GET /{id}).
from fastapi import APIRouter, Depends, HTTPException, status
from typing import List
from datetime import date
from app.presentation.schemas.trip_schemas import CreateTripRequest, TripResponse

router = APIRouter(prefix="/trips", tags=["Trips (S4-02)"])

# Mock de autenticação de usuário
def get_mock_user():
    class MockUser:
        id = "usr_colaborador_123"
        tenant_id = "tenant_abc"
        role = "user"
    return MockUser()

@router.post("", response_model=TripResponse, status_code=status.HTTP_201_CREATED)
def create_trip(payload: CreateTripRequest, current_user = Depends(get_mock_user)):
    """S4-02: Cria uma nova viagem aberta."""
    return {
        "id": "trip_001",
        "tenant_id": current_user.tenant_id,
        "user_id": current_user.id,
        "origin_city": payload.origin_city,
        "start_date": payload.start_date,
        "end_date": None,
        "status": "aberta"
    }

@router.get("", response_model=List[TripResponse])
def list_trips(current_user = Depends(get_mock_user)):
    """S4-02: Lista viagens do colaborador (ou do tenant se for Admin)."""
    return [{
        "id": "trip_001",
        "tenant_id": current_user.tenant_id,
        "user_id": current_user.id,
        "origin_city": "São Paulo",
        "start_date": date.today(),
        "end_date": None,
        "status": "aberta"
    }]

@router.get("/{trip_id}", response_model=TripResponse)
def get_trip_details(trip_id: str, current_user = Depends(get_mock_user)):
    """S4-02: Busca detalhes da viagem com total parcial por categoria."""
    return {
        "id": trip_id,
        "tenant_id": current_user.tenant_id,
        "user_id": current_user.id,
        "origin_city": "São Paulo",
        "start_date": date.today(),
        "end_date": None,
        "status": "aberta",
        "totals_by_category": {"alimentacao": 85.50, "transporte": 42.00},
        "total_general": 127.50
    }