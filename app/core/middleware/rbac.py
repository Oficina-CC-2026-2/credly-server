from typing import Any, Callable, Dict, Sequence
from fastapi import Depends, HTTPException, status
from app.core.middleware.tenant_context import get_current_user_mock

def require_role(*roles: str | Sequence[str]) -> Callable:
    """
    Factory de dependência do FastAPI para Role-Based Access Control (RBAC).

    Uso:
    @app.get("/rota", dependencies=[Depends(require_role(["admin", "financeiro"]))])

    - O modelo é "Deny by Default" (Negar por Padrão).
    - Não existe herança automática de papéis. Se a rota pede apenas "admin",
      um "super_admin" receberá 403 Forbidden, garantindo que o escopo de
      plataforma (super_admin) não se misture com escopos de tenant.
    """
    allowed_roles = tuple(roles[0]) if len(roles) == 1 and not isinstance(roles[0], str) else tuple(roles)

    async def role_checker(user: Any = Depends(get_current_user_mock)) -> Any:

        # 1. Autenticação: Falta de token ou token inválido
        if not user:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Not authenticated"
            )

        user_role = user.role if hasattr(user, "role") else user.get("role")

        # 2. Autorização (RBAC): Validação exata da lista de permissões
        if user_role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Operation not permitted"
            )

        return user

    return role_checker
