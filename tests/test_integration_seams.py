"""Costuras entre as fatias de correção integradas (uploads, antifraude, OCR, RLS, pagamentos, LGPD).

Cada fatia tem os próprios testes; aqui ficam só os pontos em que uma depende da outra:
- a cadeia do Alembic é uma linha só, na ordem combinada, e ``receipt.content_sha256`` nasce uma vez;
- o worker de OCR devolve ao antifraude o hash do arquivo que ele de fato leu (caminho verificado
  do upload), e o antifraude levanta ``arquivo_alterado_apos_registro`` quando difere do registrado;
- a falha permanente de conteúdo recusado não gasta as tentativas do Celery.
"""
from __future__ import annotations

import io
import json
import re
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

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
from app.modules.expenses import antifraud
from app.modules.ocr.worker import (
    configure_ocr_worker,
    process_receipt_ocr,
    reset_ocr_worker_state,
)
from fake_receipt_storage import receipt_content

ROOT = Path(__file__).resolve().parents[1]
TENANT = UUID("bc715849-43e7-4ffd-9a02-f1d886be6567")
CATEGORY = UUID("3a000000-0000-0000-0000-000000000001")

# Do mais novo para o mais antigo. Mexer na ordem exige repensar quem cria o quê (ver docstring das revisões).
EXPECTED_CHAIN = [
    ("v3c7e1a9d5b2", "round2"),
    ("b4155b3df1e0", "lgpd"),
    ("p9a41d72e6c3", "pagamentos"),
    ("u9f4a7c1d2e8", "rls-db"),
    ("u9f3a6b1d7e2", "ocr"),
    ("a9f41c7d2e63", "antifraude"),
    ("u2a9d4c7e1f5", "uploads"),
]
BASE_REVISION = "t8e2e5a4c9d1"


def _scripts() -> ScriptDirectory:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    return ScriptDirectory.from_config(config)


# ---- cadeia do Alembic ------------------------------------------------------------------------

def test_migration_chain_is_one_line_in_the_agreed_order() -> None:
    scripts = _scripts()
    assert scripts.get_heads() == [EXPECTED_CHAIN[0][0]]

    walked = []
    revision = scripts.get_revision(EXPECTED_CHAIN[0][0])
    while revision is not None and revision.revision != BASE_REVISION:
        walked.append(revision.revision)
        assert isinstance(revision.down_revision, str), f"{revision.revision} virou merge: {revision.down_revision}"
        revision = scripts.get_revision(revision.down_revision)

    assert walked == [rev for rev, _ in EXPECTED_CHAIN]
    assert revision is not None and revision.revision == BASE_REVISION
    # Uploads vem antes do antifraude: o antifraude só usa a coluna que o upload criou.
    assert walked.index("u2a9d4c7e1f5") > walked.index("a9f41c7d2e63")


def _migration_source(revision: str) -> str:
    return Path(_scripts().get_revision(revision).path).read_text(encoding="utf-8")


def test_receipt_content_sha256_is_created_once_by_the_uploads_revision() -> None:
    creators = [
        name for rev, name in EXPECTED_CHAIN
        if re.search(r"add_column\(\s*[\"']receipt[\"'],\s*sa\.Column\(\s*[\"']content_sha256[\"']", _migration_source(rev))
        or re.search(r"ADD COLUMN (IF NOT EXISTS )?content_sha256", _migration_source(rev))
    ]
    assert creators == ["uploads"]

    antifraud_source = _migration_source("a9f41c7d2e63")
    assert "drop_column(\"receipt\", \"content_sha256\")" not in antifraud_source
    assert "uq_receipt_tenant_content_sha256" in antifraud_source  # a unicidade por tenant continua


def test_content_sha256_has_only_the_unique_constraint_not_a_redundant_index() -> None:
    receipt = Base.metadata.tables["receipt"]
    index_names = {index.name for index in receipt.indexes}
    assert "ix_receipt_tenant_content_sha256" not in index_names
    unique_names = {c.name for c in receipt.constraints if c.name}
    assert "uq_receipt_tenant_content_sha256" in unique_names
    for rev, name in EXPECTED_CHAIN:
        assert not re.search(r"create_index\(\s*[\"']ix_receipt_tenant_content_sha256", _migration_source(rev)), (
            f"{name} ainda cria o índice redundante"
        )


