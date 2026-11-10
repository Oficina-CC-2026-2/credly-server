"""Testes automatizados da história S5-01 — Pipeline de OCR Assíncrono."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import io
import json
from pathlib import Path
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

from app.db.postgres.models import (
    Base,
    Expense,
    ExpenseCategory,
    Receipt,
    ReceiptOcrStatus,
    Tenant,
    Trip,
    TripStatus,
)
from app.domain.auth import AuthenticatedUser
from app.main import create_app
from app.modules.ocr.worker import (
    OCR_QUEUE_KEY,
    celery_app,
    configure_ocr_worker,
    enqueue_receipt_ocr,
    extract_text,
    get_enqueued_jobs,
    get_ocr_document_store,
    logger as ocr_logger,
    preprocess_image,
    process_receipt_ocr,
    reset_ocr_worker_state,
)
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.trips import session as trips_session

TENANT_A = UUID("bc715849-43e7-4ffd-9a02-f1d886be6567")
USER_COLAB = AuthenticatedUser(
    id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
    tenant_id=TENANT_A,
    role="colaborador",
)
CATEGORY_FOOD = UUID("3a000000-0000-0000-0000-000000000001")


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
    """Gera uma imagem RGB de exemplo simulando uma foto de nota fiscal com baixo contraste."""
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
        trip = Trip(
            id=uuid4(),
            tenant_id=TENANT_A,
            user_id=USER_COLAB.id,
            origin_city="São Paulo",
            start_date=date(2026, 10, 20),
            status=TripStatus.aberta,
        )
        db.add_all([tenant, cat, trip])
        await db.commit()
        trip_id = trip.id

    return engine, session_factory, trip_id


def test_preprocess_image_converts_to_grayscale_and_enhances_contrast() -> None:
    """Garante que o pré-processamento converte para escala de cinza ('L') e amplia o contraste."""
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
    sample_bytes = make_sample_receipt_image("CUPOM FISCAL R$ 85,50")

    with patch("app.modules.ocr.worker.pytesseract.image_to_string") as mock_ocr:
        mock_ocr.return_value = "CUPOM FISCAL R$ 85,50"
        result = extract_text(sample_bytes)

    assert result == "CUPOM FISCAL R$ 85,50"
    assert mock_ocr.call_count == 1
    passed_image = mock_ocr.call_args.args[0]
    assert isinstance(passed_image, Image.Image)
    assert passed_image.mode == "L"


@pytest.mark.anyio
async def test_creating_receipt_with_pendente_enqueues_job_in_redis_and_api_responds_immediately(
    tmp_path: Path,
) -> None:
    """Critérios 1 e 4: Criar RECEIPT com ocr_status=pendente enfileira job no Redis sem travar a API."""
    engine, session_factory, trip_id = await _setup_db(tmp_path)
    fake_redis = fakeredis.FakeRedis(decode_responses=True)
    configure_ocr_worker(session_factory=session_factory, redis_client=fake_redis)

    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: USER_COLAB

    async def override_session():
        async with session_factory() as s:
            yield s

    app.dependency_overrides[trips_session] = override_session

    object_key = f"{TENANT_A}/receipts/{uuid4()}.jpg"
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

        # Verifica que o Celery .delay foi disparado assincronamente com o receipt_id
        mock_delay.assert_called_once_with(receipt_id)

    # Verifica que o job também foi registrado na fila do Redis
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
async def test_worker_downloads_image_preprocesses_extracts_text_and_marks_concluido(
    tmp_path: Path,
) -> None:
    """Critério 2: Worker Celery baixa imagem do Object Storage, pré-processa e extrai texto com Tesseract."""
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

    mock_storage = MagicMock()
    mock_storage.download_receipt.return_value = sample_image_bytes
    configure_ocr_worker(session_factory=session_factory, storage=mock_storage)

    with patch("app.modules.ocr.worker.pytesseract.image_to_string") as mock_tesseract:
        mock_tesseract.return_value = "RESTAURANTE CENTRAL\nVALOR: R$ 58,90"
        result = process_receipt_ocr(str(receipt_id))

    assert result == {"receipt_id": str(receipt_id), "ocr_status": "concluido"}
    mock_storage.download_receipt.assert_called_once_with(TENANT_A, object_key)
    assert mock_tesseract.call_count == 1
    processed_img = mock_tesseract.call_args.args[0]
    assert isinstance(processed_img, Image.Image)
    assert processed_img.mode == "L"

    async with session_factory() as db:
        updated = await db.scalar(select(Receipt).where(Receipt.id == receipt_id))
        assert updated is not None
        assert updated.ocr_status == ReceiptOcrStatus.concluido
        assert updated.mongo_ref_id is not None
        stored_doc = get_ocr_document_store().get(updated.mongo_ref_id)
        assert stored_doc is not None
        assert "R$ 58,90" in stored_doc["extracted_text"]

    await engine.dispose()


@pytest.mark.anyio
async def test_worker_retries_on_failure_and_sets_ocr_status_erro_after_3_attempts(
    tmp_path: Path,
) -> None:
    """Critério 3: Falha tem retry; após 3 tentativas, ocr_status = erro."""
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
    mock_storage.download_receipt.side_effect = RuntimeError("Falha de rede no Object Storage")
    configure_ocr_worker(session_factory=session_factory, storage=mock_storage)

    # Tentativa 1 -> agenda retry, status permanece pendente
    with pytest.raises((Retry, RuntimeError)):
        process_receipt_ocr(str(receipt_id))

    async with session_factory() as db:
        r1 = await db.scalar(select(Receipt).where(Receipt.id == receipt_id))
        assert r1 is not None
        assert r1.ocr_status == ReceiptOcrStatus.pendente

    # Tentativa 2 -> agenda retry, status permanece pendente
    with pytest.raises((Retry, RuntimeError)):
        process_receipt_ocr(str(receipt_id))

    async with session_factory() as db:
        r2 = await db.scalar(select(Receipt).where(Receipt.id == receipt_id))
        assert r2 is not None
        assert r2.ocr_status == ReceiptOcrStatus.pendente

    # Tentativa 3 -> esgota as 3 tentativas e grava ocr_status = erro
    res3 = process_receipt_ocr(str(receipt_id))
    assert res3["ocr_status"] == "erro"

    async with session_factory() as db:
        r3 = await db.scalar(select(Receipt).where(Receipt.id == receipt_id))
        assert r3 is not None
        assert r3.ocr_status == ReceiptOcrStatus.erro
        assert r3.ocr_status.value == "erro"

    assert mock_storage.download_receipt.call_count == 3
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
    mock_storage.download_receipt.return_value = sample_image_bytes
    configure_ocr_worker(session_factory=session_factory, storage=mock_storage)

    with patch("app.modules.ocr.worker.pytesseract.image_to_string", return_value=sensitive_text):
        process_receipt_ocr(str(receipt_id))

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
    assert "celery -A app.modules.ocr.worker:celery_app worker" in compose
    assert "tesseract-ocr" in dockerfile
    assert "tesseract-ocr-por" in dockerfile
    assert celery_app.main == "credly_ocr"
