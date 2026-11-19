from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.invitations import (
    InvitationAlreadyUsed, InvitationConflict, InvitationExpired,
    InvitationNotFound, InvitationService,
)
from app.domain.auth import AuthenticatedUser
from app.infrastructure.invitations import SqlAlchemyInvitationRepository, invitation_notifier_for
from app.presentation.http.dependencies import get_current_user

Email = Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True,
                                         min_length=3, max_length=320,
                                         pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class IssueInvitationRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "tenant_id": "bc715849-43e7-4ffd-9a02-f1d886be6567",
        "email": "responsavel@empresa.com",
    }]})
    tenant_id: UUID
    email: Email


class AcceptInvitationRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "token": "token-recebido-por-email", "name": "Ana Silva", "password": "senha-segura",
    }]})
    token: str = Field(min_length=32, max_length=256)
    name: Name | None = None
    password: SecretStr = Field(min_length=8, max_length=1024)


class InvitationResponse(BaseModel):
    id: UUID
    tenant_id: UUID
    email: str
    expires_at: datetime
    message: str = "Convite enviado"


class AcceptedInvitationResponse(BaseModel):
    user_id: UUID
    tenant_id: UUID
    email: str
    role: str
    message: str = "Convite aceito; tenant ativado"


async def require_super_admin(
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
) -> AuthenticatedUser:
    if user.role != "super_admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Apenas super admin pode enviar convites")
    return user


async def get_invitation_session(request: Request) -> AsyncGenerator[AsyncSession, None]:
    sessions = request.app.state.sessions
    if sessions is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Banco de dados indisponível")
    async with sessions() as session:
        yield session


async def get_invitation_service(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_invitation_session)],
) -> InvitationService:
    settings = request.app.state.settings
    return InvitationService(
        SqlAlchemyInvitationRepository(session), invitation_notifier_for(settings),
        settings.invitation_acceptance_url, settings.invitation_ttl_hours,
    )


router = APIRouter(prefix="/invites", tags=["Convites"])
SuperAdmin = Annotated[AuthenticatedUser, Depends(require_super_admin)]
Service = Annotated[InvitationService, Depends(get_invitation_service)]


def invitation_response(created) -> InvitationResponse:
    return InvitationResponse(id=created.id, tenant_id=created.tenant_id,
                              email=created.email, expires_at=created.expires_at)


@router.post("", response_model=InvitationResponse, status_code=status.HTTP_201_CREATED,
             responses={403: {"description": "Usuário não é super admin"}})
async def issue_invitation(body: IssueInvitationRequest, _user: SuperAdmin,
                           service: Service) -> InvitationResponse:
    try:
        return invitation_response(await service.issue(body.tenant_id, body.email))
    except InvitationConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None


@router.post("/resend", response_model=InvitationResponse,
             responses={403: {"description": "Usuário não é super admin"}})
async def resend_invitation(body: IssueInvitationRequest, _user: SuperAdmin,
                            service: Service) -> InvitationResponse:
    try:
        return invitation_response(await service.resend(body.tenant_id, body.email))
    except InvitationConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None


@router.post("/accept", response_model=AcceptedInvitationResponse,
             responses={
                 404: {"description": "Convite inválido"},
                 409: {"description": "Convite utilizado ou substituído"},
                 410: {"description": "Convite expirado; um reenvio pode ser solicitado"},
             })
async def accept_invitation(body: AcceptInvitationRequest,
                            service: Service) -> AcceptedInvitationResponse:
    try:
        user = await service.accept(body.token, body.name, body.password.get_secret_value())
    except InvitationNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None
    except InvitationExpired as exc:
        raise HTTPException(status.HTTP_410_GONE, str(exc)) from None
    except InvitationAlreadyUsed as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except InvitationConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    return AcceptedInvitationResponse(user_id=user.id, tenant_id=user.tenant_id,
                                      email=user.email, role=user.role.value)
