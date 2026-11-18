"""S6-15 · Trilha de auditoria das ações de privacidade (LGPD).

Segue o mesmo formato da auditoria de aprovação da S5-08 (resource_type /
resource_id / action / reason / antes / depois), numa collection própria
(`privacy_audit`). Fica em arquivo separado de `collections.py` para não
conflitar com as branches que mexem lá.

Regra: o registro NUNCA guarda o dado pessoal apagado. `antes` e `depois`
listam só quais campos mudaram e o estado não pessoal do usuário.
"""
from datetime import datetime, timezone
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from app.db.mongo.collections import _mongo_clients, serialize_audit_data
from app.infrastructure.settings import Settings, get_settings


@runtime_checkable
class PrivacyAuditCollection(Protocol):
    async def record(
        self,
        *,
        user_id: UUID | str,
        tenant_id: UUID | str,
        resource_type: str,
        resource_id: UUID | str,
        action: str,
        reason: str | None,
        antes: dict[str, Any],
        depois: dict[str, Any],
        data: datetime | None = None,
    ) -> dict[str, Any]:
        """Registra uma ação de privacidade executada por `user_id` no tenant."""
        ...

    async def find_by_tenant(self, tenant_id: UUID | str) -> list[dict[str, Any]]:
        """Registros do tenant, do mais recente para o mais antigo."""
        ...


def _documento(fields: dict[str, Any]) -> tuple[dict[str, Any], datetime]:
    timestamp = fields.pop("data", None) or datetime.now(timezone.utc)
    doc = {
        **fields,
        "user_id": str(fields["user_id"]),
        "tenant_id": str(fields["tenant_id"]),
        "resource_id": str(fields["resource_id"]),
        "antes": serialize_audit_data(fields["antes"]),
        "depois": serialize_audit_data(fields["depois"]),
    }
    return doc, timestamp


class InMemoryPrivacyAuditCollection:
    """Implementação em memória para testes."""

    def __init__(self) -> None:
        self.logs: list[dict[str, Any]] = []

    async def record(self, **fields: Any) -> dict[str, Any]:
        doc, timestamp = _documento(fields)
        doc["data"] = timestamp.isoformat()
        self.logs.append(doc)
        return doc

    async def find_by_tenant(self, tenant_id: UUID | str) -> list[dict[str, Any]]:
        return [log for log in reversed(self.logs) if log["tenant_id"] == str(tenant_id)]


class MongoPrivacyAuditCollection:
    def __init__(self, collection: Any) -> None:
        self.collection = collection

    async def record(self, **fields: Any) -> dict[str, Any]:
        doc, timestamp = _documento(fields)
        doc["data"] = timestamp
        result = await self.collection.insert_one(doc)
        doc["_id"] = str(result.inserted_id)
        return doc

    async def find_by_tenant(self, tenant_id: UUID | str) -> list[dict[str, Any]]:
        cursor = self.collection.find({"tenant_id": str(tenant_id)}).sort("data", -1)
        docs = await cursor.to_list(length=100)
        for doc in docs:
            doc["_id"] = str(doc["_id"])
        return docs


_test_privacy_audit_collection = InMemoryPrivacyAuditCollection()


def get_privacy_audit_collection(settings: Settings | None = None) -> PrivacyAuditCollection:
    """Collection configurada; em produção nunca cai em memória sem avisar."""
    app_settings = settings or get_settings()
    if app_settings.environment == "test":
        return _test_privacy_audit_collection

    from motor.motor_asyncio import AsyncIOMotorClient

    mongo_url = app_settings.mongo_url.get_secret_value()
    client = _mongo_clients.get(mongo_url)
    if client is None:
        client = AsyncIOMotorClient(mongo_url, serverSelectionTimeoutMS=2000)
        _mongo_clients[mongo_url] = client
    return MongoPrivacyAuditCollection(client[app_settings.mongo_db]["privacy_audit"])
