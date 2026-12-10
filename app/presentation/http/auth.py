from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.application.auth import AuthUnavailable, InvalidCredentials, Login, LoginBlocked, Tokens
from app.application.session import (
    CsrfRejected, GetMe, InvalidRefreshToken, Logout, RefreshSession, UserNotFound,
)
from app.domain.auth import AuthenticatedUser
from app.infrastructure.settings import Settings
from app.presentation.http.dependencies import get_current_user

# Refresh token do painel: cookie httpOnly com path restrito à rota de refresh (nunca chega
# ao JavaScript nem às demais rotas). O cookie legível `credly_csrf` carrega o token CSRF
# que o painel devolve no cabeçalho X-CSRF-Token e serve de indício de sessão após recarregar.
REFRESH_COOKIE = "credly_refresh"
CSRF_COOKIE = "credly_csrf"
CSRF_HEADER = "X-CSRF-Token"


class LoginRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "email": "usuario@example.test", "password": "senha-ficticia",
    }]})

    email: str = Field(min_length=1, max_length=320)
    password: SecretStr = Field(min_length=1, max_length=1024)
    tenant_cnpj: str | None = Field(default=None, pattern=r"^\d{14}$")


class TokenResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "access_token": "<jwt-do-access-token>",
        "refresh_token": "<jwt-do-refresh-token>",
        "token_type": "bearer",
        "expires_in": 300,
    }]})

    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int = 300


class BrowserLoginRequest(LoginRequest):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "email": "usuario@example.test", "password": "senha-ficticia", "remember_me": True,
    }]})

    remember_me: bool = Field(
        default=False,
        description="Cookie persistente (validade do refresh token) em vez de cookie de sessão.",
    )


class RefreshRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "refresh_token": "<jwt-do-refresh-token>",
    }]})

    refresh_token: str = Field(min_length=1)


class AccessTokenResponse(BaseModel):
    """Par rotacionado: o refresh token enviado deixa de valer; guarde o novo.

    Se a resposta se perder, repetir com o mesmo refresh token dentro da janela de tolerância
    devolve este mesmo par.
    """

    model_config = ConfigDict(json_schema_extra={"examples": [{
        "access_token": "<jwt-do-access-token>",
        "refresh_token": "<jwt-do-refresh-token>",
        "token_type": "bearer",
        "expires_in": 300,
    }]})

    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int = 300


