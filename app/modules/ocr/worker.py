"""Worker Celery e pipeline de leitura de comprovantes (S5-01).

Fluxo de cada nota (``process_receipt_ocr``):

1. Busca a nota, a despesa e o catálogo de categorias do tenant (com RLS).
2. Baixa a imagem do Object Storage e marca a nota como ``processando``.
3. Tenta o QR code da NFC-e no portal da SEFAZ do estado emissor (S5-11).
4. Sem QR code utilizável, roda o Tesseract (modo ``--psm`` configurável, com modos de
   reserva quando a leitura não acha o total) e envia o texto, com CPF mascarado (S6-04), ao
   LLM que estrutura valor, data, CNPJ e categoria (S5-02). O valor só vale se aparecer no
   texto do OCR. PDF: texto embutido primeiro; sem ele, as páginas são rasterizadas e lidas.
5. Persiste o resultado no MongoDB e no PostgreSQL (S5-03). A despesa fica
   ``validado`` (com a política reavaliada, S5-06) ou ``revisar``.
6. Falhas são repetidas com backoff; após 3 tentativas a nota fica ``falhou``,
   estado que o app mobile exibe como "Leitura falhou" (S5-05). PDF ilegível falha na hora.
7. Job perdido (broker fora do ar, worker morto): a nota segue ``pendente``/``processando`` e a
   tarefa periódica ``ocr.requeue_stalled_receipts`` (Celery Beat) a reenfileira; passado o limite
   de tentativas, ela vira ``falhou``.

Regras críticas de privacidade (LGPD):
- Notas fiscais e comprovantes podem conter CPF e nome do colaborador.
- NUNCA registrar texto extraído, bytes/base64 da imagem, object_key ou URLs
  pré-assinadas em logs ou mensagens de erro.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import io
import json
import logging
import re
from typing import Any, Callable, Protocol, Sequence
from uuid import UUID

from celery import Celery
from celery.exceptions import MaxRetriesExceededError, Retry
from celery.signals import after_setup_logger, after_setup_task_logger, beat_init, task_postrun, task_prerun, worker_process_init
from PIL import Image, ImageEnhance, ImageOps
import pytesseract
from sqlalchemy import event, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.application.nfce import ExtractionSource, InvoiceExtraction, suggested_expense_fields
from app.core.middleware.tenant_context import super_admin_context, tenant_context
from app.core.object_storage import InvalidReceiptUpload, S3ReceiptStorage
from app.db.postgres.models import Expense, ExpenseCategory, Receipt, ReceiptOcrStatus
from app.domain.entities.ocr_validation import (
    CategoryOption,
    FieldConfidence,
    OcrExtractionResult,
    OcrStatus,
)
from app.domain.ocr_text import reading_rank
from app.infrastructure.settings import Settings, get_settings
from app.infrastructure.observability import (
    JsonLogFormatter,
    bind_task_context,
    configure_structured_logging,
    route_celery_console_output_to_logging,
    init_sentry,
    record_ocr_enqueued,
    record_ocr_result,
    reset_context,
)
from app.infrastructure.services.lgpd_logging import LGPDLogFilter
from app.modules.ocr.pdf_reader import UnreadablePdfError, is_pdf, open_pdf, read_pdf_text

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
        include=[
            "app.modules.ocr.worker",
            "app.modules.analytics.worker",
            "app.modules.retention.worker",
            "app.modules.expenses.receipt_hash_backfill_worker",
        ],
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
route_celery_console_output_to_logging()


def _configure_worker_process() -> None:
    settings = get_settings()
    configure_structured_logging("worker", settings.log_level)
    init_sentry(
        dsn=settings.sentry_dsn,
        environment=settings.environment,
        release=settings.app_version,
        traces_sample_rate=settings.sentry_traces_sample_rate,
    )


@after_setup_logger.connect
@after_setup_task_logger.connect
def _configure_celery_logger(logger: logging.Logger, **_: Any) -> None:
    lgpd_filter = LGPDLogFilter()
    for handler in logger.handlers:
        handler.setFormatter(JsonLogFormatter("worker"))
        if not any(isinstance(item, LGPDLogFilter) for item in handler.filters):
            handler.addFilter(lgpd_filter)


@worker_process_init.connect
def _worker_process_started(**_: Any) -> None:
    _configure_worker_process()


@beat_init.connect
def _beat_process_started(**_: Any) -> None:
    _configure_worker_process()


@task_prerun.connect
def _task_started(
    sender: Any = None,
    task_id: str | None = None,
    task: Any = None,
    args: tuple[Any, ...] | None = None,
    kwargs: dict[str, Any] | None = None,
    **_: Any,
) -> None:
    task_name = getattr(sender, "name", "")
    task_args = args or ()
    task_kwargs = kwargs or {}
    tenant_id = task_kwargs.get("tenant_id")
    if tenant_id is None and task_name == "ocr.process_receipt" and len(task_args) > 1:
        tenant_id = task_args[1]
    elif tenant_id is None and task_name == "analytics.calculate_category_forecasts" and task_args:
        tenant_id = task_args[0]
    tokens = bind_task_context(task_id=task_id, tenant_id=tenant_id)
    if task is not None:
        task.request._credly_observability_tokens = tokens


@task_postrun.connect
def _task_finished(task: Any = None, **_: Any) -> None:
    tokens = getattr(getattr(task, "request", None), "_credly_observability_tokens", None)
    if tokens is not None:
        reset_context(tokens)
        del task.request._credly_observability_tokens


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
    usa ``NullPool`` e reaproveita os hooks de RLS da API (inclusive o bypass explícito, que só a
    varredura de notas paradas usa, para ler as notas de todos os tenants).
    """
    global _worker_session_factory
    if _custom_session_factory is not None:
        return _custom_session_factory
    if _worker_session_factory is None:
        from app.db.session import create_rls_engine

        # Credencial restrita (CREDLY_APP_DATABASE_URL) e os hooks de RLS da API, inclusive o
        # bypass explícito (a varredura de notas paradas lê as notas de todos os tenants).
        engine = create_rls_engine(get_settings(), poolclass=NullPool)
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


