import asyncio
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from hashlib import sha256
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from pymongo import ReturnDocument
from pymongo.errors import PyMongoError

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


@runtime_checkable
class ApprovalAuditCollection(Protocol):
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
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        ...


class InMemoryApprovalAuditCollection:
    def __init__(self) -> None:
        self.logs: list[dict[str, Any]] = []

    async def record(self, **fields: Any) -> dict[str, Any]:
        timestamp = fields.pop("data", None) or datetime.now(timezone.utc)
        doc = {
            **fields,
            "user_id": str(fields["user_id"]),
            "tenant_id": str(fields["tenant_id"]),
            "resource_id": str(fields["resource_id"]),
            "data": timestamp.isoformat(),
            "antes": serialize_audit_data(fields["antes"]),
            "depois": serialize_audit_data(fields["depois"]),
        }
        self.logs.append(doc)
        return doc


class MongoApprovalAuditCollection:
    def __init__(self, collection: Any) -> None:
        self.collection = collection

    async def record(self, **fields: Any) -> dict[str, Any]:
        timestamp = fields.pop("data", None) or datetime.now(timezone.utc)
        doc = {
            **fields,
            "user_id": str(fields["user_id"]),
            "tenant_id": str(fields["tenant_id"]),
            "resource_id": str(fields["resource_id"]),
            "data": timestamp,
            "antes": serialize_audit_data(fields["antes"]),
            "depois": serialize_audit_data(fields["depois"]),
        }
        result = await self.collection.insert_one(doc)
        doc["_id"] = str(result.inserted_id)
        return doc


_mongo_clients: dict[str, Any] = {}
_test_audit_collection = InMemoryPolicyAuditCollection()
_test_approval_audit_collection = InMemoryApprovalAuditCollection()


def get_policy_audit_collection(settings: Settings | None = None) -> PolicyAuditCollection:
    """Return the configured MongoDB collection; production never falls back silently."""
    app_settings = settings or get_settings()
    if app_settings.environment == "test":
        return _test_audit_collection

    return MongoPolicyAuditCollection(_mongo_database(app_settings)["policy_audit"])


def _mongo_database(settings: Settings) -> Any:
    from motor.motor_asyncio import AsyncIOMotorClient

    mongo_url = settings.mongo_url.get_secret_value()
    client = _mongo_clients.get(mongo_url)
    if client is None:
        client = AsyncIOMotorClient(mongo_url, serverSelectionTimeoutMS=2000)
        _mongo_clients[mongo_url] = client
    return client[settings.mongo_db]


_CPF = re.compile(r"(?<!\d)\d{3}[.\s]?\d{3}[.\s]?\d{3}[-\s]?\d{2}(?!\d)")


def _redact_cpf(value: Any) -> Any:
    if isinstance(value, str):
        return _CPF.sub("[CPF REDIGIDO]", value)
    if isinstance(value, dict):
        return {
            _redact_cpf(key): "[CPF REDIGIDO]" if key.casefold() == "cpf" else _redact_cpf(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_cpf(item) for item in value]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        digits = str(int(value)) if isinstance(value, int) or value.is_integer() else str(value)
        return "[CPF REDIGIDO]" if _CPF.fullmatch(digits) else value
    return value


class OcrStorageUnavailable(Exception):
    """A gravação ou leitura do resultado do OCR não pôde ser confirmada."""


class MongoReceiptOcrCollection:
    def __init__(self, collection: Any) -> None:
        self.collection = collection

    async def record(
        self,
        *,
        tenant_id: UUID,
        expense_id: UUID,
        receipt_id: UUID,
        object_key: str,
        ocr_text: str,
        llm_response: dict[str, Any],
        extraction: dict[str, Any],
        minimum_confidence: Decimal,
        requires_review: bool,
        expense_snapshot: dict[str, str],
    ) -> dict[str, Any]:
        # A mesma nota/chave sempre reutiliza o primeiro resultado persistido.
        # Assim, reentrega após rollback no Postgres reaplica os dados canônicos.
        identity = f"{tenant_id}/{receipt_id}/{object_key}"
        reference = sha256(identity.encode()).hexdigest()
        scope = {
            "_id": reference,
            "tenant_id": str(tenant_id),
            "expense_id": str(expense_id),
            "receipt_id": str(receipt_id),
            "object_key": object_key,
        }
        document = {
            **scope,
            "ocr_text": _redact_cpf(ocr_text),
            "llm_response": _redact_cpf(llm_response),
            "extraction": extraction,
            "minimum_confidence": str(minimum_confidence),
            "requires_review": requires_review,
            "expense_snapshot": expense_snapshot,
            "created_at": datetime.now(timezone.utc),
        }
        try:
            return await asyncio.wait_for(
                self.collection.find_one_and_update(
                    scope,
                    {"$setOnInsert": document},
                    upsert=True,
                    return_document=ReturnDocument.AFTER,
                    projection={
                        "extraction": 1,
                        "minimum_confidence": 1,
                        "expense_snapshot": 1,
                        "requires_review": 1,
                    },
                ),
                timeout=5,
            )
        except (PyMongoError, TimeoutError):
            raise OcrStorageUnavailable() from None

    async def find_extraction(
        self,
        *,
        reference: str,
        tenant_id: UUID,
        expense_id: UUID,
        receipt_id: UUID,
        object_key: str,
    ) -> dict[str, Any]:
        try:
            document = await asyncio.wait_for(
                self.collection.find_one(
                    {
                        "_id": reference,
                        "tenant_id": str(tenant_id),
                        "expense_id": str(expense_id),
                        "receipt_id": str(receipt_id),
                        "object_key": object_key,
                    },
                    projection={"_id": 0, "extraction": 1},
                ),
                timeout=5,
            )
        except (PyMongoError, TimeoutError):
            raise OcrStorageUnavailable() from None
        if document is None or "extraction" not in document:
            raise OcrStorageUnavailable()
        return document["extraction"]


def get_receipt_ocr_collection(settings: Settings | None = None) -> MongoReceiptOcrCollection:
    database = _mongo_database(settings or get_settings())
    return MongoReceiptOcrCollection(database["receipt_ocr_results"])


def get_approval_audit_collection(
    settings: Settings | None = None,
) -> ApprovalAuditCollection:
    """Trilha de auditoria das decisões de aprovação (S5-08)."""
    app_settings = settings or get_settings()
    if app_settings.environment == "test":
        return _test_approval_audit_collection

    return MongoApprovalAuditCollection(_mongo_database(app_settings)["approval_audit"])
