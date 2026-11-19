"""Worker Celery e pipeline de leitura de comprovantes (S5-01).

Fluxo de cada nota (``process_receipt_ocr``):

1. Busca a nota, a despesa e o catálogo de categorias do tenant (com RLS).
2. Baixa a imagem do Object Storage e marca a nota como ``processando``.
3. Tenta o QR code da NFC-e no portal da SEFAZ do estado emissor (S5-11).
4. Sem QR code utilizável, roda o Tesseract e envia o texto, com CPF mascarado
   (S6-04), ao LLM que estrutura valor, data, CNPJ e categoria (S5-02).
5. Persiste o resultado no MongoDB e no PostgreSQL (S5-03). A despesa fica
   ``validado`` (com a política reavaliada, S5-06) ou ``revisar``.
6. Falhas são repetidas com backoff; após 3 tentativas a nota fica ``falhou``,
   estado que o app mobile exibe como "Leitura falhou" (S5-05).

Regras críticas de privacidade (LGPD):
- Notas fiscais e comprovantes podem conter CPF e nome do colaborador.
- NUNCA registrar texto extraído, bytes/base64 da imagem, object_key ou URLs
  pré-assinadas em logs ou mensagens de erro.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from decimal import Decimal
import io
import json
import logging
import re
from typing import Any, Callable, Protocol
from uuid import UUID

from celery import Celery
from celery.exceptions import MaxRetriesExceededError, Retry
from PIL import Image, ImageEnhance, ImageOps
import pytesseract
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.application.nfce import ExtractionSource, InvoiceExtraction, suggested_expense_fields
from app.core.middleware.tenant_context import tenant_context
from app.core.object_storage import S3ReceiptStorage
from app.db.postgres.models import Expense, ExpenseCategory, Receipt, ReceiptOcrStatus
from app.domain.entities.ocr_validation import (
    CategoryOption,
    FieldConfidence,
    OcrExtractionResult,
    OcrStatus,
)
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


class InvoiceExtractor(Protocol):
    """Contrato do caso de uso da S5-11 (QR code da NFC-e antes do OCR)."""

    def execute(self, image: bytes) -> InvoiceExtraction:
        ...


@dataclass(frozen=True)
class ReceiptContext:
    """Dados da nota necessários ao pipeline. Nunca contém texto ou imagem."""

    tenant_id: UUID
    expense_id: UUID
    object_key: str
    typed_amount: Decimal
    expense_category_id: UUID
    categories: tuple[CategoryOption, ...]


_enqueued_jobs: list[dict[str, Any]] = []
_enqueued_receipt_ids: set[str] = set()
_failure_counts: dict[str, int] = {}
_receipt_tenants: dict[str, str] = {}

_custom_session_factory: async_sessionmaker[AsyncSession] | None = None
_custom_storage: Any = None
_custom_redis_client: Any = None
_custom_extractor: Callable[[bytes], str] | None = None
_custom_llm_provider: Any = None
_custom_ocr_collection: Any = None
_custom_invoice_extractor_factory: Callable[[Callable[[bytes], Any]], InvoiceExtractor | None] | None = None
_worker_session_factory: async_sessionmaker[AsyncSession] | None = None


def configure_ocr_worker(
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    storage: Any = None,
    redis_client: Any = None,
    extractor: Callable[[bytes], str] | None = None,
    llm_provider: Any = None,
    ocr_collection: Any = None,
    invoice_extractor_factory: Callable[[Callable[[bytes], Any]], InvoiceExtractor | None] | None = None,
) -> None:
    """Permite injetar dependências em testes sem acoplar às conexões globais.

    ``invoice_extractor_factory`` recebe a função de OCR (Tesseract) e devolve o
    caso de uso da S5-11; devolver ``None`` desliga a leitura do QR code.
    """
    global _custom_session_factory, _custom_storage, _custom_redis_client, _custom_extractor
    global _custom_llm_provider, _custom_ocr_collection, _custom_invoice_extractor_factory
    _custom_session_factory = session_factory
    _custom_storage = storage
    _custom_redis_client = redis_client
    _custom_extractor = extractor
    _custom_llm_provider = llm_provider
    _custom_ocr_collection = ocr_collection
    _custom_invoice_extractor_factory = invoice_extractor_factory


def reset_ocr_worker_state() -> None:
    """Limpa estado em memória entre testes."""
    configure_ocr_worker()
    _enqueued_jobs.clear()
    _enqueued_receipt_ids.clear()
    _failure_counts.clear()
    _receipt_tenants.clear()


def get_enqueued_jobs() -> list[dict[str, Any]]:
    """Retorna cópia dos jobs enfileirados (apenas metadados seguros)."""
    return list(_enqueued_jobs)


def _get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Sessões do worker.

    Cada tarefa roda em um event loop novo (``asyncio.run``). Um pool de conexões
    asyncpg criado em outro loop quebraria na segunda tarefa, por isso o worker
    usa ``NullPool`` e reaproveita os hooks de RLS da API.
    """
    global _worker_session_factory
    if _custom_session_factory is not None:
        return _custom_session_factory
    if _worker_session_factory is None:
        from app.db import session as db_session

        engine = create_async_engine(get_settings().async_database_url, poolclass=NullPool)
        if engine.dialect.name == "postgresql":
            event.listen(engine.sync_engine, "checkout", db_session.receive_checkout)
            event.listen(engine.sync_engine, "checkin", db_session.receive_checkin)
        _worker_session_factory = async_sessionmaker(engine, expire_on_commit=False)
    return _worker_session_factory