def _tesseract_read(processed_image: Image.Image, *, lang: str, psm: int) -> str:
    config = f"--psm {psm}"
    try:
        return pytesseract.image_to_string(processed_image, lang=lang, config=config)
    except pytesseract.TesseractError:
        return pytesseract.image_to_string(processed_image, config=config)


def extract_text(
    image_input: bytes | bytearray | Image.Image,
    *,
    lang: str = "por+eng",
    contrast_factor: float = 2.0,
    psm: int | None = None,
    fallback_psms: Sequence[int] | None = None,
) -> str:
    """Aplica o pré-processamento na imagem e extrai o texto via Tesseract OCR.

    O modo de segmentação (``--psm``) pesa muito: no padrão do Tesseract (3) o TOTAL sumiu em
    20 de 20 notas do seed, no 6 e no 11 saiu em todas. Sem argumentos, vale o principal
    (``CREDLY_OCR_TESSERACT_PSM``, padrão 6) e, se a leitura não trouxer um total com valor
    monetário, os de reserva (``CREDLY_OCR_TESSERACT_FALLBACK_PSMS``, padrão 11 e 3) são tentados
    em ordem: a primeira leitura com total vence; sem nenhuma, vence a de melhor qualidade.
    ``psm`` explícito usa só aquele modo, a menos que ``fallback_psms`` também venha.
    """
    processed_image = preprocess_image(image_input, contrast_factor=contrast_factor)

    if psm is None:
        app_settings = get_settings()
        primary = app_settings.ocr_tesseract_psm
        fallbacks: Sequence[int] = (
            app_settings.ocr_tesseract_fallback_psm_list if fallback_psms is None else fallback_psms
        )
    else:
        primary, fallbacks = psm, (fallback_psms or ())

    modes: list[int] = []
    for mode in (primary, *fallbacks):
        if mode not in modes:
            modes.append(mode)

    best_text = _tesseract_read(processed_image, lang=lang, psm=modes[0])
    best_rank = reading_rank(best_text)
    for mode in modes[1:]:
        if best_rank[0] >= 2:
            break
        try:
            candidate = _tesseract_read(processed_image, lang=lang, psm=mode)
        except Exception:
            # O modo principal já leu; um modo de reserva que falha não derruba a leitura.
            logger.warning("Tesseract fallback --psm %d failed; keeping the previous reading", mode)
            continue
        candidate_rank = reading_rank(candidate)
        if candidate_rank > best_rank:
            best_text, best_rank = candidate, candidate_rank
    return best_text


