import logging
from contextvars import ContextVar
from typing import AsyncGenerator, Optional

from fastapi import Depends

from app.domain.auth import AuthenticatedUser
from app.presentation.http.dependencies import get_current_user

# ContextVar nativa do Python: segura para operações assíncronas concorrentes
tenant_context: ContextVar[Optional[str]] = ContextVar("tenant_context", default=None)
super_admin_context: ContextVar[bool] = ContextVar("super_admin_context", default=False)

# Logger específico para auditoria de segurança (bypasses do super admin)
audit_logger = logging.getLogger("audit.security")
audit_logger.setLevel(logging.WARNING)

# Compatibility name used by the existing S1-05/S1-06 test overrides.
get_current_user_mock = get_current_user

# ==============================================================================
# DEPENDÊNCIA FASTAPI - Injeção do Tenant na ContextVar
# ==============================================================================
async def set_tenant_context(
    user: AuthenticatedUser = Depends(get_current_user_mock),
) -> AsyncGenerator[AuthenticatedUser, None]:
    """
    Middleware/Dependência para extrair o tenant_id do token e injetar no contexto.
    Deve ser utilizado em TODAS as rotas privadas.
    """
    tenant_id = user.tenant_id if hasattr(user, "tenant_id") else user.get("tenant_id")
    role = user.role if hasattr(user, "role") else user.get("role")
    tenant_token = tenant_context.set(str(tenant_id) if tenant_id else None)
    super_admin_token = super_admin_context.set(role == "super_admin")
    try:
        yield user
    finally:
        super_admin_context.reset(super_admin_token)
        tenant_context.reset(tenant_token)
