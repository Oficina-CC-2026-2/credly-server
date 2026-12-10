from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.application.auth import AuthUnavailable
from app.application.tokens import AuthenticateToken, TokenError
from app.domain.auth import AuthenticatedUser
from app.infrastructure.session import SqlAlchemyUserSessionRepository
from app.infrastructure.observability import bind_identity

bearer_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="BearerAuth",
    description="Cole o access_token retornado por POST /auth/login.",
)


async def get_current_user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> AuthenticatedUser:
    """Only Authorization: Bearer supplies identity; never body/query/custom headers.

    Além da assinatura, o token é conferido contra o usuário no banco (uma consulta
    por PK): conta desativada, tenant suspenso ou `token_version` antiga (troca de
    senha, mudança de papel, anonimização) recusam o acesso.
    """
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(401, "Não autenticado", headers={"WWW-Authenticate": "Bearer"})
    authenticate: AuthenticateToken | None = request.app.state.authenticate_token
    if authenticate is None:
        raise HTTPException(503, "Autenticação indisponível")
    try:
        user = authenticate.execute(credentials.credentials)
    except TokenError:
        raise HTTPException(401, "Token inválido ou expirado", headers={"WWW-Authenticate": "Bearer"}) from None
    bind_identity(user.id, user.tenant_id, request.scope)
    denylist = getattr(request.app.state, "token_denylist", None)
    if denylist is not None and user.session_id is not None:
        try:
            if await denylist.is_session_revoked(user.session_id):
                raise HTTPException(
                    401, "Sessão inválida ou expirada", headers={"WWW-Authenticate": "Bearer"}
                )
        except AuthUnavailable:
            raise HTTPException(503, "Autenticação indisponível") from None
    sessions = request.app.state.sessions
    if sessions is not None:
        try:
            state = await SqlAlchemyUserSessionRepository(sessions).find_state(
                user.id, user.tenant_id
            )
        except AuthUnavailable:
            raise HTTPException(503, "Autenticação indisponível") from None
        if state is None or not state.is_active or state.token_version != user.token_version:
            raise HTTPException(401, "Sessão inválida ou expirada", headers={"WWW-Authenticate": "Bearer"})
        if state.tenant_suspended:
            raise HTTPException(403, "Tenant suspenso")
    return user
