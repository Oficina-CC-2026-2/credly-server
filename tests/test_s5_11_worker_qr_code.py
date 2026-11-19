"""S5-11 no worker da S5-01: a nota com QR code é lida na SEFAZ antes do Tesseract."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from unittest.mock import MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db.mongo.collections import MongoReceiptOcrCollection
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
from app.infrastructure.nfce.extract_invoice_factory import create_extract_invoice
from app.modules.ocr.worker import (
    configure_ocr_worker,
    get_ocr_document_store,
    process_receipt_ocr,
    reset_ocr_worker_state,
)
from tests.test_s5_11_qr_code_before_ocr import (
    DF_ACCESS_KEY,
    DF_PAGE,
    DF_QR_CODE,
    OCR_TEXT,
    FakeHttpClient,
    FakeOcrExtractor,
    receipt_photo,
)

TENANT = UUID("bc715849-43e7-4ffd-9a02-f1d886be6567")
USER_ID = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
CATEGORY = UUID("3a000000-0000-0000-0000-000000000001")


class MemoryCollection:
    """Coleção do MongoDB em memória, no formato usado por MongoReceiptOcrCollection."""

    def __init__(self) -> None:
        self.documents: dict[str, dict[str, Any]] = {}

    async def find_one_and_update(self, query, update, *, upsert, return_document, projection):
        return self.documents.setdefault(query["_id"], dict(update["$setOnInsert"]))


@pytest.fixture(autouse=True)
def _clean_worker_state():
    reset_ocr_worker_state()
    yield
    reset_ocr_worker_state()


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def _receipt_waiting_for_ocr(tmp_path: Path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / f'ocr_{uuid4().hex}.db'}", poolclass=NullPool
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    object_key = f"{TENANT}/receipts/{uuid4()}.jpg"
    async with sessions() as db:
        trip = Trip(
            id=uuid4(),
            tenant_id=TENANT,
            user_id=USER_ID,
            origin_city="Brasília",
            start_date=date(2025, 9, 18),
            status=TripStatus.aberta,
        )
        expense = Expense(
            id=uuid4(),
            tenant_id=TENANT,
            trip_id=trip.id,
            category_id=CATEGORY,
            amount=Decimal("1.00"),
            expense_date=date(2025, 9, 19),
            status="registrada",
            has_receipt=True,
            policy_status="conforme",
            policy_reasons=[],
        )
        receipt = Receipt(
            id=uuid4(),
            tenant_id=TENANT,
            expense_id=expense.id,
            object_key=object_key,
            ocr_status=ReceiptOcrStatus.pendente,
        )
        db.add_all(
            [
                Tenant(id=TENANT, name="Empresa", cnpj="11222333000181", plan="pro", status="ativo"),
                ExpenseCategory(id=CATEGORY, tenant_id=TENANT, name="Combustível", active=True),
                trip,
                expense,
                receipt,
            ]
        )
        await db.commit()
    return engine, sessions, receipt.id, expense.id, object_key


@pytest.mark.anyio
async def test_worker_reads_qr_code_at_sefaz_and_skips_tesseract(tmp_path: Path) -> None:
    engine, sessions, receipt_id, expense_id, object_key = await _receipt_waiting_for_ocr(tmp_path)
    storage = MagicMock()
    storage.download_receipt.return_value = receipt_photo(DF_QR_CODE)
    ocr = FakeOcrExtractor()
    mongo = MemoryCollection()
    configure_ocr_worker(
        session_factory=sessions,
        storage=storage,
        invoice_extractor=create_extract_invoice(ocr, http_client=FakeHttpClient(DF_PAGE)),
        ocr_collection=MongoReceiptOcrCollection(mongo),
    )

    result = process_receipt_ocr(str(receipt_id))

    assert result == {"receipt_id": str(receipt_id), "ocr_status": "concluido"}
    assert ocr.images == []
    [document] = mongo.documents.values()
    assert document["llm_response"] == {"source": "qrcode", "access_key": DF_ACCESS_KEY, "state": "DF"}
    assert document["extraction"]["amount"] == "170.43"
    assert document["extraction"]["expense_date"] == "2025-09-19"
    async with sessions() as db:
        receipt = await db.scalar(select(Receipt).where(Receipt.id == receipt_id))
        expense = await db.scalar(select(Expense).where(Expense.id == expense_id))
    assert receipt.ocr_status == ReceiptOcrStatus.concluido
    assert receipt.mongo_ref_id == document["_id"]
    # A nota não informa categoria: a despesa vai para revisão com os dados da SEFAZ gravados.
    assert expense.status == "revisar"
    await engine.dispose()


@pytest.mark.anyio
async def test_worker_without_qr_code_falls_back_to_tesseract(tmp_path: Path) -> None:
    engine, sessions, receipt_id, _, _ = await _receipt_waiting_for_ocr(tmp_path)
    photo = receipt_photo(None)
    storage = MagicMock()
    storage.download_receipt.return_value = photo
    http_client = FakeHttpClient(DF_PAGE)
    ocr = FakeOcrExtractor()
    configure_ocr_worker(
        session_factory=sessions,
        storage=storage,
        extractor=ocr,
        invoice_extractor=create_extract_invoice(ocr, http_client=http_client),
    )

    result = process_receipt_ocr(str(receipt_id))

    assert result == {"receipt_id": str(receipt_id), "ocr_status": "concluido"}
    assert ocr.images == [photo]
    assert http_client.requested_urls == []
    async with sessions() as db:
        receipt = await db.scalar(select(Receipt).where(Receipt.id == receipt_id))
    assert receipt.ocr_status == ReceiptOcrStatus.concluido
    assert get_ocr_document_store().get(receipt.mongo_ref_id)["extracted_text"] == OCR_TEXT
    await engine.dispose()


@pytest.mark.anyio
async def test_worker_uses_its_own_ocr_extractor_when_qr_code_is_missing(tmp_path: Path) -> None:
    """Sem injeção do caso de uso, o worker cria o da S5-11 com o OCR configurado."""
    engine, sessions, receipt_id, _, _ = await _receipt_waiting_for_ocr(tmp_path)
    photo = receipt_photo(None)
    storage = MagicMock()
    storage.download_receipt.return_value = photo
    ocr = FakeOcrExtractor()
    configure_ocr_worker(session_factory=sessions, storage=storage, extractor=ocr)

    result = process_receipt_ocr(str(receipt_id))

    assert result == {"receipt_id": str(receipt_id), "ocr_status": "concluido"}
    assert ocr.images == [photo]
    await engine.dispose()
