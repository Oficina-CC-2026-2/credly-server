"""Worker Celery e pipeline de OCR assíncrono para comprovantes (S5-01).

Regras críticas de privacidade (LGPD):
- Notas fiscais e comprovantes podem conter CPF e nome do colaborador.
- NUNCA registrar texto extraído, bytes/base64 da imagem, object_key ou URLs
  pré-assinadas em logs ou mensagens de erro.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import io
import json
import logging
import re
from typing import Any, Callable
from uuid import UUID, uuid4

from celery import Celery
from celery.exceptions import MaxRetriesExceededError, Retry
from PIL import Image, ImageEnhance, ImageOps
import pytesseract
from redis import Redis as SyncRedis
from redis.exceptions import RedisError
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from app.application.nfce import (
    ExtractInvoice,
    ExtractionSource,
    InvoiceExtraction,
    suggested_expense_fields,
)
from app.core.middleware.tenant_context import tenant_context
from app.core.object_storage import S3ReceiptStorage
from app.db.postgres.models import Receipt, ReceiptOcrStatus
from app.infrastructure.nfce.extract_invoice_factory import create_extract_invoice
from app.infrastructure.settings import Settings, get_settings

OCR_QUEUE_KEY = "ocr:receipt_jobs"
MAX_OCR_ATTEMPTS = 3

_CPF_PATTERN = re.compile(r"\b\d{3}\.?\d{3}\.?\d{3}-?\d{2}\b")
_PRESIGNED_URL_PATTERN = re.compile(r"https?://[^\s\"']*X-Amz-Signature=[^\s\"']*", re.IGNORECASE)
_OBJECT_KEY_PATTERN = re.compile(
    r"[0-9a-fA-F-]{32,36}/receipts/[^\s\"']+"
)


class LgpdSanitizingFilter(logging.Filter):
    """Remove qualquer dado sensível (CPF, URL assinada, chave ou texto de nota) dos logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        sanitized = _CPF_PATTERN.sub("[REDACTED_CPF]", msg)
        sanitized = _PRESIGNED_URL_PATTERN.sub("[REDACTED_URL]", sanitized)
        sanitized = _OBJECT_KEY_PATTERN.sub("[REDACTED_OBJECT_KEY]", sanitized)
        if sanitized != msg:
            record.msg = sanitized
            record.args = ()
        for blocked_attr in ("extracted_text", "raw_text", "image_bytes", "object_key", "url"):
            if hasattr(record, blocked_attr):
                setattr(record, blocked_attr, "[REDACTED_LGPD]")
        return True


logger = logging.getLogger("app.modules.ocr")
logger.addFilter(LgpdSanitizingFilter())


def _build_celery_app(settings: Settings | None = None) -> Celery:
    app_settings = settings or get_settings()
    redis_url = app_settings.redis_url.get_secret_value()
    app = Celery(
        "credly_ocr",
        broker=redis_url,
        backend=redis_url,
        include=["app.modules.ocr.worker", "app.modules.analytics.worker"],
    )
    app.conf.update(
        task_serializer="json",
        accept_content=["json"],
        result_serializer="json",
        timezone="UTC",
        enable_utc=True,
        task_ignore_result=True,
        task_acks_late=True,
        task_publish_retry=False,
        broker_connection_timeout=0.2,
        broker_connection_retry_on_startup=False,
        broker_transport_options={
            "max_retries": 0,
            "socket_connect_timeout": 0.2,
            "socket_timeout": 0.2,
        },
    )
    return app


celery_app = _build_celery_app()


