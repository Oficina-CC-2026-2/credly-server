"""Portas da retenção para o que mora fora do PostgreSQL: MongoDB e armazenamento de notas.

A tarefa do Celery é síncrona, então o MongoDB é acessado com o pymongo síncrono
(o Motor, usado pela API, fica preso a um event loop). O cliente é criado a cada
execução e fechado ao final.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Protocol

from app.db.mongo.collections import serialize_audit_data

# Collections de auditoria e o campo de data de cada uma.
POLICY_AUDIT = ("policy_audit", "data")
APPROVAL_AUDIT = ("approval_audit", "data")
PRIVACY_AUDIT = ("privacy_audit", "data")
NOTIFICATIONS = ("notifications", "created_at")
OCR_RESULTS = "receipt_ocr_results"
SYSTEM_ACTOR = "sistema:retencao"


class RetentionMongo(Protocol):
    def count_older_than(self, collection: tuple[str, str], cutoff: datetime) -> int: ...
    def delete_older_than(self, collection: tuple[str, str], cutoff: datetime) -> int: ...
    def delete_receipt_ocr(self, tenant_id: str, receipt_id: str, reference: str | None) -> int: ...
    def record_audit(self, **fields: Any) -> None: ...
    def close(self) -> None: ...


def audit_document(**fields: Any) -> dict[str, Any]:
    """Mesmo formato da auditoria de privacidade (app/db/mongo/privacy_audit.py)."""
    return {
        **fields,
        "user_id": str(fields["user_id"]),
        "tenant_id": str(fields["tenant_id"]),
        "resource_id": str(fields["resource_id"]),
        "antes": serialize_audit_data(fields["antes"]),
        "depois": serialize_audit_data(fields["depois"]),
        "data": fields.get("data") or datetime.now(timezone.utc),
    }


class PymongoRetentionMongo:
    def __init__(self, url: str, database: str) -> None:
        from pymongo import MongoClient

        self._client = MongoClient(url, serverSelectionTimeoutMS=3000)
        self._db = self._client[database]

    def count_older_than(self, collection: tuple[str, str], cutoff: datetime) -> int:
        name, field = collection
        return self._db[name].count_documents({field: {"$lt": cutoff}})

    def delete_older_than(self, collection: tuple[str, str], cutoff: datetime) -> int:
        name, field = collection
        return self._db[name].delete_many({field: {"$lt": cutoff}}).deleted_count

    def delete_receipt_ocr(self, tenant_id: str, receipt_id: str, reference: str | None) -> int:
        match: list[dict[str, Any]] = [{"receipt_id": receipt_id}]
        if reference:
            match.append({"_id": reference})
        return self._db[OCR_RESULTS].delete_many(
            {"tenant_id": tenant_id, "$or": match}
        ).deleted_count

    def record_audit(self, **fields: Any) -> None:
        self._db[PRIVACY_AUDIT[0]].insert_one(audit_document(**fields))

    def close(self) -> None:
        self._client.close()


class InMemoryRetentionMongo:
    """Para testes e para o ambiente ``test`` (sem MongoDB): mesmas regras, listas em memória."""

    def __init__(self) -> None:
        self.collections: dict[str, list[dict[str, Any]]] = {}
        self.ocr_results: list[dict[str, Any]] = []
        self.audit: list[dict[str, Any]] = []

    def _old(self, collection: tuple[str, str], cutoff: datetime) -> list[dict[str, Any]]:
        name, field = collection
        return [doc for doc in self.collections.get(name, []) if doc[field] < cutoff]

    def count_older_than(self, collection: tuple[str, str], cutoff: datetime) -> int:
        return len(self._old(collection, cutoff))

    def delete_older_than(self, collection: tuple[str, str], cutoff: datetime) -> int:
        old = self._old(collection, cutoff)
        name = collection[0]
        self.collections[name] = [doc for doc in self.collections.get(name, []) if doc not in old]
        return len(old)

    def delete_receipt_ocr(self, tenant_id: str, receipt_id: str, reference: str | None) -> int:
        keep = [
            doc for doc in self.ocr_results
            if not (doc["tenant_id"] == tenant_id
                    and (doc.get("receipt_id") == receipt_id or (reference and doc.get("_id") == reference)))
        ]
        removed = len(self.ocr_results) - len(keep)
        self.ocr_results = keep
        return removed

    def record_audit(self, **fields: Any) -> None:
        self.audit.append(audit_document(**fields))

    def close(self) -> None:
        pass


_test_mongo = InMemoryRetentionMongo()


def retention_mongo_for(settings: Any) -> RetentionMongo:
    if settings.environment == "test":
        return _test_mongo
    return PymongoRetentionMongo(settings.mongo_url.get_secret_value(), settings.mongo_db)
