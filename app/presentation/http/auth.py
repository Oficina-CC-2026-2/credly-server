from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, SecretStr

from app.application.auth import AuthUnavailable, InvalidCredentials, Login, LoginBlocked


class LoginRequest(BaseModel):
    email: str = Field(min_length=1, max_length=320)
    password: SecretStr = Field(min_length=1, max_length=1024)


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int = 1800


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
