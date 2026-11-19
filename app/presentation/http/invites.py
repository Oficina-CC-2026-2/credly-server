from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.invitations import (
    InvitationAlreadyUsed, InvitationConflict, InvitationExpired,
    InvitationNotFound, InvitationService,
)
from app.application.users import PUBLIC_ROLE
from app.domain.auth import AuthenticatedUser
from app.infrastructure.invitations import SqlAlchemyInvitationRepository, invitation_notifier_for
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.users import require_tenant_admin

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


class InvitationItem(BaseModel):
    """Convite do tenant, como a tela de gestão de convites lista."""

    model_config = ConfigDict(json_schema_extra={"examples": [{
        "id": "7c8d9e0f-1a2b-4c3d-9e8f-7a6b5c4d3e2f",
        "email": "pessoa@empresa.com",
        "role": "user",
        "status": "pending",
        "created_at": "2026-11-18T14:03:00Z",
        "expires_at": "2026-11-21T14:03:00Z",
    }]})

    id: UUID
    email: str
    role: Literal["admin", "financeiro", "user"]
    status: Literal["pending", "accepted", "expired"]
    created_at: datetime
    expires_at: datetime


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
TenantAdmin = Annotated[AuthenticatedUser, Depends(require_tenant_admin)]
Service = Annotated[InvitationService, Depends(get_invitation_service)]


def invitation_response(created) -> InvitationResponse:
    return InvitationResponse(id=created.id, tenant_id=created.tenant_id,
                              email=created.email, expires_at=created.expires_at)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def invitation_item(invitation) -> InvitationItem:
    persisted = invitation.status.value
    # Um convite pendente vencido só vira "expired" no banco quando alguém tenta aceitá-lo.
    if persisted == "pending" and _aware(invitation.expires_at) <= datetime.now(timezone.utc):
        persisted = "expired"
    return InvitationItem(
        id=invitation.id, email=invitation.email, role=PUBLIC_ROLE.get(invitation.role.value, "user"),
        status=persisted, created_at=invitation.created_at, expires_at=invitation.expires_at,
    )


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


@router.get("", response_model=list[InvitationItem],
            summary="Listar convites do tenant",
            description="Convites emitidos para a empresa do admin autenticado, do mais recente "
            "para o mais antigo: `pending`, `accepted` ou `expired` (um pendente vencido já "
            "aparece como `expired`). Convites substituídos por um reenvio não aparecem. "
            "O `role` é `admin`, `financeiro` ou `user`. Apenas admin do tenant.",
            responses={403: {"description": "Usuário não é admin do tenant"}})
async def list_invitations(user: TenantAdmin, service: Service) -> list[InvitationItem]:
    return [invitation_item(i) for i in await service.list_for_tenant(user.tenant_id)]


@router.post("/{invitation_id}/resend", response_model=InvitationItem,
             status_code=status.HTTP_202_ACCEPTED,
             summary="Reenviar convite do tenant",
             description="Revoga o convite (pendente ou expirado) e envia um novo link para o "
             "mesmo e-mail, papel e nome. Devolve o novo convite. Apenas admin do tenant.",
             responses={
                 403: {"description": "Usuário não é admin do tenant"},
                 404: {"description": "Convite não existe neste tenant"},
                 409: {"description": "Convite já aceito ou substituído por um mais recente"},
             })
async def resend_tenant_invitation(invitation_id: UUID, user: TenantAdmin,
                                   service: Service) -> InvitationItem:
    try:
        invitation = await service.resend_existing(user.tenant_id, invitation_id)
    except InvitationNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None
    except (InvitationAlreadyUsed, InvitationConflict) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    return invitation_item(invitation)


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
