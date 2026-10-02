from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from app.infrastructure.settings import Settings, get_settings


def serialize_audit_data(obj: Any) -> Any:
    """Serializa recursivamente UUID, Decimal, date e datetime para tipos primitivos."""
    if obj is None:
        return None
    if isinstance(obj, dict):
        return {str(k): serialize_audit_data(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [serialize_audit_data(item) for item in obj]
    if isinstance(obj, UUID):
        return str(obj)
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, date) and not isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, datetime):
        return obj.isoformat()
    return obj


@runtime_checkable
class PolicyAuditCollection(Protocol):
    async def record(
        self,
        *,
        user_id: UUID | str,
        tenant_id: UUID | str,
        policy_id: UUID | str,
        action: str,
        antes: dict[str, Any] | None = None,
        depois: dict[str, Any] | None = None,
        data: datetime | None = None,
    ) -> dict[str, Any]:
        """Registra um log de auditoria de alteração de política."""
        ...

    async def find_by_tenant(
        self, tenant_id: UUID | str, policy_id: UUID | str | None = None
    ) -> list[dict[str, Any]]:
        """Retorna a lista de logs de auditoria do tenant ordenados cronologicamente (decrescente)."""
        ...


class InMemoryPolicyAuditCollection:
    """Implementação em memória para testes e fallback sem dependência externa."""

    def __init__(self) -> None:
        self.logs: list[dict[str, Any]] = []

    async def record(
        self,
        *,
        user_id: UUID | str,
        tenant_id: UUID | str,
        policy_id: UUID | str,
        action: str,
        antes: dict[str, Any] | None = None,
        depois: dict[str, Any] | None = None,
        data: datetime | None = None,
    ) -> dict[str, Any]:
        ts = data or datetime.now(timezone.utc)
        doc = {
            "user_id": str(user_id),
            "tenant_id": str(tenant_id),
            "policy_id": str(policy_id),
            "action": action,
            "data": ts.isoformat() if isinstance(ts, datetime) else str(ts),
            "antes": serialize_audit_data(antes),
            "depois": serialize_audit_data(depois),
        }
        self.logs.append(doc)
        return doc

    async def find_by_tenant(
        self, tenant_id: UUID | str, policy_id: UUID | str | None = None
    ) -> list[dict[str, Any]]:
        str_tenant = str(tenant_id)
        str_policy = str(policy_id) if policy_id is not None else None
        results = [
            log
            for log in self.logs
            if log["tenant_id"] == str_tenant
            and (str_policy is None or log["policy_id"] == str_policy)
        ]
        return list(reversed(results))


class MongoPolicyAuditCollection:
    """Implementação oficial da collection de auditoria conectada ao MongoDB via motor."""

    def __init__(self, collection: Any) -> None:
        self.collection = collection

    async def record(
        self,
        *,
        user_id: UUID | str,
        tenant_id: UUID | str,
        policy_id: UUID | str,
        action: str,
        antes: dict[str, Any] | None = None,
        depois: dict[str, Any] | None = None,
        data: datetime | None = None,
    ) -> dict[str, Any]:
        ts = data or datetime.now(timezone.utc)
        doc = {
            "user_id": str(user_id),
            "tenant_id": str(tenant_id),
            "policy_id": str(policy_id),
            "action": action,
            "data": ts,
            "antes": serialize_audit_data(antes),
            "depois": serialize_audit_data(depois),
        }
        result = await self.collection.insert_one(doc)
        doc["_id"] = str(result.inserted_id)
        return doc

    async def find_by_tenant(
        self, tenant_id: UUID | str, policy_id: UUID | str | None = None
    ) -> list[dict[str, Any]]:
        query: dict[str, Any] = {"tenant_id": str(tenant_id)}
        if policy_id is not None:
            query["policy_id"] = str(policy_id)
        cursor = self.collection.find(query).sort("data", -1)
        docs = await cursor.to_list(length=100)
        for doc in docs:
            if "_id" in doc:
                doc["_id"] = str(doc["_id"])
        return docs


_shared_in_memory_audit: InMemoryPolicyAuditCollection = InMemoryPolicyAuditCollection()


def get_policy_audit_collection(settings: Settings | None = None) -> PolicyAuditCollection:
    """Retorna a collection de auditoria (MongoDB oficial com fallback para in-memory)."""
    app_settings = settings or get_settings()
    try:
        from motor.motor_asyncio import AsyncIOMotorClient  # type: ignore

        client = AsyncIOMotorClient(
            app_settings.mongo_url.get_secret_value(),
            serverSelectionTimeoutMS=2000,
        )
        database = client[app_settings.mongo_db]
        return MongoPolicyAuditCollection(database["policy_audit"])
    except Exception:
        return _shared_in_memory_audit
