"""Recuperação de senha: pedido por e-mail e redefinição com o token recebido."""
from collections.abc import AsyncGenerator
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.password_reset import (
    InvalidResetToken, PasswordResetNotifier, PasswordResetService,
)
from app.infrastructure.password_reset import (
    SqlAlchemyPasswordResetRepository, password_reset_notifier_for,
)
from app.presentation.http.auth import ErrorResponse

Email = Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True,
                                         min_length=3, max_length=320,
                                         pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")]


class ForgotPasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "email": "usuario@empresa.com",
    }]})
    email: Email


class ForgotPasswordResponse(BaseModel):
    message: str = "Se o e-mail estiver cadastrado, enviaremos as instruções de redefinição."


class ResetPasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "token": "token-recebido-por-email", "new_password": "nova-senha-segura",
    }]})
    # Token malformado é "inválido" (400), não erro de formato: o texto da resposta não
    # distingue um token que nunca existiu de um expirado ou já usado.
    token: str = Field(min_length=1, max_length=512)
    # Mesma política do aceite de convite.
    new_password: SecretStr = Field(min_length=8, max_length=1024)


async def get_password_reset_session(request: Request) -> AsyncGenerator[AsyncSession, None]:
    sessions = request.app.state.sessions
    if sessions is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Banco de dados indisponível")
    async with sessions() as session:
        yield session


def get_password_reset_notifier(request: Request) -> PasswordResetNotifier:
    return password_reset_notifier_for(request.app.state.settings)


async def get_password_reset_service(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_password_reset_session)],
    notifier: Annotated[PasswordResetNotifier, Depends(get_password_reset_notifier)],
) -> PasswordResetService:
    settings = request.app.state.settings
    return PasswordResetService(
        SqlAlchemyPasswordResetRepository(session), notifier,
        settings.password_reset_url, settings.password_reset_ttl_minutes,
    )


router = APIRouter(prefix="/auth/password", tags=["Autenticação"])
Service = Annotated[PasswordResetService, Depends(get_password_reset_service)]


@router.post(
    "/forgot",
    response_model=ForgotPasswordResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Pedir recuperação de senha",
    description=(
        "Responde `202` sempre que o e-mail tem formato válido, exista a conta ou não, "
        "para não revelar quais e-mails estão cadastrados. Havendo conta ativa, envia o link "
        "`<FRONTEND_URL>/redefinir-senha?token=...` (uso único, vale 60 minutos). "
        "Um novo pedido invalida o link anterior; pedidos em menos de 60 s da solicitação "
        "anterior não geram novo e-mail. O envio roda depois da resposta."
    ),
    responses={503: {"model": ErrorResponse, "description": "Banco de dados indisponível."}},
)
async def forgot_password(
    body: ForgotPasswordRequest, service: Service, background: BackgroundTasks,
) -> ForgotPasswordResponse:
    deliveries = await service.prepare(body.email)
    if deliveries:
        background.add_task(service.deliver, deliveries)
    return ForgotPasswordResponse()


@router.post(
    "/reset",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Redefinir a senha com o token do e-mail",
    responses={
        400: {"model": ErrorResponse, "description": "Token inválido, já usado ou expirado."},
        422: {"description": "Senha fora da política (mínimo de 8 caracteres)."},
        503: {"model": ErrorResponse, "description": "Banco de dados indisponível."},
    },
)
async def reset_password(body: ResetPasswordRequest, service: Service) -> Response:
    try:
        await service.reset(body.token, body.new_password.get_secret_value())
    except InvalidResetToken as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)
