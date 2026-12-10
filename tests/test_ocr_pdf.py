"""PDF aceito no upload tem de ser lido pelo worker: texto embutido ou páginas rasterizadas."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import io
import json
import shutil
from pathlib import Path
from unittest.mock import MagicMock
from uuid import UUID, uuid4

from PIL import Image, ImageDraw
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.application.nfce import ExtractionSource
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
from app.infrastructure.settings import Settings
from app.modules.ocr import worker
from app.modules.ocr.pdf_reader import UnreadablePdfError, is_pdf, open_pdf, read_pdf_text
from app.modules.ocr.worker import configure_ocr_worker, process_receipt_ocr, reset_ocr_worker_state
from fake_receipt_storage import receipt_content

TENANT = UUID("bc715849-43e7-4ffd-9a02-f1d886be6567")
USER_ID = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
CATEGORY_HOTEL = UUID("3a000000-0000-0000-0000-0000000000a1")
HOTEL_LINES = [
    "HOTEL ROTA CENTRAL", "CNPJ 45.997.418/0001-53", "EMISSAO 21/10/2026", "DIARIAS 2", "VALOR TOTAL R$ 480,00",
]


def text_pdf(pages: list[list[str]]) -> bytes:
    """PDF mínimo com texto embutido (fonte Helvetica), uma lista de linhas por página."""
    objects: list[str] = ["<< /Type /Catalog /Pages 2 0 R >>"]
    page_ids = [4 + 2 * index for index in range(len(pages))]
    kids = " ".join(f"{page_id} 0 R" for page_id in page_ids)
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>")
    objects.append("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for page_id, lines in zip(page_ids, pages):
        content = "BT /F1 14 Tf 40 780 Td 18 TL " + " ".join(f"({line}) Tj T*" for line in lines) + " ET"
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents {page_id + 1} 0 R "
            "/Resources << /Font << /F1 3 0 R >> >> >>"
        )
        objects.append(f"<< /Length {len(content)} >>\nstream\n{content}\nendstream")
    out = b"%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n".encode()
    xref_at = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n".encode()
    return out


def scanned_pdf(pages: int = 1, text: str = "HOTEL\nTOTAL R$ 480,00") -> bytes:
    """PDF só de imagem (sem texto embutido), como um recibo escaneado."""
    images = []
    for _ in range(pages):
        image = Image.new("RGB", (600, 300), "white")
        ImageDraw.Draw(image).text((30, 30), text, fill="black")
        images.append(image)
    buffer = io.BytesIO()
    images[0].save(buffer, format="PDF", save_all=True, append_images=images[1:])
    return buffer.getvalue()


class RecordingOcr:
    """Faz o papel do Tesseract: devolve um texto por chamada e guarda os bytes recebidos."""

    def __init__(self, text: str = "RECIBO\nTOTAL R$ 480,00") -> None:
        self.text = text
        self.received: list[bytes] = []

    def __call__(self, image: bytes) -> str:
        self.received.append(image)
        return self.text


@pytest.fixture(autouse=True)
def _clean_worker_state():
    reset_ocr_worker_state()
    yield
    reset_ocr_worker_state()


def test_is_pdf_recognises_the_magic_bytes_only():
    assert is_pdf(text_pdf([HOTEL_LINES]))
    assert is_pdf(b"\n%PDF-1.7\n...")
    assert not is_pdf(b"\xff\xd8\xff\xe0 jpeg")
    assert not is_pdf(b"\x89PNG\r\n\x1a\n")
    assert not is_pdf(b"")


def test_embedded_text_is_used_without_running_the_ocr():
    ocr = RecordingOcr()
    pdf = open_pdf(text_pdf([HOTEL_LINES]), max_pages=5, max_bytes=1_000_000)
    try:
        text = read_pdf_text(pdf, ocr)
    finally:
        pdf.close()

    assert "VALOR TOTAL R$ 480,00" in text
    assert "HOTEL ROTA CENTRAL" in text
    assert ocr.received == []


def test_scanned_pdf_pages_are_rasterized_and_sent_to_the_ocr_as_png():
    ocr = RecordingOcr()
    pdf = open_pdf(scanned_pdf(pages=2), max_pages=5, max_bytes=5_000_000)
    try:
        text = read_pdf_text(pdf, ocr)
    finally:
        pdf.close()

    assert len(ocr.received) == 2
    assert all(page.startswith(b"\x89PNG\r\n\x1a\n") for page in ocr.received)
    with Image.open(io.BytesIO(ocr.received[0])) as raster:
        assert raster.width > 600  # ~200 dpi, maior que a imagem original em pontos
    assert text.count("TOTAL R$ 480,00") == 2


def test_embedded_text_without_a_total_falls_back_to_the_ocr_of_the_pages():
    pdf_bytes = text_pdf([["Documento sem valores", "Pagina 1 de 1"]])
    ocr = RecordingOcr()
    pdf = open_pdf(pdf_bytes, max_pages=5, max_bytes=1_000_000)
    try:
        text = read_pdf_text(pdf, ocr)
    finally:
        pdf.close()

    assert len(ocr.received) == 1
    assert "TOTAL R$ 480,00" in text


def test_only_the_first_pages_are_read():
    ocr = RecordingOcr()
    pdf = open_pdf(scanned_pdf(pages=8), max_pages=3, max_bytes=5_000_000)
    try:
        assert pdf.total_pages == 8
        assert pdf.pages_to_read == 3
        read_pdf_text(pdf, ocr)
    finally:
        pdf.close()

    assert len(ocr.received) == 3


def test_embedded_text_of_later_pages_beyond_the_limit_is_ignored():
    pages = [[f"PAGINA {number}"] for number in range(1, 7)]
    pages[5] = ["PAGINA 6 TOTAL R$ 999,00"]
    pdf = open_pdf(text_pdf(pages), max_pages=2, max_bytes=1_000_000)
    try:
        text = pdf.embedded_text()
    finally:
        pdf.close()

    assert "PAGINA 1" in text and "PAGINA 2" in text
    assert "PAGINA 3" not in text and "999,00" not in text


def test_pdf_above_the_size_limit_is_refused_before_parsing():
    with pytest.raises(UnreadablePdfError, match="limite"):
        open_pdf(text_pdf([HOTEL_LINES]), max_pages=5, max_bytes=100)


@pytest.mark.parametrize("data", [b"", b"%PDF-1.4\nisto nao e um pdf", b"%PDF-1.4\n" + b"\x00" * 64])
def test_corrupt_pdf_is_refused(data):
    with pytest.raises(UnreadablePdfError):
        open_pdf(data, max_pages=5, max_bytes=1_000_000)


def test_oversized_page_is_rasterized_within_the_pixel_limit():
    huge = text_pdf([HOTEL_LINES]).replace(b"[0 0 595 842]", b"[0 0 14400 14400]")
    pdf = open_pdf(huge, max_pages=1, max_bytes=1_000_000)
    try:
        png = pdf.page_png(0)
    finally:
        pdf.close()

    with Image.open(io.BytesIO(png)) as raster:
        assert max(raster.size) <= 3000


# --- no worker ---------------------------------------------------------------------------------


def test_read_receipt_dispatches_pdf_bytes_to_the_pdf_reader(monkeypatch):
    monkeypatch.setattr(worker, "get_settings", lambda: Settings())
    ocr = RecordingOcr()
    configure_ocr_worker(extractor=ocr, invoice_extractor_factory=lambda _: None)

    extraction = worker._read_receipt(text_pdf([HOTEL_LINES]))

    assert extraction.source == ExtractionSource.OCR
    assert "VALOR TOTAL R$ 480,00" in str(extraction.ocr_result)
    assert ocr.received == []


def test_pdf_goes_through_the_qr_code_extractor_with_the_first_page_and_ocr_is_lazy(monkeypatch):
    """O DANFE em PDF também pode ter QR code: a 1ª página vai ao extrator da S5-11."""
    monkeypatch.setattr(worker, "get_settings", lambda: Settings())
    ocr = RecordingOcr()
    seen: dict = {}

    class QrFirst:
        def __init__(self, ocr_function):
            self.ocr_function = ocr_function

        def execute(self, image: bytes):
            seen["image"] = image
            return worker.InvoiceExtraction(source=ExtractionSource.OCR, ocr_result=self.ocr_function(image))

    configure_ocr_worker(extractor=ocr, invoice_extractor_factory=lambda fn: QrFirst(fn))

    extraction = worker._read_receipt(scanned_pdf(pages=1))

    assert seen["image"].startswith(b"\x89PNG")
    assert "TOTAL R$ 480,00" in str(extraction.ocr_result)
    assert len(ocr.received) == 1  # só quando o extrator pediu o texto


class _WorkerCase:
    def __init__(self, engine, session_factory, receipt_id, expense_id, object_key):
        self.engine = engine
        self.session_factory = session_factory
        self.receipt_id = receipt_id
        self.expense_id = expense_id
        self.object_key = object_key


class _MemoryMongo:
    def __init__(self) -> None:
        self.documents: dict[str, dict] = {}

    async def find_one_and_update(self, query, update, *, upsert, return_document, projection):
        document = self.documents.setdefault(query["_id"], update["$setOnInsert"])
        return {"_id": document["_id"], **{k: document[k] for k in projection if k in document}}

    async def find_one(self, query, *, projection=None):
        document = self.documents.get(query["_id"])
        if document is None or projection is None:
            return document
        return {k: document[k] for k in projection if k in document}


async def _worker_case(tmp_path: Path, amount: str) -> _WorkerCase:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'pdf.db'}", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    object_key = f"{TENANT}/receipts/{uuid4()}.pdf"
    async with session_factory() as db:
        policy = ReimbursementPolicy(
            id=uuid4(), tenant_id=TENANT, nome="Política", versao=1, vigente_desde=date(2026, 1, 1), ativa=True
        )
        trip = Trip(
            id=uuid4(), tenant_id=TENANT, user_id=USER_ID, origin_city="São Paulo",
            start_date=date(2026, 10, 20), status=TripStatus.aberta,
        )
        expense = Expense(
            id=uuid4(), tenant_id=TENANT, trip_id=trip.id, category_id=CATEGORY_HOTEL,
            amount=Decimal(amount), expense_date=date(2026, 10, 21), status="registrada",
            has_receipt=True, policy_status="conforme", policy_reasons=[],
        )
        receipt = Receipt(
            id=uuid4(), tenant_id=TENANT, expense_id=expense.id, object_key=object_key,
            ocr_status=ReceiptOcrStatus.pendente,
        )
        db.add_all([
            Tenant(id=TENANT, name="Empresa PDF", cnpj="11222333000181", plan="pro", status="ativo"),
            ExpenseCategory(id=CATEGORY_HOTEL, tenant_id=TENANT, name="Hospedagem", active=True),
            policy,
            PolicyRule(
                id=uuid4(), policy_id=policy.id, category_id=CATEGORY_HOTEL,
                tipo=PolicyRuleType.limite_por_despesa, valor=Decimal("2000.00"), unidade="BRL",
            ),
            trip,
        ])
        await db.commit()
        db.add_all([expense, receipt])
        await db.commit()
        return _WorkerCase(engine, session_factory, receipt.id, expense.id, object_key)


class _HotelLlm:
    model_name = "fake-hotel"

    def __init__(self, value: float) -> None:
        self.value = value

    def extract_json(self, system_prompt: str, sanitized_ocr_text: str) -> str:
        return json.dumps({
            "valor": self.value,
            "data": "2026-10-21",
            "cnpj_emissor": "45997418000153",
            "categoria_sugerida": "Hospedagem",
            "confianca_campos": {"valor": 0.97, "data": 0.97, "cnpj_emissor": 0.97, "categoria_sugerida": 0.97},
        })


@pytest.mark.anyio
async def test_worker_reads_a_hotel_pdf_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "get_settings", lambda: Settings())
    case = await _worker_case(tmp_path, "480.00")
    storage = MagicMock()
    storage.fetch_verified_receipt.return_value = receipt_content(text_pdf([HOTEL_LINES]))
    mongo = _MemoryMongo()
    configure_ocr_worker(
        session_factory=case.session_factory,
        storage=storage,
        ocr_collection=MongoReceiptOcrCollection(mongo),
        llm_provider=_HotelLlm(480.00),
        invoice_extractor_factory=lambda _: None,
    )

    result = process_receipt_ocr(str(case.receipt_id), str(TENANT))

    assert result["ocr_status"] == "concluido"
    async with case.session_factory() as db:
        receipt = await db.scalar(select(Receipt).where(Receipt.id == case.receipt_id))
        expense = await db.scalar(select(Expense).where(Expense.id == case.expense_id))
        assert receipt.ocr_status == ReceiptOcrStatus.concluido
        assert expense.status == "validado"
        assert expense.amount == Decimal("480.00")
    stored_text = next(iter(mongo.documents.values()))["ocr_text"]
    assert "VALOR TOTAL R$ 480,00" in stored_text
    await case.engine.dispose()


@pytest.mark.anyio
async def test_worker_marks_a_corrupt_pdf_as_failed_at_once_without_retries(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "get_settings", lambda: Settings())
    case = await _worker_case(tmp_path, "480.00")
    storage = MagicMock()
    storage.fetch_verified_receipt.return_value = receipt_content(b"%PDF-1.4\nnao e um pdf de verdade")
    configure_ocr_worker(
        session_factory=case.session_factory,
        storage=storage,
        invoice_extractor_factory=lambda _: None,
    )

    result = process_receipt_ocr(str(case.receipt_id), str(TENANT))

    assert result["ocr_status"] == "falhou"
    assert storage.fetch_verified_receipt.call_count == 1
    async with case.session_factory() as db:
        receipt = await db.scalar(select(Receipt).where(Receipt.id == case.receipt_id))
        assert receipt.ocr_status == ReceiptOcrStatus.falhou
    await case.engine.dispose()


@pytest.mark.anyio
async def test_worker_marks_an_oversized_pdf_as_failed_without_retries(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "get_settings", lambda: Settings(ocr_pdf_max_bytes=200))
    case = await _worker_case(tmp_path, "480.00")
    storage = MagicMock()
    storage.fetch_verified_receipt.return_value = receipt_content(text_pdf([HOTEL_LINES]))
    configure_ocr_worker(
        session_factory=case.session_factory,
        storage=storage,
        invoice_extractor_factory=lambda _: None,
    )

    result = process_receipt_ocr(str(case.receipt_id), str(TENANT))

    assert result["ocr_status"] == "falhou"
    assert storage.fetch_verified_receipt.call_count == 1
    await case.engine.dispose()


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Tesseract não instalado")
def test_real_tesseract_reads_a_scanned_hotel_pdf():
    image = Image.new("RGB", (900, 400), "white")
    from PIL import ImageFont

    font = ImageFont.load_default(size=36)
    draw = ImageDraw.Draw(image)
    draw.text((40, 40), "HOTEL ROTA CENTRAL", fill="black", font=font)
    draw.text((40, 160), "TOTAL  R$ 480,00", fill="black", font=font)
    buffer = io.BytesIO()
    image.save(buffer, format="PDF")

    pdf = open_pdf(buffer.getvalue(), max_pages=5, max_bytes=5_000_000)
    try:
        text = read_pdf_text(pdf, worker.extract_text)
    finally:
        pdf.close()

    assert "480,00" in text
