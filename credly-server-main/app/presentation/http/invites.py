from fastapi import APIRouter, Depends, HTTPException, status
from src.presentation.schemas.invite_schemas import CreateInviteRequest, AcceptInviteRequest
from src.application.use_cases.invite_use_cases import CreateInviteUseCase, AcceptInviteUseCase
from src.infrastructure.services.notification_service import NotificationService

router = APIRouter(prefix="/invites", tags=["Invites"])

# Mock da autenticação para rodar sem esperar o S3-01
def get_mock_current_user():
    class MockUser:
        id = "admin_123"
        tenant_id = "tenant_abc"  # Mock do Tenant ID
        role = "admin"
    return MockUser()

@router.post("", status_code=status.HTTP_201_CREATED)
def create_invite(
    payload: CreateInviteRequest,
    current_user = Depends(get_mock_current_user)
    # db: Session = Depends(get_db) -> Descomentar ao conectar no banco real
):
    try:
        # Quando tiver o banco real injetado:
        # invite_repo = InviteRepository(db)
        # notification_service = NotificationService()
        # use_case = CreateInviteUseCase(invite_repo, notification_service)
        # return use_case.execute(current_user, payload.email, payload.role)

        # Simulando resposta para testes rápidos de rota:
        notification_service = NotificationService()
        notification_service.send_invite_email(payload.email, f"http://localhost:5173/accept-invite?token=mock-token-123")
        
        return {
            "message": "Convite criado e enviado (verifique o log do console)!",
            "email": payload.email,
            "role": payload.role
        }
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.post("/accept", status_code=status.HTTP_200_OK)
def accept_invite(payload: AcceptInviteRequest):
    try:
        # Quando tiver o banco real injetado:
        # use_case = AcceptInviteUseCase(invite_repo, user_repo)
        # return use_case.execute(payload.token, payload.password)

        return {"message": "Convite aceito com sucesso! Conta de usuário criada."}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))