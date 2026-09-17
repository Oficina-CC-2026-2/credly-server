from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.application.auth import AuthUnavailable, InvalidCredentials, Login, LoginBlocked
from app.application.session import GetMe, InvalidRefreshToken, Logout, RefreshSession, UserNotFound
from app.domain.auth import AuthenticatedUser
from app.presentation.http.dependencies import get_current_user


class LoginRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "email": "usuario@example.test", "password": "senha-ficticia",
    }]})

    email: str = Field(min_length=1, max_length=320)
    password: SecretStr = Field(min_length=1, max_length=1024)
    tenant_cnpj: str | None = Field(default=None, pattern=r"^\d{14}$")


class TokenResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
        "refresh_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
        "token_type": "bearer",
        "expires_in": 300,
    }]})

    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int = 300


class RefreshRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "refresh_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
    }]})

    refresh_token: str = Field(min_length=1)


class AccessTokenResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
        "token_type": "bearer",
        "expires_in": 300,
    }]})

    access_token: str
    token_type: str = "bearer"
    expires_in: int = 300


class MeResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "id": "00000000-0000-0000-0000-000000000101",
        "name": "Usuário Exemplo",
        "email": "usuario@example.test",
        "role": "admin",
        "tenant_id": "bc715849-43e7-4ffd-9a02-f1d886be6567",
        "tenant_name": "Empresa A",
    }]})

    id: UUID
    name: str
    email: str
    role: str
    tenant_id: UUID | None
    tenant_name: str | None


class ErrorResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"detail": "Credenciais inválidas"}]})

    detail: str


UNAUTHORIZED = {
    "model": ErrorResponse,
    "description": "Credenciais inválidas, token ausente, expirado, revogado ou do tipo incorreto.",
}
UNAVAILABLE = {
    "model": ErrorResponse,
    "description": "Postgres, Redis ou configuração de autenticação indisponível.",
}


router = APIRouter(prefix="/auth", tags=["Autenticação"])


@router.post(
    "/login",
    response_model=TokenResponse,
    summary="Entrar com e-mail e senha",
    responses={
        401: UNAUTHORIZED,
        429: {"model": ErrorResponse, "description": "IP temporariamente bloqueado após tentativas falhas."},
        503: UNAVAILABLE,
    },
)
async def login(body: LoginRequest, request: Request, response: Response) -> TokenResponse:
    use_case: Login | None = request.app.state.login_use_case
    if use_case is None or request.client is None:
        raise HTTPException(503, "Autenticação indisponível")
    try:
        result = await use_case.execute(
            body.email,
            body.password.get_secret_value(),
            request.client.host,
            body.tenant_cnpj,
        )
    except InvalidCredentials:
        raise HTTPException(401, "Credenciais inválidas", headers={"WWW-Authenticate": "Bearer"}) from None
    except LoginBlocked as exc:
        raise HTTPException(429, "Muitas tentativas. Tente novamente mais tarde.",
                            headers={"Retry-After": str(exc.retry_after)}) from None
    except AuthUnavailable:
        raise HTTPException(503, "Autenticação indisponível") from None
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return TokenResponse(access_token=result.access_token, refresh_token=result.refresh_token,
                         token_type=result.token_type, expires_in=result.expires_in)


@router.post(
    "/refresh",
    response_model=AccessTokenResponse,
    summary="Renovar o access token",
    responses={401: UNAUTHORIZED, 503: UNAVAILABLE},
)
async def refresh(body: RefreshRequest, request: Request) -> AccessTokenResponse:
    use_case: RefreshSession | None = request.app.state.refresh_use_case
    if use_case is None:
        raise HTTPException(503, "Autenticação indisponível")
    try:
        access_token = await use_case.execute(body.refresh_token)
    except InvalidRefreshToken:
        raise HTTPException(401, "Token inválido ou expirado", headers={"WWW-Authenticate": "Bearer"}) from None
    except AuthUnavailable:
        raise HTTPException(503, "Autenticação indisponível") from None
    return AccessTokenResponse(
        access_token=access_token,
        expires_in=request.app.state.settings.access_token_ttl_seconds,
    )


@router.post(
    "/logout",
    status_code=204,
    summary="Revogar o refresh token",
    responses={503: UNAVAILABLE},
)
async def logout(body: RefreshRequest, request: Request) -> None:
    use_case: Logout | None = request.app.state.logout_use_case
    if use_case is None:
        raise HTTPException(503, "Autenticação indisponível")
    try:
        await use_case.execute(body.refresh_token)
    except AuthUnavailable:
        raise HTTPException(503, "Autenticação indisponível") from None
    # 204 — always, even if token was already revoked (idempotent).


@router.get(
    "/me",
    response_model=MeResponse,
    summary="Consultar o usuário autenticado",
    responses={
        401: UNAUTHORIZED,
        404: {"model": ErrorResponse, "description": "Usuário do token não existe mais no banco."},
        503: UNAVAILABLE,
    },
)
async def me(
    request: Request,
    current_user: Annotated[AuthenticatedUser, Depends(get_current_user)],
) -> MeResponse:
    use_case: GetMe | None = request.app.state.get_me_use_case
    if use_case is None:
        raise HTTPException(503, "Autenticação indisponível")
    try:
        result = await use_case.execute(current_user.id)
    except UserNotFound:
        raise HTTPException(404, "Usuário não encontrado") from None
    except AuthUnavailable:
        raise HTTPException(503, "Autenticação indisponível") from None
    return MeResponse(
        id=result.id,
        name=result.name,
        email=result.email,
        role=result.role,
        tenant_id=result.tenant_id,
        tenant_name=result.tenant_name,
    )
