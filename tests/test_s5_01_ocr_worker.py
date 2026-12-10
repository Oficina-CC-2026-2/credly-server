"""Testes automatizados da história S5-01 — Pipeline de OCR e Leitura de Comprovantes."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import io
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

from celery.exceptions import Retry
import fakeredis
from httpx import ASGITransport, AsyncClient
from PIL import Image, ImageDraw, ImageOps
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.application.nfce import ExtractionSource, InvoiceExtraction
from app.db.mongo.collections import MongoReceiptOcrCollection
from app.db.postgres.models import (
    Base,
    Expense,
    ExpenseCategory,
    PolicyRule,
    PolicyRuleType,
    Receipt,
    ReceiptOcrStatus,
    ReimbursementPolicy,
    Tenant,
    Trip,
    TripStatus,
)
from app.domain.auth import AuthenticatedUser
from app.domain.nfce import ConsumerInvoice, InvoiceIssuer
from app.main import create_app
from app.modules.ocr.worker import (
    OCR_QUEUE_KEY,
    celery_app,
    configure_ocr_worker,
    enqueue_receipt_ocr,
    extract_text,
    get_enqueued_jobs,
    logger as ocr_logger,
    preprocess_image,
    process_receipt_ocr,
    reset_ocr_worker_state,
)
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.trips import session as trips_session
from fake_receipt_storage import FakeReceiptStorage, receipt_content
from receipt_ownership_support import owned_key

TENANT_A = UUID("bc715849-43e7-4ffd-9a02-f1d886be6567")
USER_COLAB = AuthenticatedUser(
    id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
    tenant_id=TENANT_A,
    role="colaborador",
)
CATEGORY_FOOD = UUID("3a000000-0000-0000-0000-000000000001")


class MemoryMongo:
    def __init__(self) -> None:
        self.documents: dict[str, dict] = {}

    async def find_one_and_update(
        self, query: dict, update: dict, *, upsert: bool, return_document: Any, projection: dict
    ) -> dict:
        document = self.documents.setdefault(query["_id"], update["$setOnInsert"])
        return {"_id": document["_id"], **{k: document[k] for k in projection if k in document}}

    async def find_one(self, query: dict, *, projection: dict | None = None) -> dict | None:
        doc = self.documents.get(query["_id"])
        if doc is None:
            return None
        if projection is None:
            return doc
        return {k: doc[k] for k in projection if k in doc}


class FakeLlmProvider:
    model_name = "fake-llama-test"

    def __init__(self, payload: dict | None = None) -> None:
        self.payload = payload or {
            "valor": 58.90,
            "data": "2026-10-21",
            "cnpj_emissor": "19257042000130",
            "categoria_sugerida": "Alimentação",
            "confianca_campos": {
                "valor": 0.95,
                "data": 0.95,
                "cnpj_emissor": 0.95,
                "categoria_sugerida": 0.95,
            },
        }

    def extract_json(self, system_prompt: str, sanitized_ocr_text: str) -> str:
        return json.dumps(self.payload)


@pytest.fixture(autouse=True)
def _clean_worker_state():
    reset_ocr_worker_state()
    yield
    reset_ocr_worker_state()


@pytest.fixture
def anyio_backend():
    return "asyncio"


def make_sample_receipt_image(
    text: str = "NOTA FISCAL\nTOTAL R$ 120,00\nCPF: 123.456.789-00\nCLIENTE: JOAO DA SILVA",
    size: tuple[int, int] = (320, 160),
    bg_color: tuple[int, int, int] = (210, 205, 195),
    fg_color: tuple[int, int, int] = (90, 85, 80),
) -> bytes:
    image = Image.new("RGB", size, color=bg_color)
    draw = ImageDraw.Draw(image)
    draw.rectangle([(10, 10), (size[0] - 10, size[1] - 10)], outline=fg_color, width=2)
    draw.text((24, 24), text, fill=fg_color)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


async def _setup_db(tmp_path: Path):
    db_file = tmp_path / f"ocr_test_{uuid4().hex}.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async with session_factory() as db:
        tenant = Tenant(
            id=TENANT_A,
            name="Empresa OCR Teste",
            cnpj="11222333000181",
            plan="pro",
            status="ativo",
        )
        cat = ExpenseCategory(
            id=CATEGORY_FOOD,
            tenant_id=TENANT_A,
            name="Alimentação",
            active=True,
        )
        policy = ReimbursementPolicy(
            id=uuid4(),
            tenant_id=TENANT_A,
            nome="Política de Teste",
            versao=1,
            vigente_desde=date(2026, 1, 1),
            ativa=True,
        )
        rule = PolicyRule(
            id=uuid4(),
            policy_id=policy.id,
            category_id=CATEGORY_FOOD,
            tipo=PolicyRuleType.limite_por_despesa,
            valor=Decimal("200.00"),
            unidade="BRL",
        )
        trip = Trip(
            id=uuid4(),
            tenant_id=TENANT_A,
            user_id=USER_COLAB.id,
            origin_city="São Paulo",
            start_date=date(2026, 10, 20),
            status=TripStatus.aberta,
        )
        db.add_all([tenant, cat, policy, rule, trip])
        await db.commit()
        trip_id = trip.id

    return engine, session_factory, trip_id


def test_preprocess_image_converts_to_grayscale_and_enhances_contrast() -> None:
    raw_bytes = make_sample_receipt_image()
    original = Image.open(io.BytesIO(raw_bytes))
    assert original.mode == "RGB"

    plain_gray = ImageOps.grayscale(original)
    plain_min, plain_max = plain_gray.getextrema()

    processed = preprocess_image(raw_bytes, contrast_factor=2.5)
    proc_min, proc_max = processed.getextrema()

    assert processed.mode == "L"
    assert processed.size == original.size
    assert (proc_max - proc_min) > (plain_max - plain_min)


def test_preprocess_image_rejects_empty_or_invalid_inputs() -> None:
    with pytest.raises(ValueError, match="vazia"):
        preprocess_image(b"")
    with pytest.raises(ValueError, match="positivo"):
        preprocess_image(make_sample_receipt_image(), contrast_factor=0)


def test_extract_text_runs_preprocessing_and_calls_tesseract() -> None:
    sample_bytes = make_sample_receipt_image("CUPOM FISCAL\nTOTAL R$ 85,50")

    with patch("app.modules.ocr.worker.pytesseract.image_to_string") as mock_ocr:
        mock_ocr.return_value = "CUPOM FISCAL\nTOTAL R$ 85,50"
        result = extract_text(sample_bytes)

    assert result == "CUPOM FISCAL\nTOTAL R$ 85,50"
    assert mock_ocr.call_count == 1
    passed_image = mock_ocr.call_args.args[0]
    assert isinstance(passed_image, Image.Image)
    assert passed_image.mode == "L"


@pytest.mark.anyio
async def test_creating_receipt_with_pendente_enqueues_job_in_redis_and_api_responds_immediately(
    tmp_path: Path,
) -> None:
    engine, session_factory, trip_id = await _setup_db(tmp_path)
    fake_redis = fakeredis.FakeRedis(decode_responses=True)
    configure_ocr_worker(session_factory=session_factory, redis_client=fake_redis)

    app = create_app()
    app.state.receipt_storage = FakeReceiptStorage()
    app.dependency_overrides[get_current_user] = lambda: USER_COLAB

    async def override_session():
        async with session_factory() as s:
            yield s

    app.dependency_overrides[trips_session] = override_session

    object_key = owned_key(app, USER_COLAB)  # chave emitida para o colaborador (receipt_ownership.py)
    with patch.object(process_receipt_ocr, "delay") as mock_delay:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/trips/{trip_id}/expenses",
                json={
                    "category_id": str(CATEGORY_FOOD),
                    "amount": "95.00",
                    "expense_date": "2026-10-21",
                    "object_key": object_key,
                    "has_receipt": True,
                },
            )

        assert response.status_code == 201, response.text
        payload = response.json()
        receipt_id = payload["receipt"]["id"]
        assert payload["ocr_status"] == "pendente"
        assert payload["receipt"]["ocr_status"] == "pendente"

        mock_delay.assert_called_once_with(receipt_id, str(TENANT_A))

    raw_queued = fake_redis.lrange(OCR_QUEUE_KEY, 0, -1)
    assert len(raw_queued) == 1
    queued_data = json.loads(raw_queued[0])
    assert queued_data["receipt_id"] == receipt_id
    assert queued_data["ocr_status"] == "pendente"
    assert len(get_enqueued_jobs()) == 1

    await engine.dispose()


def test_enqueue_ignores_receipt_when_status_is_not_pendente() -> None:
    fake_redis = fakeredis.FakeRedis(decode_responses=True)
    configure_ocr_worker(redis_client=fake_redis)

    result = enqueue_receipt_ocr(uuid4(), ocr_status=ReceiptOcrStatus.concluido)
    assert result is None
    assert fake_redis.llen(OCR_QUEUE_KEY) == 0


@pytest.mark.anyio
async def test_worker_downloads_image_runs_llm_and_persists_in_mongo_and_sql(
    tmp_path: Path,
) -> None:
    """Worker Celery baixa imagem, executa OCR + LLM e persiste no Mongo e Postgres."""
    engine, session_factory, trip_id = await _setup_db(tmp_path)
    object_key = f"{TENANT_A}/receipts/{uuid4()}.png"
    sample_image_bytes = make_sample_receipt_image("RESTAURANTE CENTRAL\nVALOR: R$ 58,90")

    async with session_factory() as db:
        expense = Expense(
            id=uuid4(),
            tenant_id=TENANT_A,
            trip_id=trip_id,
            category_id=CATEGORY_FOOD,
            amount=Decimal("58.90"),
            expense_date=date(2026, 10, 21),
            status="registrada",
            has_receipt=True,
            policy_status="conforme",
            policy_reasons=[],
        )
        receipt = Receipt(
            id=uuid4(),
            tenant_id=TENANT_A,
            expense_id=expense.id,
            object_key=object_key,
            ocr_status=ReceiptOcrStatus.pendente,
        )
        db.add_all([expense, receipt])
        await db.commit()
        receipt_id = receipt.id
        expense_id = expense.id

    mock_storage = MagicMock()
    mock_storage.fetch_verified_receipt.return_value = receipt_content(sample_image_bytes)
    fake_mongo = MemoryMongo()
    mongo_collection = MongoReceiptOcrCollection(fake_mongo)
    fake_llm = FakeLlmProvider()

    configure_ocr_worker(
        session_factory=session_factory,
        storage=mock_storage,
        ocr_collection=mongo_collection,
        llm_provider=fake_llm,
        invoice_extractor_factory=lambda _: None,  # Força fluxo OCR + LLM
    )

    with patch("app.modules.ocr.worker.pytesseract.image_to_string") as mock_tesseract:
        mock_tesseract.return_value = (
            "RESTAURANTE CENTRAL\nCNPJ 19.257.042/0001-30\nEMISSAO 21/10/2026\nVALOR: R$ 58,90"
        )
        result = process_receipt_ocr(str(receipt_id), str(TENANT_A))

    assert result["receipt_id"] == str(receipt_id)
    assert result["ocr_status"] == "concluido"
    assert result["source"] == "ocr"
    mock_storage.fetch_verified_receipt.assert_called_once_with(TENANT_A, object_key)
    assert mock_tesseract.call_count == 1

    async with session_factory() as db:
        updated_receipt = await db.scalar(select(Receipt).where(Receipt.id == receipt_id))
        assert updated_receipt is not None
        assert updated_receipt.ocr_status == ReceiptOcrStatus.concluido
        assert updated_receipt.mongo_ref_id is not None

        updated_expense = await db.scalar(select(Expense).where(Expense.id == expense_id))
        assert updated_expense is not None
        assert updated_expense.status == "validado"
        assert updated_expense.amount == Decimal("58.90")

    assert len(fake_mongo.documents) == 1
    doc = list(fake_mongo.documents.values())[0]
    assert doc["tenant_id"] == str(TENANT_A)
    assert doc["expense_id"] == str(expense_id)
    assert doc["receipt_id"] == str(receipt_id)

    await engine.dispose()


@pytest.mark.anyio
async def test_worker_processes_receipt_via_nfce_sefaz_portal(
    tmp_path: Path,
) -> None:
    """S5-11: Se o comprovante tiver QR code da NFC-e, lê direto da SEFAZ sem chamar OCR/LLM."""
    engine, session_factory, trip_id = await _setup_db(tmp_path)
    object_key = f"{TENANT_A}/receipts/{uuid4()}.png"
    sample_image_bytes = make_sample_receipt_image("QR CODE NFC-E")

    async with session_factory() as db:
        expense = Expense(
            id=uuid4(),
            tenant_id=TENANT_A,
            trip_id=trip_id,
            category_id=CATEGORY_FOOD,
            amount=Decimal("170.43"),
            expense_date=date(2026, 10, 21),
            status="registrada",
            has_receipt=True,
            policy_status="conforme",
            policy_reasons=[],
        )
        receipt = Receipt(
            id=uuid4(),
            tenant_id=TENANT_A,
            expense_id=expense.id,
            object_key=object_key,
            ocr_status=ReceiptOcrStatus.pendente,
        )
        db.add_all([expense, receipt])
        await db.commit()
        receipt_id = receipt.id
        expense_id = expense.id

    mock_storage = MagicMock()
    mock_storage.fetch_verified_receipt.return_value = receipt_content(sample_image_bytes)
    fake_mongo = MemoryMongo()
    mongo_collection = MongoReceiptOcrCollection(fake_mongo)

    fake_invoice = ConsumerInvoice(
        access_key="53250919257042000130650050000386229000386617",
        state="DF",
        number="38622",
        series="5",
        issued_at=datetime(2026, 10, 21, 14, 30, tzinfo=timezone.utc),
        issuer=InvoiceIssuer(cnpj="19257042000130", name="Posto Modelo"),
        items=(),
        total=Decimal("170.43"),
    )
    fake_extractor = MagicMock()
    fake_extractor.execute.return_value = InvoiceExtraction(
        source=ExtractionSource.QR_CODE,
        invoice=fake_invoice,
        access_key=fake_invoice.access_key,
        state=fake_invoice.state,
    )

    configure_ocr_worker(
        session_factory=session_factory,
        storage=mock_storage,
        ocr_collection=mongo_collection,
        invoice_extractor_factory=lambda _: fake_extractor,
    )

    result = process_receipt_ocr(str(receipt_id), str(TENANT_A))
    assert result["receipt_id"] == str(receipt_id)
    assert result["ocr_status"] == "concluido"
    assert result["source"] == "qrcode"

    async with session_factory() as db:
        updated_receipt = await db.scalar(select(Receipt).where(Receipt.id == receipt_id))
        assert updated_receipt is not None
        assert updated_receipt.ocr_status == ReceiptOcrStatus.concluido
        assert updated_receipt.mongo_ref_id is not None

        updated_expense = await db.scalar(select(Expense).where(Expense.id == expense_id))
        assert updated_expense is not None
        assert updated_expense.status == "validado"
        assert updated_expense.amount == Decimal("170.43")

    await engine.dispose()


@pytest.mark.anyio
async def test_worker_retries_on_failure_and_sets_ocr_status_falhou_after_3_attempts(
    tmp_path: Path,
) -> None:
    """Falha tem retry; após 3 tentativas, ocr_status = falhou (reconhecido pelo mobile)."""
    engine, session_factory, trip_id = await _setup_db(tmp_path)
    object_key = f"{TENANT_A}/receipts/{uuid4()}.jpg"

    async with session_factory() as db:
        expense = Expense(
            id=uuid4(),
            tenant_id=TENANT_A,
            trip_id=trip_id,
            category_id=CATEGORY_FOOD,
            amount=Decimal("120.00"),
            expense_date=date(2026, 10, 21),
            status="registrada",
            has_receipt=True,
            policy_status="conforme",
            policy_reasons=[],
        )
        receipt = Receipt(
            id=uuid4(),
            tenant_id=TENANT_A,
            expense_id=expense.id,
            object_key=object_key,
            ocr_status=ReceiptOcrStatus.pendente,
        )
        db.add_all([expense, receipt])
        await db.commit()
        receipt_id = receipt.id

    mock_storage = MagicMock()
    mock_storage.fetch_verified_receipt.side_effect = RuntimeError("Falha de rede no Object Storage")
    configure_ocr_worker(session_factory=session_factory, storage=mock_storage)

    with pytest.raises((Retry, RuntimeError)):
        process_receipt_ocr(str(receipt_id), str(TENANT_A))

    async with session_factory() as db:
        r1 = await db.scalar(select(Receipt).where(Receipt.id == receipt_id))
        assert r1 is not None
        assert r1.ocr_status == ReceiptOcrStatus.pendente

    with pytest.raises((Retry, RuntimeError)):
        process_receipt_ocr(str(receipt_id), str(TENANT_A))

    async with session_factory() as db:
        r2 = await db.scalar(select(Receipt).where(Receipt.id == receipt_id))
        assert r2 is not None
        assert r2.ocr_status == ReceiptOcrStatus.pendente

    res3 = process_receipt_ocr(str(receipt_id), str(TENANT_A))
    assert res3["ocr_status"] == "falhou"

    async with session_factory() as db:
        r3 = await db.scalar(select(Receipt).where(Receipt.id == receipt_id))
        assert r3 is not None
        assert r3.ocr_status == ReceiptOcrStatus.falhou
        assert r3.ocr_status.value == "falhou"

    assert mock_storage.fetch_verified_receipt.call_count == 3
    await engine.dispose()


@pytest.mark.anyio
async def test_lgpd_never_logs_extracted_text_cpf_name_or_image_bytes(
    caplog, tmp_path: Path
) -> None:
    """Restrição LGPD: CPF, nome do colaborador, texto extraído e imagem nunca aparecem nos logs."""
    caplog.set_level("DEBUG", logger=ocr_logger.name)
    engine, session_factory, trip_id = await _setup_db(tmp_path)
    object_key = f"{TENANT_A}/receipts/{uuid4()}.png"

    sensitive_text = (
        "NOTA FISCAL PAULISTA\n"
        "CPF: 456.789.123-99\n"
        "NOME: MARIA OLIVEIRA SANTOS\n"
        "VALOR TOTAL: R$ 230,00"
    )
    sample_image_bytes = make_sample_receipt_image(sensitive_text)

    async with session_factory() as db:
        expense = Expense(
            id=uuid4(),
            tenant_id=TENANT_A,
            trip_id=trip_id,
            category_id=CATEGORY_FOOD,
            amount=Decimal("230.00"),
            expense_date=date(2026, 10, 21),
            status="registrada",
            has_receipt=True,
            policy_status="conforme",
            policy_reasons=[],
        )
        receipt = Receipt(
            id=uuid4(),
            tenant_id=TENANT_A,
            expense_id=expense.id,
            object_key=object_key,
            ocr_status=ReceiptOcrStatus.pendente,
        )
        db.add_all([expense, receipt])
        await db.commit()
        receipt_id = receipt.id

    mock_storage = MagicMock()
    mock_storage.fetch_verified_receipt.return_value = receipt_content(sample_image_bytes)
    fake_mongo = MemoryMongo()
    mongo_collection = MongoReceiptOcrCollection(fake_mongo)
    fake_llm = FakeLlmProvider({
        "valor": 230.00,
        "data": "2026-10-21",
        "cnpj_emissor": "19257042000130",
        "categoria_sugerida": "Alimentação",
        "confianca_campos": {
            "valor": 0.95,
            "data": 0.95,
            "cnpj_emissor": 0.95,
            "categoria_sugerida": 0.95,
        },
    })
    configure_ocr_worker(
        session_factory=session_factory,
        storage=mock_storage,
        ocr_collection=mongo_collection,
        llm_provider=fake_llm,
        invoice_extractor_factory=lambda _: None,
    )

    with patch("app.modules.ocr.worker.pytesseract.image_to_string", return_value=sensitive_text):
        process_receipt_ocr(str(receipt_id), str(TENANT_A))

    logs = caplog.text
    assert str(receipt_id) in logs
    assert "456.789.123-99" not in logs
    assert "MARIA OLIVEIRA SANTOS" not in logs
    assert "NOTA FISCAL PAULISTA" not in logs
    assert object_key not in logs

    await engine.dispose()


def test_docker_compose_and_dockerfile_configure_redis_worker_and_tesseract() -> None:
    root = Path(__file__).resolve().parents[1]
    compose = (root / "docker-compose.yml").read_text(encoding="utf-8")
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")

    assert "redis:" in compose
    assert "worker:" in compose
    # `--quiet` desliga o banner textual do Celery; fora de development toda linha precisa ser JSON.
    assert "celery --quiet -A app.modules.ocr.worker:celery_app worker" in compose
    assert "tesseract-ocr" in dockerfile
    assert "tesseract-ocr-por" in dockerfile
    assert celery_app.main == "credly_ocr"