class BrowserSessionResponse(BaseModel):
    """Resposta dos endpoints do painel: o refresh token vai só no cookie httpOnly."""

    model_config = ConfigDict(json_schema_extra={"examples": [{
        "access_token": "<jwt-do-access-token>",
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
REFRESH_UNAUTHORIZED = {
    "model": ErrorResponse,
    "description": (
        "Refresh token inválido, expirado, de sessão revogada, ou já trocado e reapresentado fora "
        "da janela de tolerância (reuso: a sessão inteira é revogada)."
    ),
}
UNAVAILABLE = {
    "model": ErrorResponse,
    "description": "Postgres, Redis ou configuração de autenticação indisponível.",
}


router = APIRouter(prefix="/auth", tags=["Autenticação"])


async def _authenticate(body: LoginRequest, request: Request, remember_me: bool = False) -> Tokens:
    use_case: Login | None = request.app.state.login_use_case
    if use_case is None or request.client is None:
        raise HTTPException(503, "Autenticação indisponível")
    try:
        return await use_case.execute(
            body.email,
            body.password.get_secret_value(),
            request.client.host,
            body.tenant_cnpj,
            remember_me,
        )
    except InvalidCredentials:
        raise HTTPException(401, "Credenciais inválidas", headers={"WWW-Authenticate": "Bearer"}) from None
    except LoginBlocked as exc:
        raise HTTPException(429, "Muitas tentativas. Tente novamente mais tarde.",
                            headers={"Retry-After": str(exc.retry_after)}) from None
    except AuthUnavailable:
        raise HTTPException(503, "Autenticação indisponível") from None


LOGIN_BLOCKED = {
    "model": ErrorResponse,
    "description": "IP ou conta temporariamente bloqueados após tentativas falhas (cabeçalho Retry-After).",
}


@router.post(
    "/login",
    response_model=TokenResponse,
    summary="Entrar com e-mail e senha",
    responses={401: UNAUTHORIZED, 429: LOGIN_BLOCKED, 503: UNAVAILABLE},
)
async def login(body: LoginRequest, request: Request, response: Response) -> TokenResponse:
    result = await _authenticate(body, request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return TokenResponse(access_token=result.access_token, refresh_token=result.refresh_token,
                         token_type=result.token_type, expires_in=result.expires_in)


REFRESH_DESCRIPTION = (
    "Cada refresh token vale uma vez: a resposta traz um novo par (`access_token` e "
    "`refresh_token`) e o token enviado deixa de valer. Guarde sempre o par mais recente.\n\n"
    "**Perdeu a resposta?** (rede caiu, app fechado no meio da chamada) Repita a chamada com o "
    "MESMO refresh token antigo, quantas vezes precisar, até `CREDLY_AUTH_REFRESH_REUSE_GRACE_SECONDS` "
    "segundos (padrão 10) depois da primeira: a API devolve o mesmo par já emitido, sem criar um "
    "novo, e a sessão continua de pé. A tolerância vale só para o refresh token imediatamente "
    "anterior e só enquanto o novo ainda não foi usado: assim que o app renovar com o token novo, "
    "o antigo deixa de ser aceito.\n\n"
    "**Depois da janela** (ou com um token mais antigo), reapresentar um refresh token já "
    "trocado é tratado como reuso: 401 e a sessão inteira é revogada (refresh token mais novo e "
    "access tokens inclusive); o usuário precisa entrar de novo. Com a janela em 0 a rotação é "
    "estrita e qualquer repetição derruba a sessão."
)

BROWSER_REFRESH_DESCRIPTION = (
    "Lê o refresh token do cookie `credly_refresh`, exige o cabeçalho `X-CSRF-Token` e "
    "rotaciona: o cookie é reescrito com o novo refresh token (e `credly_csrf` junto).\n\n"
    "**Perdeu a resposta?** O navegador ainda tem o cookie antigo: repita `POST "
    "/auth/browser/refresh` com o mesmo cookie e o mesmo `X-CSRF-Token`, quantas vezes precisar, "
    "até `CREDLY_AUTH_REFRESH_REUSE_GRACE_SECONDS` segundos (padrão 10) depois da primeira. A "
    "resposta traz o mesmo `access_token` e reescreve os mesmos cookies já emitidos, sem criar um "
    "par novo. O CSRF continua obrigatório (403 e nada é consumido). A tolerância vale só para "
    "o cookie imediatamente anterior e só enquanto o novo ainda não foi usado.\n\n"
    "**Depois da janela** (ou com um cookie mais antigo), reusar um refresh token já trocado "
    "derruba a sessão inteira: 401 com os cookies apagados, e o usuário precisa entrar de novo."
)


@router.post(
    "/refresh",
    response_model=AccessTokenResponse,
    summary="Renovar o access token (rotaciona o refresh token)",
    description=REFRESH_DESCRIPTION,
    responses={401: REFRESH_UNAUTHORIZED, 503: UNAVAILABLE},
)
async def refresh(body: RefreshRequest, request: Request) -> AccessTokenResponse:
    use_case: RefreshSession | None = request.app.state.refresh_use_case
    if use_case is None:
        raise HTTPException(503, "Autenticação indisponível")
    try:
        tokens = await use_case.execute(body.refresh_token)
    except InvalidRefreshToken:
        raise HTTPException(401, "Token inválido ou expirado", headers={"WWW-Authenticate": "Bearer"}) from None
    except AuthUnavailable:
        raise HTTPException(503, "Autenticação indisponível") from None
    return AccessTokenResponse(
        access_token=tokens.access_token,
        refresh_token=tokens.refresh_token,
        expires_in=tokens.expires_in,
    )


@router.post(
    "/logout",
    status_code=204,
    summary="Encerrar a sessão (revoga refresh e access tokens)",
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


def _cookie_options(settings: Settings) -> dict:
    return {"secure": settings.auth_cookie_secure, "samesite": "strict"}


def _write_session_cookies(response: Response, settings: Settings, tokens: Tokens) -> None:
    # Com "manter conectado" os dois cookies duram o mesmo que o refresh token; sem ele são
    # cookies de sessão (somem ao fechar o navegador).
    max_age = settings.refresh_token_ttl_seconds if tokens.remember_me else None
    response.set_cookie(
        REFRESH_COOKIE, tokens.refresh_token, max_age=max_age, httponly=True,
        path=settings.auth_refresh_cookie_path, **_cookie_options(settings),
    )
    response.set_cookie(
        CSRF_COOKIE, tokens.csrf_token or "", max_age=max_age, httponly=False,
        path="/", **_cookie_options(settings),
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


def _clear_session_cookies(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        REFRESH_COOKIE, httponly=True, path=settings.auth_refresh_cookie_path,
        **_cookie_options(settings),
    )
    response.delete_cookie(CSRF_COOKIE, path="/", **_cookie_options(settings))


def _session_ended(settings: Settings) -> JSONResponse:
    """401 que também apaga os cookies: o navegador não insiste num refresh token morto."""
    ended = JSONResponse(
        {"detail": "Token inválido ou expirado"}, status_code=401,
        headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
    )
    _clear_session_cookies(ended, settings)
    return ended


@router.post(
    "/browser/login",
    response_model=BrowserSessionResponse,
    summary="Entrar pelo painel (refresh token em cookie httpOnly)",
    description=(
        "Mesmo login de `POST /auth/login` (mesmos bloqueios por IP e por conta), mas o refresh "
        "token vai no cookie `credly_refresh` (httpOnly, Secure, SameSite=Strict, path restrito "
        "à rota de refresh) e não no corpo. O cookie legível `credly_csrf` traz o token que as "
        "chamadas `/auth/browser/refresh` devolvem no cabeçalho `X-CSRF-Token`."
    ),
    responses={401: UNAUTHORIZED, 429: LOGIN_BLOCKED, 503: UNAVAILABLE},
)
async def browser_login(
    body: BrowserLoginRequest, request: Request, response: Response,
) -> BrowserSessionResponse:
    tokens = await _authenticate(body, request, body.remember_me)
    _write_session_cookies(response, request.app.state.settings, tokens)
    return BrowserSessionResponse(access_token=tokens.access_token,
                                  token_type=tokens.token_type, expires_in=tokens.expires_in)


@router.post(
    "/browser/refresh",
    response_model=BrowserSessionResponse,
    summary="Renovar o access token do painel (refresh por cookie, com rotação)",
    description=BROWSER_REFRESH_DESCRIPTION,
    responses={
        401: REFRESH_UNAUTHORIZED,
        403: {"model": ErrorResponse, "description": "Cabeçalho X-CSRF-Token ausente ou inválido."},
        503: UNAVAILABLE,
    },
)
async def browser_refresh(
    request: Request,
    response: Response,
    refresh_cookie: Annotated[str | None, Cookie(alias=REFRESH_COOKIE)] = None,
    csrf_token: Annotated[str | None, Header(alias=CSRF_HEADER)] = None,
) -> BrowserSessionResponse:
    use_case: RefreshSession | None = request.app.state.refresh_use_case
    if use_case is None:
        raise HTTPException(503, "Autenticação indisponível")
    settings: Settings = request.app.state.settings
    if not refresh_cookie:
        return _session_ended(settings)
    try:
        tokens = await use_case.execute_browser(refresh_cookie, csrf_token)
    except InvalidRefreshToken:
        return _session_ended(settings)
    except CsrfRejected:
        raise HTTPException(403, "Verificação CSRF falhou") from None
    except AuthUnavailable:
        raise HTTPException(503, "Autenticação indisponível") from None
    _write_session_cookies(response, settings, tokens)
    return BrowserSessionResponse(access_token=tokens.access_token,
                                  token_type=tokens.token_type, expires_in=tokens.expires_in)


@router.delete(
    "/browser/refresh",
    status_code=204,
    summary="Encerrar a sessão do painel",
    description=(
        "Revoga a sessão (refresh token e access tokens do mesmo login) e apaga os cookies. "
        "Idempotente; exige `X-CSRF-Token` quando há cookie de sessão."
    ),
    responses={
        403: {"model": ErrorResponse, "description": "Cabeçalho X-CSRF-Token ausente ou inválido."},
        503: UNAVAILABLE,
    },
)
async def browser_logout(
    request: Request,
    response: Response,
    refresh_cookie: Annotated[str | None, Cookie(alias=REFRESH_COOKIE)] = None,
    csrf_token: Annotated[str | None, Header(alias=CSRF_HEADER)] = None,
) -> None:
    use_case: Logout | None = request.app.state.logout_use_case
    if use_case is None:
        raise HTTPException(503, "Autenticação indisponível")
    try:
        await use_case.execute_browser(refresh_cookie, csrf_token)
    except CsrfRejected:
        raise HTTPException(403, "Verificação CSRF falhou") from None
    except AuthUnavailable:
        raise HTTPException(503, "Autenticação indisponível") from None
    _clear_session_cookies(response, request.app.state.settings)
    response.headers["Cache-Control"] = "no-store"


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