# ---- worker de OCR + antifraude -----------------------------------------------------------------

class _MemoryMongo:
    def __init__(self) -> None:
        self.documents: dict[str, dict] = {}

    async def find_one_and_update(
        self, query: dict, update: dict, *, upsert: bool, return_document: Any, projection: dict
    ) -> dict:
        document = self.documents.setdefault(query["_id"], update["$setOnInsert"])
        return {"_id": document["_id"], **{k: document[k] for k in projection if k in document}}

    async def find_one(self, query: dict, *, projection: dict | None = None) -> dict | None:
        doc = self.documents.get(query["_id"])
        if doc is None or projection is None:
            return doc
        return {k: doc[k] for k in projection if k in doc}


class _Llm:
    model_name = "fake-seam"

    def extract_json(self, system_prompt: str, sanitized_ocr_text: str) -> str:
        return json.dumps({
            "valor": 58.90,
            "data": "2026-10-21",
            "cnpj_emissor": "19257042000130",
            "categoria_sugerida": "Alimentação",
            "confianca_campos": {"valor": 0.95, "data": 0.95, "cnpj_emissor": 0.95, "categoria_sugerida": 0.95},
        })


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (320, 160), color=(210, 205, 195)).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def _clean_worker_state():
    reset_ocr_worker_state()
    yield
    reset_ocr_worker_state()


async def _database(tmp_path: Path, registered_sha256: str | None):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'seam.db'}", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    object_key = f"{TENANT}/receipts/{uuid4()}.png"
    async with sessions() as db:
        db.add(Tenant(id=TENANT, name="Empresa", cnpj="11222333000181", plan="pro", status="ativo"))
        db.add(ExpenseCategory(id=CATEGORY, tenant_id=TENANT, name="Alimentação", active=True))
        policy = ReimbursementPolicy(id=uuid4(), tenant_id=TENANT, nome="Política", versao=1,
                                     vigente_desde=date(2026, 1, 1), ativa=True)
        db.add(policy)
        await db.flush()
        db.add(PolicyRule(id=uuid4(), policy_id=policy.id, category_id=CATEGORY,
                          tipo=PolicyRuleType.limite_por_despesa, valor=Decimal("200.00"), unidade="BRL"))
        trip = Trip(tenant_id=TENANT, user_id=uuid4(), origin_city="São Paulo",
                    start_date=date(2026, 10, 20), status=TripStatus.aberta)
        db.add(trip)
        await db.flush()
        expense = Expense(tenant_id=TENANT, trip_id=trip.id, category_id=CATEGORY, amount=Decimal("58.90"),
                          expense_date=date(2026, 10, 21), status="registrada", has_receipt=True,
                          policy_status="conforme", policy_reasons=[])
        db.add(expense)
        await db.flush()
        receipt = Receipt(tenant_id=TENANT, expense_id=expense.id, object_key=object_key,
                          ocr_status=ReceiptOcrStatus.pendente, content_sha256=registered_sha256)
        db.add(receipt)
        await db.commit()
        return engine, sessions, receipt.id, expense.id, object_key


def _run_worker(sessions, storage, receipt_id: UUID) -> dict:
    configure_ocr_worker(
        session_factory=sessions,
        storage=storage,
        ocr_collection=MongoReceiptOcrCollection(_MemoryMongo()),
        llm_provider=_Llm(),
        invoice_extractor_factory=lambda _: None,  # força OCR + LLM, sem SEFAZ
    )
    with patch("app.modules.ocr.worker.pytesseract.image_to_string", return_value="RESTAURANTE\nCNPJ: 19.257.042/0001-30\nDATA: 21/10/2026\nVALOR: R$ 58,90"):
        return process_receipt_ocr(str(receipt_id), str(TENANT))


