"""Dados do titular que moram no MongoDB: texto do OCR e trilhas de auditoria (exportação LGPD).

Duas leituras, sempre filtradas pelo tenant do token:

- resultado do OCR de cada comprovante do titular (collection ``receipt_ocr_results``): o texto
  lido da nota (CPF já mascarado na gravação), a resposta estruturada do leitor e a extração;
- trilhas de auditoria sobre o titular: ``approval_audit`` (decisões sobre as viagens e despesas dele
  e as que ele tomou como aprovador), ``privacy_audit`` (exportações, anonimização e expurgo dele)
  e ``policy_audit`` (alterações de política feitas por ele, se for admin).

Em ``environment=test`` as leituras vêm de listas em memória (as mesmas das trilhas de teste).
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from pymongo.errors import PyMongoError

from app.application.data_export import AUDIT_CAP, ExportSourceUnavailable
from app.db.mongo.collections import (
    _mongo_database,
    _test_approval_audit_collection,
    _test_audit_collection,
    serialize_audit_data,
)
from app.db.mongo.privacy_audit import _test_privacy_audit_collection
from app.infrastructure.settings import Settings

OCR_COLLECTION = "receipt_ocr_results"
_OCR_FIELDS = ("receipt_id", "object_key", "ocr_text", "llm_response", "extraction", "created_at")
_ORIGINS = (
    ("aprovacao", "approval_audit"),
    ("privacidade", "privacy_audit"),
    ("politicas", "policy_audit"),
)


def _ocr_entry(document: dict[str, Any]) -> dict[str, Any]:
    return {
        "texto": document.get("ocr_text"),
        "resposta_do_leitor": document.get("llm_response"),
        "extracao": document.get("extraction"),
        "gravado_em": document.get("created_at"),
    }


def _audit_entry(origin: str, document: dict[str, Any]) -> dict[str, Any]:
    return {
        "origem": origin,
        "data": document.get("data"),
        "acao": document.get("action"),
        "tipo_do_recurso": document.get("resource_type") or ("politica" if origin == "politicas" else None),
        "recurso_id": document.get("resource_id") or document.get("policy_id"),
        "feito_por": document.get("user_id"),
        "motivo": document.get("reason"),
        "antes": document.get("antes"),
        "depois": document.get("depois"),
    }


def _sort_key(entry: dict[str, Any]) -> str:
    value = entry.get("data")
    return value.isoformat() if isinstance(value, datetime) else str(value or "")


def _finish(entries: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    entries.sort(key=_sort_key, reverse=True)
    return [serialize_audit_data(entry) for entry in entries[:AUDIT_CAP]], len(entries) > AUDIT_CAP


class MongoSubjectDocuments:
    """Leitura no MongoDB real (Motor)."""

    def __init__(self, database: Any) -> None:
        self.database = database

    async def receipt_ocr(self, tenant_id: UUID, receipt_ids: Sequence[UUID]) -> dict[str, dict[str, Any]]:
        if not receipt_ids:
            return {}
        query = {"tenant_id": str(tenant_id), "receipt_id": {"$in": [str(item) for item in receipt_ids]}}
        try:
            cursor = self.database[OCR_COLLECTION].find(
                query, projection={"_id": 0, **{field: 1 for field in _OCR_FIELDS}}
            )
            documents = await cursor.to_list(length=len(receipt_ids) + 1)
        except (PyMongoError, TimeoutError):
            raise ExportSourceUnavailable() from None
        return {document["receipt_id"]: _ocr_entry(document) for document in documents}

    async def audit_trail(
        self, tenant_id: UUID, user_id: UUID, resource_ids: Sequence[UUID]
    ) -> tuple[list[dict[str, Any]], bool]:
        tenant, subject = str(tenant_id), str(user_id)
        resources = [str(item) for item in resource_ids]
        filters = {
            "approval_audit": {"$or": [{"resource_id": {"$in": resources}}, {"user_id": subject}]},
            "privacy_audit": {"$or": [{"resource_id": subject}, {"user_id": subject}]},
            "policy_audit": {"user_id": subject},
        }
        entries: list[dict[str, Any]] = []
        try:
            for origin, name in _ORIGINS:
                cursor = (
                    self.database[name]
                    .find({"tenant_id": tenant, **filters[name]}, projection={"_id": 0})
                    .sort("data", -1)
                    .limit(AUDIT_CAP + 1)
                )
                entries.extend(_audit_entry(origin, doc) for doc in await cursor.to_list(length=AUDIT_CAP + 1))
        except (PyMongoError, TimeoutError):
            raise ExportSourceUnavailable() from None
        return _finish(entries)


# Resultados de OCR em memória (ambiente de teste): receipt_id -> documento no formato do Mongo.
_test_receipt_ocr: list[dict[str, Any]] = []


class InMemorySubjectDocuments:
    """Mesmas regras de filtro, sobre as listas em memória do ambiente de teste."""

    async def receipt_ocr(self, tenant_id: UUID, receipt_ids: Sequence[UUID]) -> dict[str, dict[str, Any]]:
        wanted = {str(item) for item in receipt_ids}
        return {
            doc["receipt_id"]: _ocr_entry(doc)
            for doc in _test_receipt_ocr
            if doc["tenant_id"] == str(tenant_id) and doc["receipt_id"] in wanted
        }

    async def audit_trail(
        self, tenant_id: UUID, user_id: UUID, resource_ids: Sequence[UUID]
    ) -> tuple[list[dict[str, Any]], bool]:
        tenant, subject = str(tenant_id), str(user_id)
        resources = {str(item) for item in resource_ids}
        entries = [
            _audit_entry("aprovacao", log) for log in _test_approval_audit_collection.logs
            if log["tenant_id"] == tenant and (log["resource_id"] in resources or log["user_id"] == subject)
        ]
        entries += [
            _audit_entry("privacidade", log) for log in _test_privacy_audit_collection.logs
            if log["tenant_id"] == tenant and subject in (log["resource_id"], log["user_id"])
        ]
        entries += [
            _audit_entry("politicas", log) for log in _test_audit_collection.logs
            if log["tenant_id"] == tenant and log["user_id"] == subject
        ]
        return _finish(entries)


def subject_documents_for(settings: Settings) -> MongoSubjectDocuments | InMemorySubjectDocuments:
    if settings.environment == "test":
        return InMemorySubjectDocuments()
    return MongoSubjectDocuments(_mongo_database(settings))