def _get_storage() -> S3ReceiptStorage:
    if _custom_storage is not None:
        return _custom_storage
    app_settings = get_settings()
    return S3ReceiptStorage(
        endpoint=app_settings.object_storage_internal_endpoint or app_settings.object_storage_endpoint,
        access_key=app_settings.object_storage_access_key,
        secret_key=app_settings.object_storage_secret_key.get_secret_value(),
        bucket=app_settings.object_storage_bucket,
        region=app_settings.object_storage_region,
        expires_in=app_settings.receipt_url_ttl_seconds,
        max_size_bytes=app_settings.receipt_max_size_bytes,
    )


def _get_llm_provider() -> Any:
    if _custom_llm_provider is not None:
        return _custom_llm_provider
    from app.infrastructure.services.llm_provider import OpenAICompatibleLLMProvider

    return OpenAICompatibleLLMProvider.from_settings(get_settings())


def _ocr_function() -> Callable[[bytes], str]:
    return _custom_extractor if _custom_extractor is not None else extract_text


def _build_invoice_extractor(ocr_function: Callable[[bytes], Any]) -> InvoiceExtractor | None:
    if _custom_invoice_extractor_factory is not None:
        return _custom_invoice_extractor_factory(ocr_function)
    try:
        from app.infrastructure.nfce.extract_invoice_factory import create_extract_invoice
    except ImportError:
        logger.warning("NFC-e QR code reading unavailable (OpenCV missing); using OCR only")
        return None
    return create_extract_invoice(ocr_function)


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


