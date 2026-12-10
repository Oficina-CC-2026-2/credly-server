"""Rotas sintéticas só para os testes de RBAC (S1-05).

Ficam em tests/ de propósito: a aplicação nunca as registra. Os testes as incluem
em instâncias próprias do FastAPI, então elas não existem na API nem no OpenAPI.
"""
from fastapi import APIRouter, Depends
from typing import Dict, Any

from app.core.middleware.rbac import require_role

router = APIRouter(prefix="/test-s1-05", tags=["Teste Issue S1-05 (RBAC)"])

@router.get("/colaborador")
async def route_colaborador(user: Dict[str, Any] = Depends(require_role(["colaborador"]))):
    return {"msg": "Acesso liberado colaborador", "user": user}

@router.get("/admin")
async def route_admin(user: Dict[str, Any] = Depends(require_role(["admin"]))):
    return {"msg": "Acesso liberado gestor", "user": user}

@router.get("/financeiro")
async def route_financeiro(user: Dict[str, Any] = Depends(require_role(["financeiro"]))):
    return {"msg": "Acesso liberado financeiro", "user": user}

@router.get("/super-admin")
async def route_super_admin(user: Dict[str, Any] = Depends(require_role(["super_admin"]))):
    return {"msg": "Acesso liberado super admin", "user": user}
