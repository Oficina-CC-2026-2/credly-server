import logging
from contextvars import ContextVar
from typing import Any, Dict, Optional

from fastapi import Depends

# ContextVar nativa do Python: segura para operações assíncronas concorrentes
tenant_context: ContextVar[Optional[str]] = ContextVar("tenant_context", default=None)

# Logger específico para auditoria de segurança (bypasses do super admin)
audit_logger = logging.getLogger("audit.security")
audit_logger.setLevel(logging.WARNING)

# ==============================================================================
# MOCK - Issue S1-03 (Autenticação JWT)
# ==============================================================================
async def get_current_user_mock() -> Dict[str, Any]:
    """
    Mock do token decodificado para testes do S1-06.
    Retorna o payload que viria do JWT validado.
    """
    return {
        "sub": "b8a8b12f-9b1d-4826-8db7-3d9fc2c4b5d8",
        "tenant_id": "bc715849-43e7-4ffd-9a02-f1d886be6567", # Empresa A
        "role": "admin"
    }

# ==============================================================================
# DEPENDÊNCIA FASTAPI - Injeção do Tenant na ContextVar
# ==============================================================================
async def set_tenant_context(user: Dict[str, Any] = Depends(get_current_user_mock)) -> Dict[str, Any]:
    """
    Middleware/Dependência para extrair o tenant_id do token e injetar no contexto.
    Deve ser utilizado em TODAS as rotas privadas.
    """
    tenant_id = user.get("tenant_id")
    
    # Define o tenant_id na ContextVar para esta requisição atual
    if tenant_id:
        tenant_context.set(str(tenant_id))
    else:
        tenant_context.set(None) # Para super_admin, pode ser nulo
        
    return user