def _dispatch_ocr_job(receipt_id: str, tenant_id: str | None) -> bool:
    """Entrega o job ao broker. Falha não levanta: a API não pode travar por causa do broker.

    Com o broker fora do ar a nota continua ``pendente`` (nunca vai a ``processando`` sem
    worker), que é o estado que a varredura ``ocr.requeue_stalled_receipts`` procura. A falha
    fica no log (só id da nota e tipo do erro).
    """
    try:
        process_receipt_ocr.delay(receipt_id, tenant_id)
    except Exception as exc:
        logger.error(
            "OCR job NOT enqueued for receipt %s (%s); it stays pendente for the requeue sweep",
            receipt_id,
            type(exc).__name__,
            extra={"receipt_id": receipt_id, "error_type": type(exc).__name__},
        )
        return False
    return True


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
    record_ocr_enqueued()

    target_redis = redis_client if redis_client is not None else _custom_redis_client
    if target_redis is not None:
        try:
            target_redis.rpush(OCR_QUEUE_KEY, json.dumps(job_payload))
        except Exception as exc:
            logger.warning(
                "OCR job for receipt %s not mirrored to the Redis list (%s)",
                str_receipt_id,
                type(exc).__name__,
                extra={"receipt_id": str_receipt_id, "error_type": type(exc).__name__},
            )

    if not _dispatch_ocr_job(str_receipt_id, str_tenant_id):
        # Um novo ``enqueue_receipt_ocr`` para a mesma nota não pode ser descartado como duplicado.
        _enqueued_receipt_ids.discard(str_receipt_id)
        return job_payload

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


@event.listens_for(Receipt.ocr_status, "set")
def _restart_requeue_tracking_when_pending(
    target: Receipt, value: Any, oldvalue: Any, initiator: Any
) -> None:
    """Nota que volta a ``pendente`` (ex.: comprovante trocado) é um job novo: zera a contagem."""
    if value == ReceiptOcrStatus.pendente:
        target.ocr_requeue_count = 0
        target.ocr_updated_at = None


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
            receipt.ocr_updated_at = datetime.now(timezone.utc)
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
    content_sha256: str | None = None,
) -> str:
    """S5-03: grava o documento no MongoDB e aplica o resultado no PostgreSQL.

    ``content_sha256`` é o hash do arquivo que de fato foi lido (``fetch_verified_receipt``): se
    diferir do registrado com a despesa, o arquivo mudou depois do envio e o aprovador é avisado.
    """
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
                issuer_cnpj=invoice.issuer.cnpj,
                requires_review=fields["amount"] is None,
                content_sha256=content_sha256,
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
            content_sha256=content_sha256,
        )
    finally:
        if mongo_client is not None:
            mongo_client.close()


def _read_pdf_receipt(pdf_bytes: bytes) -> InvoiceExtraction:
    """PDF: QR code da primeira página (DANFE da NFC-e) e, sem ele, o texto embutido ou o OCR das páginas."""
    settings = get_settings()
    ocr_function = _ocr_function()
    pdf = open_pdf(pdf_bytes, max_pages=settings.ocr_pdf_max_pages, max_bytes=settings.ocr_pdf_max_bytes)
    try:
        if pdf.total_pages > pdf.pages_to_read:
            logger.info(
                "PDF receipt has %d pages; reading the first %d",
                pdf.total_pages,
                pdf.pages_to_read,
            )
        text_cache: list[str] = []

        def pdf_text(_image: bytes) -> str:
            # Preguiçoso: o OCR das páginas só roda se o QR code não resolver a nota.
            if not text_cache:
                text_cache.append(read_pdf_text(pdf, ocr_function))
            return text_cache[0]

        invoice_extractor = _build_invoice_extractor(pdf_text)
        if invoice_extractor is None:
            return InvoiceExtraction(source=ExtractionSource.OCR, ocr_result=pdf_text(b""))
        return invoice_extractor.execute(pdf.page_png(0))
    finally:
        pdf.close()


