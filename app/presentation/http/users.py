from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.invitations import InvitationConflict, InvitationService
from app.application.users import (
    EmptyCSVError,
    InvalidCSVHeader,
    InvalidManagedRole,
    LastActiveAdmin,
    ManagedUserNotFound,
    PUBLIC_ROLE,
    UserAlreadyAnonymized,
    UserAlreadyExists,
    UserManagementService,
    UserStillActive,
)
from app.core.middleware.tenant_context import tenant_context
from app.db.mongo.privacy_audit import get_privacy_audit_collection
from app.domain.auth import AuthenticatedUser
from app.infrastructure.invitations import SqlAlchemyInvitationRepository, invitation_notifier_for
from app.infrastructure.users import SqlAlchemyUserManagementRepository
from app.presentation.http.dependencies import get_current_user

Email = Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True,
                                         min_length=3, max_length=320,
                                         pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
ManagedRole = Literal["admin", "financeiro", "user"]


class UserInviteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "email": "pessoa@empresa.com", "role": "user",
    }]})
    email: Email
    role: ManagedRole = "user"


class UserInviteResponse(BaseModel):
    invitation_id: UUID
    email: str
    role: ManagedRole
    expires_at: datetime
    message: str = "Convite enviado; o usuário será criado após a aceitação"


class UserUpdateRequest(BaseModel):
    name: Name | None = None
    role: ManagedRole | None = None

    @model_validator(mode="after")
    def non_empty(self):
        if self.name is None and self.role is None:
            raise ValueError("Informe ao menos um campo")
        return self


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    name: str
    email: str
    tenant_id: UUID
    role: str
    is_active: bool

    @field_validator("role", mode="before")
    @classmethod
    def public_role(cls, value):
        raw = value.value if hasattr(value, "value") else str(value)
        return PUBLIC_ROLE.get(raw, "user")


class UserAnonymizeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "motivo": "Pedido do titular por e-mail em 10/11/2026 (protocolo 42)",
    }]})
    motivo: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None


class AcceptedRowResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    line: int
    name: str
    email: str
    role: str
    invitation_id: UUID | None = None


class RejectedRowResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    line: int
    name: str
    email: str
    role: str
    reasons: list[str]


class UserImportResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    total_rows: int
    accepted_count: int
    rejected_count: int
    accepted: list[AcceptedRowResponse]
    rejected: list[RejectedRowResponse]


async def require_tenant_admin(
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
) -> AsyncGenerator[AuthenticatedUser, None]:
    if user.role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Apenas admin do tenant pode gerenciar usuários")
    if user.tenant_id is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Identidade sem tenant válido")
    token = tenant_context.set(str(user.tenant_id))
    try:
        yield user
    finally:
        tenant_context.reset(token)


async def get_user_session(request: Request) -> AsyncGenerator[AsyncSession, None]:
    sessions = request.app.state.sessions
    if sessions is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Banco de dados indisponível")
    async with sessions() as session:
        yield session


async def get_user_management_service(
    request: Request,
    _user: Annotated[AuthenticatedUser, Depends(require_tenant_admin)],
    session: Annotated[AsyncSession, Depends(get_user_session)],
) -> UserManagementService:
    settings = request.app.state.settings
    invitations = InvitationService(
        SqlAlchemyInvitationRepository(session), invitation_notifier_for(settings),
        settings.invitation_acceptance_url, settings.invitation_ttl_hours,
    )
    return UserManagementService(
        SqlAlchemyUserManagementRepository(session), invitations,
        privacy_audit=get_privacy_audit_collection(settings),
    )


router = APIRouter(prefix="/users", tags=["Usuários"])
Admin = Annotated[AuthenticatedUser, Depends(require_tenant_admin)]
Service = Annotated[UserManagementService, Depends(get_user_management_service)]


def tenant_id(user: AuthenticatedUser) -> UUID:
    if user.tenant_id is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Identidade sem tenant válido")
    return user.tenant_id


@router.post("", response_model=UserInviteResponse, status_code=status.HTTP_201_CREATED)
async def invite_user(body: UserInviteRequest, user: Admin, service: Service):
    try:
        invitation = await service.invite(tenant_id(user), body.email, body.role)
    except UserAlreadyExists as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except (InvalidManagedRole, InvitationConflict) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from None
    return UserInviteResponse(
        invitation_id=invitation.id, email=invitation.email, role=body.role,
        expires_at=invitation.expires_at,
    )


@router.get("", response_model=list[UserResponse])
async def list_users(user: Admin, service: Service):
    return await service.list(tenant_id(user))


@router.patch(
    "/{user_id}",
    response_model=UserResponse,
    responses={
        404: {"description": "Usuário não existe neste tenant"},
        409: {"description": "Rebaixaria o único admin ativo do tenant"},
    },
)
async def update_user(user_id: UUID, body: UserUpdateRequest, user: Admin, service: Service):
    try:
        return await service.update(
            tenant_id(user), user_id, body.model_dump(exclude_none=True)
        )
    except ManagedUserNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None
    except InvalidManagedRole as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from None
    except LastActiveAdmin as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None


@router.delete(
    "/{user_id}/deactivate",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        404: {"description": "Usuário não existe neste tenant"},
        409: {"description": "É o único admin ativo do tenant (inclui desativar a si mesmo)"},
    },
)
async def deactivate_user(user_id: UUID, user: Admin, service: Service) -> Response:
    try:
        await service.deactivate(tenant_id(user), user_id)
    except ManagedUserNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None
    except LastActiveAdmin as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{user_id}/anonymize",
    response_model=UserResponse,
    summary="Anonimizar dados pessoais de usuário desligado (LGPD)",
    description=(
        "S6-15 · Atende o pedido do titular de apagar os dados pessoais. "
        "Troca nome, e-mail, CPF, telefone, chave PIX, departamento e gestor; "
        "viagens, despesas e notas continuam pelo prazo fiscal, desvinculadas do "
        "titular (mapa da S6-03). O usuário precisa "
        "estar desativado antes (DELETE /users/{user_id}/deactivate). A ação fica "
        "registrada na auditoria de privacidade, sem o dado apagado. Irreversível."
    ),
    responses={
        403: {"description": "Apenas admin do tenant"},
        404: {"description": "Usuário não existe neste tenant"},
        409: {"description": "Usuário ainda ativo ou já anonimizado"},
    },
)
async def anonymize_user(
    user_id: UUID,
    user: Admin,
    service: Service,
    body: UserAnonymizeRequest | None = None,
):
    try:
        return await service.anonymize(
            tenant_id(user), user_id, actor_id=user.id,
            reason=body.motivo if body else None,
        )
    except ManagedUserNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None
    except (UserStillActive, UserAlreadyAnonymized) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None


MAX_CSV_BYTES = 2 * 1024 * 1024


@router.post("/import", response_model=UserImportResponse, status_code=status.HTTP_200_OK)
async def import_users(
    user: Admin,
    service: Service,
    file: UploadFile = File(..., description="Arquivo CSV de colaboradores contendo nome, e-mail e role"),
) -> UserImportResponse:
    try:
        content = await file.read(MAX_CSV_BYTES + 1)
        if len(content) > MAX_CSV_BYTES:
            raise HTTPException(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                "O arquivo CSV não pode exceder 2 MB",
            )
        return await service.import_csv(tenant_id(user), content)
    except (InvalidCSVHeader, EmptyCSVError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from None
