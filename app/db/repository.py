import logging
from typing import Any, Dict, Generic, Optional, Type, TypeVar
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase

from app.core.middleware.tenant_context import (
    audit_logger,
    super_admin_context,
    tenant_context,
)

ModelType = TypeVar("ModelType", bound=DeclarativeBase)


class BaseRepository(Generic[ModelType]):
    """
    Repositório Base com Isolamento Multi-tenant Automático.
    Previne IDOR injetando o filtro `.where(tenant_id == ...)` silenciosamente.
    """

    def __init__(self, model: Type[ModelType], session: AsyncSession):
        self.model = model
        self.session = session

    def _get_tenant_from_context(self) -> Optional[str]:
        return tenant_context.get()

    def _base_query(self):
        """
        Gera a query inicial com o filtro do tenant ativo, se aplicável.
        """
        query = select(self.model)
        tenant_id = self._get_tenant_from_context()

        # Aplica o isolamento se a tabela possuir tenant_id e houver um tenant no contexto
        if hasattr(self.model, "tenant_id") and tenant_id:
            query = query.where(self.model.tenant_id == tenant_id)

        return query

    def unscoped_query(self, reason: str):
        """
        BYPASS DE SUPER ADMIN.
        Retorna a query completa da tabela, ignorando o isolamento do tenant.
        Obrigatório informar o 'reason' (motivo) para registro em log de auditoria.
        """
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("A non-empty audit reason is required")
        if not super_admin_context.get():
            audit_logger.warning(
                "[AUDIT ALARM] Denied cross-tenant query on %s. Reason: %s",
                self.model.__tablename__, reason,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Operation not permitted",
            )

        current_tenant = self._get_tenant_from_context()
        audit_logger.warning(
            "[AUDIT ALARM] Cross-tenant query executed on %s. "
            "Context Tenant: %s. Reason: %s",
            self.model.__tablename__, current_tenant, reason,
        )
        return select(self.model).execution_options(credly_rls_bypass=True)

    async def get_by_id(self, id: UUID | str) -> ModelType:
        """
        Busca um registro pelo ID garantindo que ele pertence ao tenant ativo.
        """
        query = self._base_query().where(self.model.id == str(id))
        result = await self.session.execute(query)
        obj = result.scalar_one_or_none()

        if not obj:
            # REGRA DE SEGURANÇA: Retornar sempre 404 (Not Found) e nunca 403 (Forbidden)
            # Evita o vazamento da existência do registro (Information Disclosure).
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Register not found."
            )
        return obj

    async def create(self, obj_in: Dict[str, Any] | Any) -> ModelType:
        """
        Cria um registro forçando o uso do tenant_id do token, ignorando payloads maliciosos.
        """
        if not isinstance(obj_in, dict):
            # Assume que é um modelo Pydantic
            obj_in = obj_in.model_dump(exclude_unset=True)

        current_tenant = self._get_tenant_from_context()

        if hasattr(self.model, "tenant_id") and current_tenant:
            payload_tenant = obj_in.get("tenant_id")

            # Se a requisição tentou mandar um tenant_id diferente do token
            if payload_tenant and str(payload_tenant) != str(current_tenant):
                logging.warning(
                    f"[SECURITY] Attempted Tenant Injection. Payload sent: {payload_tenant}. "
                    f"Overwritten by Context Token: {current_tenant}."
                )

            # Força silenciosamente o tenant seguro
            obj_in["tenant_id"] = current_tenant

        db_obj = self.model(**obj_in)
        self.session.add(db_obj)
        await self.session.flush()
        return db_obj

    async def update(self, db_obj: ModelType, obj_in: Dict[str, Any] | Any) -> ModelType:
        """
        Atualiza um registro mantendo a proteção contra injeção de tenant_id.
        """
        if not isinstance(obj_in, dict):
            obj_in = obj_in.model_dump(exclude_unset=True)

        current_tenant = self._get_tenant_from_context()

        # Evita a transferência de registros entre tenants
        if hasattr(self.model, "tenant_id") and "tenant_id" in obj_in:
            if obj_in["tenant_id"] and current_tenant and str(obj_in["tenant_id"]) != str(current_tenant):
                logging.warning(
                    f"[SECURITY] Attempted Tenant Hijack on UPDATE. Payload: {obj_in['tenant_id']}. "
                    f"Ignored."
                )
            # Removemos a chave do payload para não alterar o dono do registro
            obj_in.pop("tenant_id", None)

        for field, value in obj_in.items():
            setattr(db_obj, field, value)

        self.session.add(db_obj)
        await self.session.flush()
        return db_obj

    async def delete(self, id: UUID | str) -> None:
        """
        Remove um registro usando a consulta blindada (garante que pertence ao tenant).
        """
        obj = await self.get_by_id(id) # get_by_id já faz o filtro e levanta 404 se não for do tenant
        await self.session.delete(obj)
        await self.session.flush()