def _read_receipt(image_bytes: bytes) -> InvoiceExtraction:
    """S5-11: QR code da NFC-e primeiro; Tesseract apenas quando ele não serve."""
    if is_pdf(image_bytes):
        return _read_pdf_receipt(image_bytes)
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
        record_ocr_result("nao_encontrado")
        return {"receipt_id": str_receipt_id, "ocr_status": "nao_encontrado"}

    celery_retries = int(getattr(self.request, "retries", 0) or 0)

    try:
        # Mesmo caminho verificado do registro da despesa: confere o conteúdo (JPEG/PNG/PDF de
        # verdade), apaga o inválido e devolve os bytes lidos junto com o SHA-256 deles.
        content = _get_storage().fetch_verified_receipt(context.tenant_id, context.object_key)
        image_bytes = content.data
        _run_async(
            _update_receipt_status(session_factory, receipt_uuid, ReceiptOcrStatus.processando)
        )

        extraction = _read_receipt(image_bytes)
        llm_result = None
        if extraction.source == ExtractionSource.OCR:
            llm_result = _extract_with_llm(str(extraction.ocr_result or ""), context, settings)

        outcome = _run_async(
            _persist_result(
                session_factory, receipt_uuid, context, extraction, llm_result, settings,
                content_sha256=content.sha256,
            )
        )
        _failure_counts.pop(str_receipt_id, None)

        if outcome == "ignored":
            logger.info(
                "OCR result ignored for receipt %s (state changed meanwhile)",
                str_receipt_id,
                extra={"receipt_id": str_receipt_id},
            )
            record_ocr_result("ignorado", extraction.source.value)
            return {"receipt_id": str_receipt_id, "ocr_status": "ignorado", "source": extraction.source.value}

        logger.info(
            "OCR completed for receipt %s via %s%s",
            str_receipt_id,
            extraction.source.value,
            f" (fallback: {extraction.fallback_reason.value})" if extraction.fallback_reason else "",
            extra={"receipt_id": str_receipt_id, "ocr_status": ReceiptOcrStatus.concluido.value},
        )
        record_ocr_result(ReceiptOcrStatus.concluido.value, extraction.source.value)
        return {
            "receipt_id": str_receipt_id,
            "ocr_status": ReceiptOcrStatus.concluido.value,
            "source": extraction.source.value,
        }

    except (UnreadablePdfError, InvalidReceiptUpload) as exc:
        # PDF corrompido, protegido ou grande demais; arquivo que não é JPEG, PNG ou PDF de verdade
        # (``fetch_verified_receipt`` já o apagou do armazenamento) ou objeto que não existe mais:
        # repetir não muda nada, então falha já em vez de gastar as 3 tentativas com backoff.
        _mark_failed(session_factory, receipt_uuid)
        _failure_counts.pop(str_receipt_id, None)
        logger.error(
            "OCR failed permanently for receipt %s: unreadable file (%s)",
            str_receipt_id,
            exc,
            extra={
                "receipt_id": str_receipt_id,
                "ocr_status": ReceiptOcrStatus.falhou.value,
                "error_type": type(exc).__name__,
            },
        )
        record_ocr_result(ReceiptOcrStatus.falhou.value)
        return {"receipt_id": str_receipt_id, "ocr_status": ReceiptOcrStatus.falhou.value}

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
            record_ocr_result(ReceiptOcrStatus.falhou.value)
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
            record_ocr_result(ReceiptOcrStatus.falhou.value)
            return {"receipt_id": str_receipt_id, "ocr_status": ReceiptOcrStatus.falhou.value}
        except Retry:
            raise


# ---------------------------------------------------------------------------
# Varredura de leituras paradas (Celery Beat)
# ---------------------------------------------------------------------------

_ACTIVE_OCR_STATUSES = (ReceiptOcrStatus.pendente, ReceiptOcrStatus.processando)


@dataclass(frozen=True)
class _StalledReceipt:
    receipt_id: UUID
    tenant_id: UUID
    requeue_count: int


def _last_ocr_change() -> Any:
    """Quando o OCR da nota mexeu pela última vez (a criação, se nunca mexeu)."""
    return func.coalesce(Receipt.ocr_updated_at, Receipt.created_at)


async def _find_stalled_receipts(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, cutoff: datetime
) -> list[_StalledReceipt]:
    """Notas ``pendente``/``processando`` sem movimento desde ``cutoff``, de todos os tenants.

    Leitura entre tenants usa o bypass explícito do RLS (a policy ``receipt_super_admin_read`` é
    só de SELECT); qualquer escrita depois acontece sob o RLS do tenant da própria nota.
    """
    token = super_admin_context.set(True)
    try:
        async with session_factory() as session:
            rows = (
                await session.execute(
                    select(Receipt.id, Receipt.tenant_id, Receipt.ocr_requeue_count)
                    .where(Receipt.ocr_status.in_(_ACTIVE_OCR_STATUSES), _last_ocr_change() < cutoff)
                    .order_by(_last_ocr_change())
                    .limit(settings.ocr_requeue_batch_size)
                    .execution_options(credly_rls_bypass=True)
                )
            ).all()
    finally:
        super_admin_context.reset(token)
    return [_StalledReceipt(row[0], row[1], int(row[2] or 0)) for row in rows]