@pytest.mark.anyio
@pytest.mark.parametrize("registered, expects_alert", [
    ("a" * 64, True),     # o arquivo no armazenamento já não é o que foi enviado com a despesa
    ("MATCH", False),     # mesmo arquivo: nenhum alerta
    (None, False),        # nota antiga, sem hash registrado: não há com o que comparar
])
async def test_worker_hands_the_hash_it_read_to_the_antifraud_hook(tmp_path, registered, expects_alert):
    data = _png()
    registered_sha256 = sha256(data).hexdigest() if registered == "MATCH" else registered
    engine, sessions, receipt_id, expense_id, object_key = await _database(tmp_path, registered_sha256)
    storage = MagicMock()
    storage.fetch_verified_receipt.return_value = receipt_content(data)

    result = _run_worker(sessions, storage, receipt_id)

    assert result["ocr_status"] == "concluido"
    # único caminho de leitura: o verificado do upload (conteúdo conferido antes do Tesseract)
    storage.fetch_verified_receipt.assert_called_once_with(TENANT, object_key)
    storage.download_receipt.assert_not_called()
    async with sessions() as db:
        receipt = await db.scalar(select(Receipt).where(Receipt.id == receipt_id))
        codes = [alert["code"] for alert in receipt.risk_alerts]
        assert (antifraud.ALERT_FILE_CHANGED in codes) is expects_alert
        if expects_alert:
            alert = next(a for a in receipt.risk_alerts if a["code"] == antifraud.ALERT_FILE_CHANGED)
            assert alert["details"] == {"registered_sha256": "a" * 64, "read_sha256": sha256(data).hexdigest()}
        # o CNPJ lido (dígito verificador válido) vai para a despesa: a exportação contábil usa o da despesa
        expense = await db.get(Expense, expense_id)
        assert expense.issuer_cnpj == "19257042000130"
        assert receipt.issuer_cnpj == "19257042000130"
    await engine.dispose()


@pytest.mark.anyio
async def test_worker_marks_failed_at_once_when_the_stored_file_is_rejected(tmp_path):
    """Conteúdo recusado pelo armazenamento nunca vira bom: sem as 3 tentativas e sem OCR."""
    from app.core.object_storage import InvalidReceiptUpload

    engine, sessions, receipt_id, _, _ = await _database(tmp_path, None)
    storage = MagicMock()
    storage.fetch_verified_receipt.side_effect = InvalidReceiptUpload("conteúdo não confere")

    with patch("app.modules.ocr.worker.pytesseract.image_to_string") as tesseract:
        configure_ocr_worker(session_factory=sessions, storage=storage, llm_provider=_Llm(),
                             ocr_collection=MongoReceiptOcrCollection(_MemoryMongo()),
                             invoice_extractor_factory=lambda _: None)
        result = process_receipt_ocr(str(receipt_id), str(TENANT))
    tesseract.assert_not_called()

    assert result == {"receipt_id": str(receipt_id), "ocr_status": "falhou"}
    assert storage.fetch_verified_receipt.call_count == 1
    async with sessions() as db:
        assert (await db.get(Receipt, receipt_id)).ocr_status == ReceiptOcrStatus.falhou
    await engine.dispose()


# ---- log: o filtro LGPD (observabilidade) não pode truncar ids dos outros módulos -------------------

@pytest.mark.parametrize("trip_id", [
    "93e2cf79-7164-4171-82d6-ec4c06c8a01e",   # "79-7164-4171" casava com o padrão de telefone
    "12345678-1234-4234-8234-123456789012",
    str(uuid4()),
])
def test_log_filter_keeps_uuids_intact_and_still_masks_phones(trip_id):
    from app.infrastructure.services.lgpd_logging import sanitize_log_text

    assert sanitize_log_text(f"Entrada de auditoria órfã sem compensação (trip {trip_id}, aprovacao)") == (
        f"Entrada de auditoria órfã sem compensação (trip {trip_id}, aprovacao)"
    )
    masked = sanitize_log_text(f"trip {trip_id} contato (61) 99876-5432 e 61998765432")
    assert trip_id in masked
    assert "99876-5432" not in masked and "61998765432" not in masked
    assert masked.count("[TELEFONE_OCULTO]") == 2
