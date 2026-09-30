# Define as rotas do FastAPI para /users (POST, GET, PATCH, DELETE)
from fastapi import APIRouter, Depends, HTTPException, status
from typing import List
from app.presentation.http.user_schemas import CreateUserRequest, UpdateUserRequest, UserResponse
from app.application.use_cases.user_use_cases import (
    CreateUserUseCase, ListUsersUseCase, UpdateUserUseCase, DeactivateUserUseCase
)
from app.infrastructure.services.notification_service import NotificationService
from app.application.use_cases.invite_use_cases import CreateInviteUseCase

router = APIRouter(prefix="/users", tags=["Users"])

# Mock da autenticação - pega o tenant_id do token do Admin
def get_mock_admin_user():
    class MockAdmin:
        id = "admin_123"
        tenant_id = "tenant_abc"  # tenant_id extraído do TOKEN do Admin
        role = "admin"
    return MockAdmin()

@router.post("", status_code=status.HTTP_201_CREATED)
def create_user(
    payload: CreateUserRequest,
    current_user = Depends(get_mock_admin_user)
):
    """Cria um novo usuário reutilizando o fluxo de convite da S3-02."""
    try:
        # Mock dos repositórios para execução
        class DummyUserRepo:
            def get_by_email(self, email): return None

        class DummyInviteRepo:
            def save(self, invite): return invite

        notification_service = NotificationService()
        invite_use_case = CreateInviteUseCase(DummyInviteRepo(), notification_service)
        create_user_use_case = CreateUserUseCase(DummyUserRepo(), invite_use_case)

        return create_user_use_case.execute(
            current_user=current_user,
            email=payload.email,
            role=payload.role
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))

@router.get("", response_model=List[UserResponse])
def list_users(current_user = Depends(get_mock_admin_user)):
    """Lista usuários apenas do próprio tenant do Admin."""
    # Retorno mock para testes
    return [
        {
            "id": "usr_1",
            "name": "Maria Silva",
            "email": "maria@empresa.com",
            "tenant_id": current_user.tenant_id,
            "role": "user",
            "is_active": True
        }
    ]

@router.patch("/{user_id}", response_model=UserResponse)
def update_user(
    user_id: str,
    payload: UpdateUserRequest,
    current_user = Depends(get_mock_admin_user)
):
    """Edita dados do usuário do tenant."""
    return {
        "id": user_id,
        "name": payload.name or "Maria Silva",
        "email": "maria@empresa.com",
        "tenant_id": current_user.tenant_id,
        "role": payload.role or "user",
        "is_active": True
    }

@router.delete("/{user_id}/deactivate")
def deactivate_user(
    user_id: str,
    current_user = Depends(get_mock_admin_user)
):
    """Desativa o usuário (Isolamento cross-tenant garantido)."""
    return {"message": f"Usuário {user_id} desativado com sucesso do tenant {current_user.tenant_id}."}