def enqueue_receipt_ocr(
    receipt_id: UUID | str,
    *,
    tenant_id: UUID | str | None = None,
    ocr_status: ReceiptOcrStatus | str = ReceiptOcrStatus.pendente,
    redis_client: Any = None,
    force: bool = False,
) -> dict[str, Any] | None:
    """Enfileira um job de OCR quando o Receipt é criado com ocr_status = pendente.

    O ``tenant_id`` segue no payload da tarefa: o worker roda em outro processo e
    precisa dele para abrir a sessão com o RLS do tenant correto.
    """
    status_value = (
        ocr_status.value if isinstance(ocr_status, ReceiptOcrStatus) else str(ocr_status)
    )
    if status_value != ReceiptOcrStatus.pendente.value:
        return None

    str_receipt_id = str(receipt_id)
    str_tenant_id = str(tenant_id) if tenant_id is not None else None
    if str_tenant_id is not None:
        _receipt_tenants[str_receipt_id] = str_tenant_id

    if not force and str_receipt_id in _enqueued_receipt_ids:
        return {"receipt_id": str_receipt_id, "ocr_status": status_value}

    job_payload: dict[str, Any] = {
        "receipt_id": str_receipt_id,
        "tenant_id": str_tenant_id,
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
        process_receipt_ocr.delay(str_receipt_id, str_tenant_id)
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
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    # Caso chamado de dentro de um loop já ativo em testes assíncronos:
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(asyncio.run, coro)
        return future.result()


class _TenantScope:
    """Define o tenant da nota no contexto usado pelos hooks de RLS."""

    def __init__(self, receipt_uuid: UUID) -> None:
        self._tenant = _receipt_tenants.get(str(receipt_uuid))
        self._token: Any = None

    def __enter__(self) -> None:
        if self._tenant:
            self._token = tenant_context.set(self._tenant)

    def __exit__(self, *exc: object) -> None:
        if self._token is not None:
            tenant_context.reset(self._token)


async def _fetch_receipt_context(
    session_factory: async_sessionmaker[AsyncSession],
    receipt_uuid: UUID,
) -> ReceiptContext | None:
    with _TenantScope(receipt_uuid):
        async with session_factory() as session:
            row = (
                await session.execute(
                    select(Receipt, Expense)
                    .join(Expense, Expense.id == Receipt.expense_id)
                    .where(Receipt.id == receipt_uuid)
                )
            ).one_or_none()
            if row is None:
                return None
            receipt, expense = row
            _receipt_tenants[str(receipt_uuid)] = str(receipt.tenant_id)
            categories = (
                await session.scalars(
                    select(ExpenseCategory).where(
                        ExpenseCategory.tenant_id == receipt.tenant_id,
                        ExpenseCategory.active.is_(True),
                    )
                )
            ).all()
            return ReceiptContext(
                tenant_id=receipt.tenant_id,
                expense_id=expense.id,
                object_key=receipt.object_key,
                typed_amount=expense.amount,
                expense_category_id=expense.category_id,
                categories=tuple(CategoryOption(id=str(c.id), name=c.name) for c in categories),
            )


async def _update_receipt_status(
    session_factory: async_sessionmaker[AsyncSession],
    receipt_uuid: UUID,
    new_status: ReceiptOcrStatus,
) -> None:
    """Muda o estado da nota apenas enquanto a leitura ainda não terminou."""
    with _TenantScope(receipt_uuid):
        async with session_factory() as session:
            receipt = await session.scalar(select(Receipt).where(Receipt.id == receipt_uuid))
            if receipt is None or receipt.ocr_status not in (
                ReceiptOcrStatus.pendente,
                ReceiptOcrStatus.processando,
            ):
                return
            receipt.ocr_status = new_status
            await session.commit()


def _empty_text_result(model_name: str) -> OcrExtractionResult:
    """Tesseract não leu nada: a despesa vai para revisão sem chamar o LLM."""
    return OcrExtractionResult(
        amount=None,
        expense_date=None,
        issuer_cnpj=None,
        suggested_category_id=None,
        suggested_category_name=None,
        ocr_status=OcrStatus.REVISAR.value,
        overall_confidence=0.0,
        field_confidence=FieldConfidence(0.0, 0.0, 0.0, 0.0),
        alerts=["texto_ocr_vazio"],
        llm_model=model_name,
        latency_ms=0,
        sanitized_ocr_text="",
        sanitized_raw_json={},
    )


def _extract_with_llm(raw_text: str, context: ReceiptContext, settings: Settings) -> OcrExtractionResult:
    """S5-02: CPF mascarado (S6-04) antes do LLM, validação e calibração da confiança."""
    from app.application.use_cases.ocr_extraction import ExtractReceiptOcrUseCase

    provider = _get_llm_provider()
    if not raw_text or not raw_text.strip():
        return _empty_text_result(getattr(provider, "model_name", "desconhecido"))
    return ExtractReceiptOcrUseCase(
        provider, confidence_threshold=settings.ocr_confidence_threshold
    ).execute(
        raw_ocr_text=raw_text,
        available_categories=list(context.categories),
        typed_amount=float(context.typed_amount),
    )


async def _persist_result(
    session_factory: async_sessionmaker[AsyncSession],
    receipt_uuid: UUID,
    context: ReceiptContext,
    extraction: InvoiceExtraction,
    llm_result: OcrExtractionResult | None,
    settings: Settings,
) -> str:
    """S5-03: grava o documento no MongoDB e aplica o resultado no PostgreSQL."""
    from app.db.mongo.collections import MongoReceiptOcrCollection
    from app.modules.expenses.ocr import (
        OcrExtraction,
        ReceiptOcrResult,
        persist_extracted_receipt_ocr,
        persist_receipt_ocr,
    )

    mongo_client = None
    collection = _custom_ocr_collection
    if collection is None:
        # Cliente criado no loop desta tarefa e fechado ao final (Motor é ligado ao loop).
        from motor.motor_asyncio import AsyncIOMotorClient

        mongo_client = AsyncIOMotorClient(
            settings.mongo_url.get_secret_value(), serverSelectionTimeoutMS=2000
        )
        collection = MongoReceiptOcrCollection(
            mongo_client[settings.mongo_db]["receipt_ocr_results"]
        )

    try:
        if extraction.source == ExtractionSource.QR_CODE and extraction.invoice is not None:
            invoice = extraction.invoice
            fields = suggested_expense_fields(invoice)
            # A NFC-e não informa categoria: mantém a escolhida pelo colaborador.
            result = ReceiptOcrResult(
                tenant_id=context.tenant_id,
                receipt_id=receipt_uuid,
                object_key=context.object_key,
                ocr_text=f"NFC-e lida no portal da SEFAZ ({invoice.state})",
                llm_response={
                    "fonte": "sefaz_qrcode",
                    "uf": invoice.state,
                    "chave_acesso": invoice.access_key,
                    "cnpj_emissor": invoice.issuer.cnpj,
                    "valor_total": str(invoice.total),
                    "emitida_em": invoice.issued_at.isoformat() if invoice.issued_at else None,
                },
                extraction=OcrExtraction(
                    amount=fields["amount"],
                    category_id=context.expense_category_id,
                    expense_date=fields["expense_date"],
                    confidence=fields["confidence"],
                ),
                requires_review=fields["amount"] is None,
            )
            return await persist_receipt_ocr(
                result,
                minimum_confidence=Decimal(str(settings.ocr_confidence_threshold)),
                sessions=session_factory,
                collection=collection,
            )

        assert llm_result is not None
        return await persist_extracted_receipt_ocr(
            llm_result,
            tenant_id=context.tenant_id,
            receipt_id=receipt_uuid,
            object_key=context.object_key,
            settings=settings,
            sessions=session_factory,
            collection=collection,
        )
    finally:
        if mongo_client is not None:
            mongo_client.close()


def _read_receipt(image_bytes: bytes) -> InvoiceExtraction:
    """S5-11: QR code da NFC-e primeiro; Tesseract apenas quando ele não serve."""
    ocr_function = _ocr_function()
    invoice_extractor = _build_invoice_extractor(ocr_function)
    if invoice_extractor is None:
        return InvoiceExtraction(source=ExtractionSource.OCR, ocr_result=ocr_function(image_bytes))
    return invoice_extractor.execute(image_bytes)


def _mark_failed(session_factory: async_sessionmaker[AsyncSession], receipt_uuid: UUID) -> None:
    _run_async(_update_receipt_status(session_factory, receipt_uuid, ReceiptOcrStatus.falhou))


@celery_app.task(
    bind=True,
    name="ocr.process_receipt",
    max_retries=MAX_OCR_ATTEMPTS,
    default_retry_delay=5,
)
def process_receipt_ocr(self: Any, receipt_id: str, tenant_id: str | None = None) -> dict[str, str]:
    """Lê a nota (SEFAZ ou Tesseract + LLM) e persiste o resultado na despesa.

    Em caso de falha, realiza retry com backoff; após 3 tentativas, ocr_status = falhou.
    """
    str_receipt_id = str(receipt_id)
    receipt_uuid = UUID(str_receipt_id)
    if tenant_id:
        _receipt_tenants[str_receipt_id] = str(tenant_id)
    session_factory = _get_session_factory()
    settings = get_settings()

    context = _run_async(_fetch_receipt_context(session_factory, receipt_uuid))
    if context is None:
        logger.warning(
            "Receipt %s not found for OCR processing",
            str_receipt_id,
            extra={"receipt_id": str_receipt_id},
        )
        return {"receipt_id": str_receipt_id, "ocr_status": "nao_encontrado"}

    celery_retries = int(getattr(self.request, "retries", 0) or 0)

    try:
        image_bytes = _get_storage().download_receipt(context.tenant_id, context.object_key)
        _run_async(
            _update_receipt_status(session_factory, receipt_uuid, ReceiptOcrStatus.processando)
        )

        extraction = _read_receipt(image_bytes)
        llm_result = None
        if extraction.source == ExtractionSource.OCR:
            llm_result = _extract_with_llm(str(extraction.ocr_result or ""), context, settings)

        outcome = _run_async(
            _persist_result(session_factory, receipt_uuid, context, extraction, llm_result, settings)
        )
        _failure_counts.pop(str_receipt_id, None)

        if outcome == "ignored":
            logger.info(
                "OCR result ignored for receipt %s (state changed meanwhile)",
                str_receipt_id,
                extra={"receipt_id": str_receipt_id},
            )
            return {"receipt_id": str_receipt_id, "ocr_status": "ignorado", "source": extraction.source.value}

        logger.info(
            "OCR completed for receipt %s via %s%s",
            str_receipt_id,
            extraction.source.value,
            f" (fallback: {extraction.fallback_reason.value})" if extraction.fallback_reason else "",
            extra={"receipt_id": str_receipt_id, "ocr_status": ReceiptOcrStatus.concluido.value},
        )
        return {
            "receipt_id": str_receipt_id,
            "ocr_status": ReceiptOcrStatus.concluido.value,
            "source": extraction.source.value,
        }

    except Exception as exc:
        consecutive_failures = _failure_counts.get(str_receipt_id, 0) + 1
        _failure_counts[str_receipt_id] = consecutive_failures
        current_attempt = max(celery_retries + 1, consecutive_failures)

        if celery_retries >= self.max_retries or current_attempt >= MAX_OCR_ATTEMPTS:
            _mark_failed(session_factory, receipt_uuid)
            _failure_counts.pop(str_receipt_id, None)
            logger.error(
                "OCR failed permanently for receipt %s after %d attempts (%s)",
                str_receipt_id,
                current_attempt,
                type(exc).__name__,
                extra={
                    "receipt_id": str_receipt_id,
                    "attempts": current_attempt,
                    "ocr_status": ReceiptOcrStatus.falhou.value,
                    "error_type": type(exc).__name__,
                },
            )
            return {"receipt_id": str_receipt_id, "ocr_status": ReceiptOcrStatus.falhou.value}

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
            _mark_failed(session_factory, receipt_uuid)
            return {"receipt_id": str_receipt_id, "ocr_status": ReceiptOcrStatus.falhou.value}
        except Retry:
            raise
