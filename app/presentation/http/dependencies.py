from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.application.tokens import AuthenticateToken, TokenError
from app.domain.auth import AuthenticatedUser
from app.db.postgres.models import Tenant

bearer_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="BearerAuth",
    description="Cole o access_token retornado por POST /auth/login.",
)


async def get_current_user(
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
        user = authenticate.execute(credentials.credentials)
    except TokenError:
        raise HTTPException(401, "Token inválido ou expirado", headers={"WWW-Authenticate": "Bearer"}) from None
    if user.tenant_id is not None and request.app.state.sessions is not None:
        from app.core.middleware.tenant_context import tenant_context
        context = tenant_context.set(str(user.tenant_id))
        try:
            async with request.app.state.sessions() as session:
                tenant = await session.get(Tenant, user.tenant_id)
        finally:
            tenant_context.reset(context)
        if tenant is None or tenant.status == "suspenso":
            raise HTTPException(403, "Tenant suspenso")
    return user
