from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, SecretStr

from app.application.auth import AuthUnavailable, InvalidCredentials, Login, LoginBlocked
from app.application.session import GetMe, InvalidRefreshToken, Logout, RefreshSession
from app.domain.auth import AuthenticatedUser
from app.presentation.http.dependencies import get_current_user


class LoginRequest(BaseModel):
    email: str = Field(min_length=1, max_length=320)
    password: SecretStr = Field(min_length=1, max_length=1024)


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int = 1800


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=1)


class AccessTokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int = 1800


class MeResponse(BaseModel):
    id: UUID
    name: str
    email: str
    role: str
    tenant_id: UUID | None
    tenant_name: str | None


router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/login", response_model=TokenResponse)
async def login(body: LoginRequest, request: Request, response: Response) -> TokenResponse:
    use_case: Login | None = request.app.state.login_use_case
    if use_case is None or request.client is None:
        raise HTTPException(503, "Autenticação indisponível")
    try:
        result = await use_case.execute(body.email, body.password.get_secret_value(), request.client.host)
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


@router.post("/refresh", response_model=AccessTokenResponse)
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
    return AccessTokenResponse(access_token=access_token)


@router.post("/logout", status_code=204)
async def logout(body: RefreshRequest, request: Request) -> None:
    use_case: Logout | None = request.app.state.logout_use_case
    if use_case is None:
        raise HTTPException(503, "Autenticação indisponível")
    try:
        await use_case.execute(body.refresh_token)
    except AuthUnavailable:
        raise HTTPException(503, "Autenticação indisponível") from None
    # 204 — always, even if token was already revoked (idempotent).


@router.get("/me", response_model=MeResponse)
async def me(
    request: Request,
    current_user: Annotated[AuthenticatedUser, Depends(get_current_user)],
) -> MeResponse:
    use_case: GetMe | None = request.app.state.get_me_use_case
    if use_case is None:
        raise HTTPException(503, "Autenticação indisponível")
    try:
        result = await use_case.execute(current_user.id)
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

