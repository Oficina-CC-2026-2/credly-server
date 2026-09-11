from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.application.tokens import AuthenticateToken, TokenError
from app.domain.auth import AuthenticatedUser

bearer_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="BearerAuth",
    description="Cole o access_token retornado por POST /auth/login.",
)


def get_current_user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> AuthenticatedUser:
    """Only Authorization: Bearer supplies identity; never body/query/custom headers."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(401, "Não autenticado", headers={"WWW-Authenticate": "Bearer"})
    authenticate: AuthenticateToken | None = request.app.state.authenticate_token
    if authenticate is None:
        raise HTTPException(503, "Autenticação indisponível")
    try:
        return authenticate.execute(credentials.credentials)
    except TokenError:
        raise HTTPException(401, "Token inválido ou expirado", headers={"WWW-Authenticate": "Bearer"}) from None