async def _update_stalled_receipt(
    session_factory: async_sessionmaker[AsyncSession],
    stalled: _StalledReceipt,
    cutoff: datetime,
    **values: Any,
) -> bool:
    """UPDATE condicional (confere estado, contagem e parada): duas varreduras não repetem a nota."""
    _receipt_tenants[str(stalled.receipt_id)] = str(stalled.tenant_id)
    with _TenantScope(stalled.receipt_id):
        async with session_factory() as session:
            result = await session.execute(
                update(Receipt)
                .where(
                    Receipt.id == stalled.receipt_id,
                    Receipt.tenant_id == stalled.tenant_id,
                    Receipt.ocr_status.in_(_ACTIVE_OCR_STATUSES),
                    Receipt.ocr_requeue_count == stalled.requeue_count,
                    _last_ocr_change() < cutoff,
                )
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            await session.commit()
            return result.rowcount == 1


async def _requeue_stalled(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, now: datetime
) -> dict[str, int]:
    cutoff = now - timedelta(minutes=settings.ocr_requeue_after_minutes)
    stalled_receipts = await _find_stalled_receipts(session_factory, settings, cutoff)
    summary = {"found": len(stalled_receipts), "requeued": 0, "failed": 0, "dispatch_failed": 0, "skipped": 0}

    for stalled in stalled_receipts:
        receipt_id = str(stalled.receipt_id)
        if stalled.requeue_count >= settings.ocr_requeue_max_attempts:
            gave_up = await _update_stalled_receipt(
                session_factory,
                stalled,
                cutoff,
                ocr_status=ReceiptOcrStatus.falhou,
                ocr_updated_at=now,
            )
            if not gave_up:
                summary["skipped"] += 1
                continue
            summary["failed"] += 1
            record_ocr_result(ReceiptOcrStatus.falhou.value)
            logger.error(
                "OCR gave up on receipt %s after %d requeues; ocr_status = falhou",
                receipt_id,
                stalled.requeue_count,
                extra={
                    "receipt_id": receipt_id,
                    "attempts": stalled.requeue_count,
                    "ocr_status": ReceiptOcrStatus.falhou.value,
                },
            )
            continue

        claimed = await _update_stalled_receipt(
            session_factory,
            stalled,
            cutoff,
            ocr_requeue_count=stalled.requeue_count + 1,
            ocr_updated_at=now,
        )
        if not claimed:
            summary["skipped"] += 1
            continue
        if _dispatch_ocr_job(receipt_id, str(stalled.tenant_id)):
            summary["requeued"] += 1
            logger.warning(
                "OCR job requeued for stalled receipt %s (requeue %d of %d)",
                receipt_id,
                stalled.requeue_count + 1,
                settings.ocr_requeue_max_attempts,
                extra={"receipt_id": receipt_id, "attempt": stalled.requeue_count + 1},
            )
        else:
            # A tentativa já foi contada: o próximo ciclo tenta de novo, até o limite.
            summary["dispatch_failed"] += 1
    return summary


@celery_app.task(name="ocr.requeue_stalled_receipts")
def requeue_stalled_receipts() -> dict[str, int]:
    """Tarefa do Celery Beat: reenfileira leituras de OCR paradas e desiste das que esgotaram as tentativas."""
    settings = get_settings()
    summary = _run_async(
        _requeue_stalled(_get_session_factory(), settings, datetime.now(timezone.utc))
    )
    if summary["found"]:
        logger.info(
            "OCR requeue sweep: %d found, %d requeued, %d failed, %d dispatch failures, %d skipped",
            summary["found"],
            summary["requeued"],
            summary["failed"],
            summary["dispatch_failed"],
            summary["skipped"],
        )
    return summary


def configure_ocr_beat_schedule(settings: Settings | None = None) -> dict[str, Any]:
    """Registra a varredura no Celery Beat (junto das tarefas periódicas de outros módulos)."""
    interval = float((settings or get_settings()).ocr_requeue_interval_seconds)
    existing = dict(getattr(celery_app.conf, "beat_schedule", {}) or {})
    existing["requeue-stalled-ocr-receipts"] = {
        "task": "ocr.requeue_stalled_receipts",
        "schedule": interval,
        "options": {"expires": interval},
    }
    celery_app.conf.beat_schedule = existing
    return celery_app.conf.beat_schedule


configure_ocr_beat_schedule()