class InMemoryOcrDocumentStore:
    """Armazenamento em memória para o resultado bruto do OCR em testes/dev."""

    def __init__(self) -> None:
        self.documents: dict[str, dict[str, Any]] = {}

    def save(
        self,
        *,
        receipt_id: UUID | str,
        tenant_id: UUID | str,
        expense_id: UUID | str,
        extracted_text: str,
    ) -> str:
        doc_id = str(uuid4())
        self.documents[doc_id] = {
            "_id": doc_id,
            "receipt_id": str(receipt_id),
            "tenant_id": str(tenant_id),
            "expense_id": str(expense_id),
            "extracted_text": extracted_text,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        return doc_id

    def get(self, doc_id: str) -> dict[str, Any] | None:
        return self.documents.get(doc_id)


_ocr_document_store = InMemoryOcrDocumentStore()
_enqueued_jobs: list[dict[str, Any]] = []
_enqueued_receipt_ids: set[str] = set()
_failure_counts: dict[str, int] = {}
_receipt_tenants: dict[str, str] = {}

_custom_session_factory: async_sessionmaker[AsyncSession] | None = None
_custom_storage: Any = None
_custom_redis_client: Any = None
_custom_extractor: Callable[[bytes], str] | None = None
_custom_invoice_extractor: ExtractInvoice | None = None
_custom_ocr_collection: Any = None
_default_invoice_extractor: ExtractInvoice | None = None


def configure_ocr_worker(
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    storage: Any = None,
    redis_client: Any = None,
    extractor: Callable[[bytes], str] | None = None,
    invoice_extractor: ExtractInvoice | None = None,
    ocr_collection: Any = None,
) -> None:
    """Permite injetar dependências em testes sem acoplar às conexões globais."""
    global _custom_session_factory, _custom_storage, _custom_redis_client, _custom_extractor
    global _custom_invoice_extractor, _custom_ocr_collection
    _custom_session_factory = session_factory
    _custom_storage = storage
    _custom_redis_client = redis_client
    _custom_extractor = extractor
    _custom_invoice_extractor = invoice_extractor
    _custom_ocr_collection = ocr_collection


def reset_ocr_worker_state() -> None:
    """Limpa estado em memória entre testes."""
    global _custom_session_factory, _custom_storage, _custom_redis_client, _custom_extractor
    global _custom_invoice_extractor, _custom_ocr_collection
    _custom_session_factory = None
    _custom_storage = None
    _custom_redis_client = None
    _custom_extractor = None
    _custom_invoice_extractor = None
    _custom_ocr_collection = None
    _enqueued_jobs.clear()
    _enqueued_receipt_ids.clear()
    _failure_counts.clear()
    _receipt_tenants.clear()
    _ocr_document_store.documents.clear()


def get_enqueued_jobs() -> list[dict[str, Any]]:
    """Retorna cópia dos jobs enfileirados (apenas metadados seguros)."""
    return list(_enqueued_jobs)


def get_ocr_document_store() -> InMemoryOcrDocumentStore:
    return _ocr_document_store


def _get_session_factory() -> async_sessionmaker[AsyncSession]:
    if _custom_session_factory is not None:
        return _custom_session_factory
    from app.db.session import async_session_factory

    return async_session_factory


def _get_storage() -> S3ReceiptStorage:
    if _custom_storage is not None:
        return _custom_storage
    app_settings = get_settings()
    return S3ReceiptStorage(
        endpoint=app_settings.object_storage_endpoint,
        access_key=app_settings.object_storage_access_key,
        secret_key=app_settings.object_storage_secret_key.get_secret_value(),
        bucket=app_settings.object_storage_bucket,
        region=app_settings.object_storage_region,
        expires_in=app_settings.receipt_url_ttl_seconds,
        max_size_bytes=app_settings.receipt_max_size_bytes,
    )


def preprocess_image(
    image_input: bytes | bytearray | Image.Image,
    *,
    contrast_factor: float = 2.0,
) -> Image.Image:
    """Pré-processa a imagem da nota convertendo para escala de cinza e aumentando contraste."""
    if contrast_factor <= 0:
        raise ValueError("contrast_factor deve ser positivo")

    if isinstance(image_input, (bytes, bytearray)):
        if not image_input:
            raise ValueError("Imagem vazia para pré-processamento")
        with Image.open(io.BytesIO(image_input)) as opened:
            img = opened.copy()
    elif isinstance(image_input, Image.Image):
        img = image_input.copy()
    else:
        raise TypeError("image_input deve ser bytes ou PIL.Image.Image")

    gray_image = ImageOps.grayscale(img)
    enhancer = ImageEnhance.Contrast(gray_image)
    enhanced_image = enhancer.enhance(contrast_factor)
    return enhanced_image


def extract_text(
    image_input: bytes | bytearray | Image.Image,
    *,
    lang: str = "por+eng",
    contrast_factor: float = 2.0,
) -> str:
    """Aplica o pré-processamento na imagem e extrai o texto via Tesseract OCR."""
    processed_image = preprocess_image(image_input, contrast_factor=contrast_factor)
    try:
        return pytesseract.image_to_string(processed_image, lang=lang)
    except pytesseract.TesseractError:
        return pytesseract.image_to_string(processed_image)


def _run_ocr(image_bytes: bytes) -> str:
    """OCR usado quando a nota não tem QR code utilizável (S5-11)."""
    if _custom_extractor is not None:
        return _custom_extractor(image_bytes)
    return extract_text(image_bytes)


def _get_invoice_extractor() -> ExtractInvoice:
    """Leitura do QR code da NFC-e antes do OCR (S5-11).

    Criada uma vez por processo, porque a criação prepara os portais das 27 SEFAZ.
    """
    global _default_invoice_extractor
    if _custom_invoice_extractor is not None:
        return _custom_invoice_extractor
    if _default_invoice_extractor is None:
        _default_invoice_extractor = create_extract_invoice(_run_ocr)
    return _default_invoice_extractor


def enqueue_receipt_ocr(
    receipt_id: UUID | str,
    *,
    tenant_id: UUID | str | None = None,
    ocr_status: ReceiptOcrStatus | str = ReceiptOcrStatus.pendente,
    redis_client: Any = None,
    force: bool = False,
) -> dict[str, Any] | None:
    """Enfileira um job de OCR no Redis quando o Receipt é criado com ocr_status = pendente."""
    status_value = (
        ocr_status.value if isinstance(ocr_status, ReceiptOcrStatus) else str(ocr_status)
    )
    if status_value != ReceiptOcrStatus.pendente.value:
        return None

    str_receipt_id = str(receipt_id)
    if tenant_id is not None:
        _receipt_tenants[str_receipt_id] = str(tenant_id)

    if not force and str_receipt_id in _enqueued_receipt_ids:
        return {"receipt_id": str_receipt_id, "ocr_status": status_value}

    job_payload = {
        "receipt_id": str_receipt_id,
        "ocr_status": ReceiptOcrStatus.pendente.value,
    }
    _enqueued_receipt_ids.add(str_receipt_id)
    _enqueued_jobs.append(job_payload)

    target_redis = redis_client if redis_client is not None else _custom_redis_client
    if target_redis is not None:
        try:
            target_redis.rpush(OCR_QUEUE_KEY, json.dumps(job_payload))
        except Exception:
            pass

    try:
        process_receipt_ocr.delay(str_receipt_id)
    except Exception:
        # Quando o broker Redis real não está acessível em testes offline,
        # o job permanece registrado sem travar a resposta da API.
        pass

    logger.info(
        "OCR job enqueued for receipt %s",
        str_receipt_id,
        extra={"receipt_id": str_receipt_id},
    )
    return job_payload


@event.listens_for(Session, "after_flush")
def _collect_pending_receipts_on_flush(session: Session, flush_context: Any) -> None:
    """Registra Receipts criados com ocr_status = pendente para enfileirar após o commit."""
    pending: list[tuple[UUID, UUID]] = session.info.setdefault("_pending_ocr_receipts", [])
    for obj in session.new:
        if isinstance(obj, Receipt):
            status_val = obj.ocr_status
            if (
                status_val is None
                or status_val == ReceiptOcrStatus.pendente
                or status_val == "pendente"
            ) and obj.id is not None:
                pending.append((obj.id, obj.tenant_id))


@event.listens_for(Session, "after_commit")
def _enqueue_receipts_after_commit(session: Session) -> None:
    """Enfileira no Redis apenas após confirmação da transação no banco."""
    pending: list[tuple[UUID, UUID]] = session.info.pop("_pending_ocr_receipts", [])
    for receipt_id, tenant_id in pending:
        enqueue_receipt_ocr(
            receipt_id,
            tenant_id=tenant_id,
            ocr_status=ReceiptOcrStatus.pendente,
        )


@event.listens_for(Session, "after_rollback")
def _clear_pending_receipts_on_rollback(session: Session) -> None:
    session.info.pop("_pending_ocr_receipts", None)


def _run_async(coro: Any) -> Any:
    """Executa uma corrotina a partir de contexto síncrono (worker Celery) ou assíncrono."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    # Caso chamado de dentro de um loop já ativo em testes assíncronos:
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(asyncio.run, coro)
        return future.result()


async def _fetch_receipt_info(
    session_factory: async_sessionmaker[AsyncSession],
    receipt_uuid: UUID,
) -> tuple[UUID, UUID, str] | None:
    known_tenant = _receipt_tenants.get(str(receipt_uuid))
    token = tenant_context.set(known_tenant) if known_tenant else None
    try:
        async with session_factory() as session:
            receipt = await session.scalar(select(Receipt).where(Receipt.id == receipt_uuid))
            if receipt is None:
                return None
            _receipt_tenants[str(receipt_uuid)] = str(receipt.tenant_id)
            return receipt.tenant_id, receipt.expense_id, receipt.object_key
    finally:
        if token is not None:
            tenant_context.reset(token)


async def _update_receipt_status(
    session_factory: async_sessionmaker[AsyncSession],
    receipt_uuid: UUID,
    new_status: ReceiptOcrStatus,
    mongo_ref_id: str | None = None,
) -> None:
    known_tenant = _receipt_tenants.get(str(receipt_uuid))
    token = tenant_context.set(known_tenant) if known_tenant else None
    try:
        async with session_factory() as session:
            receipt = await session.scalar(select(Receipt).where(Receipt.id == receipt_uuid))
            if receipt is None:
                return
            receipt.ocr_status = new_status
            if mongo_ref_id is not None:
                receipt.mongo_ref_id = mongo_ref_id
            await session.commit()
    finally:
        if token is not None:
            tenant_context.reset(token)


async def _persist_sefaz_invoice(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: UUID,
    receipt_uuid: UUID,
    object_key: str,
    extraction: InvoiceExtraction,
) -> str:
    """Grava a nota lida na SEFAZ pela persistência da S5-03 (MongoDB + despesa).

    A origem fica registrada em `llm_response`, já que o Tesseract e o LLM não rodaram.
    """
    from app.db.mongo.collections import get_receipt_ocr_collection
    from app.modules.expenses.ocr import ReceiptOcrResult, persist_receipt_ocr

    app_settings = get_settings()
    result = ReceiptOcrResult.model_validate(
        {
            "tenant_id": tenant_id,
            "receipt_id": receipt_uuid,
            "object_key": object_key,
            "ocr_text": "",
            "llm_response": {
                "source": ExtractionSource.QR_CODE.value,
                "access_key": extraction.access_key,
                "state": extraction.state,
            },
            "extraction": suggested_expense_fields(extraction.invoice),
        }
    )
    collection = (
        _custom_ocr_collection
        if _custom_ocr_collection is not None
        else get_receipt_ocr_collection(app_settings)
    )
    return await persist_receipt_ocr(
        result,
        minimum_confidence=Decimal(str(app_settings.ocr_confidence_threshold)),
        sessions=session_factory,
        collection=collection,
    )


@celery_app.task(
    bind=True,
    name="ocr.process_receipt",
    max_retries=MAX_OCR_ATTEMPTS,
    default_retry_delay=5,
)
def process_receipt_ocr(self: Any, receipt_id: str) -> dict[str, str]:
    """Task Celery que baixa a imagem do Object Storage, pré-processa e extrai texto com Tesseract.

    Antes do Tesseract, tenta ler o QR code da NFC-e na SEFAZ (S5-11); se não houver
    QR code utilizável, segue para o OCR.
    Em caso de falha, realiza retry; após 3 tentativas, define ocr_status = erro.
    """
    str_receipt_id = str(receipt_id)
    receipt_uuid = UUID(str_receipt_id)
    session_factory = _get_session_factory()

    receipt_info = _run_async(_fetch_receipt_info(session_factory, receipt_uuid))
    if receipt_info is None:
        logger.warning(
            "Receipt %s not found for OCR processing",
            str_receipt_id,
            extra={"receipt_id": str_receipt_id},
        )
        return {"receipt_id": str_receipt_id, "ocr_status": "nao_encontrado"}

    tenant_id, expense_id, object_key = receipt_info
    celery_retries = int(getattr(self.request, "retries", 0) or 0)

    try:
        storage = _get_storage()
        image_bytes = storage.download_receipt(tenant_id, object_key)
        extraction = _get_invoice_extractor().execute(image_bytes)

        if extraction.source == ExtractionSource.QR_CODE:
            outcome = _run_async(
                _persist_sefaz_invoice(
                    session_factory,
                    tenant_id=tenant_id,
                    receipt_uuid=receipt_uuid,
                    object_key=object_key,
                    extraction=extraction,
                )
            )
            _failure_counts.pop(str_receipt_id, None)
            final_status = (
                "ignorado" if outcome == "ignored" else ReceiptOcrStatus.concluido.value
            )
            logger.info(
                "NFC-e read from SEFAZ for receipt %s (%s)",
                str_receipt_id,
                outcome,
                extra={
                    "receipt_id": str_receipt_id,
                    "ocr_status": final_status,
                    "extraction_source": ExtractionSource.QR_CODE.value,
                },
            )
            return {"receipt_id": str_receipt_id, "ocr_status": final_status}

        extracted_text = extraction.ocr_result

        doc_id = _ocr_document_store.save(
            receipt_id=receipt_uuid,
            tenant_id=tenant_id,
            expense_id=expense_id,
            extracted_text=extracted_text,
        )
        _run_async(
            _update_receipt_status(
                session_factory,
                receipt_uuid,
                ReceiptOcrStatus.concluido,
                mongo_ref_id=doc_id,
            )
        )
        _failure_counts.pop(str_receipt_id, None)
        logger.info(
            "OCR completed for receipt %s",
            str_receipt_id,
            extra={"receipt_id": str_receipt_id, "ocr_status": ReceiptOcrStatus.concluido.value},
        )
        return {"receipt_id": str_receipt_id, "ocr_status": ReceiptOcrStatus.concluido.value}

    except Exception as exc:
        consecutive_failures = _failure_counts.get(str_receipt_id, 0) + 1
        _failure_counts[str_receipt_id] = consecutive_failures
        current_attempt = max(celery_retries + 1, consecutive_failures)

        if celery_retries >= self.max_retries or current_attempt >= MAX_OCR_ATTEMPTS:
            _run_async(
                _update_receipt_status(
                    session_factory,
                    receipt_uuid,
                    ReceiptOcrStatus.erro,
                )
            )
            logger.error(
                "OCR failed permanently for receipt %s after %d attempts (%s)",
                str_receipt_id,
                current_attempt,
                type(exc).__name__,
                extra={
                    "receipt_id": str_receipt_id,
                    "attempts": current_attempt,
                    "ocr_status": ReceiptOcrStatus.erro.value,
                    "error_type": type(exc).__name__,
                },
            )
            return {"receipt_id": str_receipt_id, "ocr_status": ReceiptOcrStatus.erro.value}

        logger.warning(
            "OCR attempt %d failed for receipt %s (%s); scheduling retry",
            current_attempt,
            str_receipt_id,
            type(exc).__name__,
            extra={
                "receipt_id": str_receipt_id,
                "attempt": current_attempt,
                "error_type": type(exc).__name__,
            },
        )
        try:
            raise self.retry(
                exc=exc,
                countdown=self.default_retry_delay * (2 ** celery_retries),
            )
        except MaxRetriesExceededError:
            _run_async(
                _update_receipt_status(
                    session_factory,
                    receipt_uuid,
                    ReceiptOcrStatus.erro,
                )
            )
            return {"receipt_id": str_receipt_id, "ocr_status": ReceiptOcrStatus.erro.value}
        except Retry:
            raise
