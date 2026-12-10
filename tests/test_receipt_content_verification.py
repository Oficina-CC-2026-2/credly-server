"""Conteúdo do comprovante é conferido de verdade (relatório de avaliação: "um .txt declarado
como JPEG foi aceito"). A URL pré-assinada só trava tipo e tamanho declarados; o conteúdo vem do
cliente, então o servidor confere os bytes (magic bytes x extensão da chave), recusa e apaga o
que não bate, e calcula o SHA-256 no servidor.

Cobre os dois caminhos de envio: URL pré-assinada (app) e PUT interno do servidor (seed).
"""
import hashlib
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from receipt_flow_support import (
    ADMIN, COLLEAGUE, EXE, JPEG, OTHER_TENANT, OWNER, PDF, PNG, TENANT, TEXT,
    FakeMinio, build_flow, make_storage, receipt_key,
)
from receipt_ownership_support import owned_key

from app.core.object_storage import (
    InvalidReceiptUpload, ReceiptContent, ReceiptNotInStorage, ReceiptStorageError,
    detect_receipt_mime,
)
from app.db.postgres.models import (
    Base, Expense, ExpenseCategory, Receipt, ReceiptOcrStatus, Tenant, Trip, TripStatus,
)
from app.modules.ocr.worker import configure_ocr_worker, process_receipt_ocr, reset_ocr_worker_state


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def minio(monkeypatch) -> FakeMinio:
    fake = FakeMinio()
    monkeypatch.setattr("app.core.object_storage.urllib.request.urlopen", fake)
    return fake


# ---- detecção pelos magic bytes ----------------------------------------------------------------

@pytest.mark.parametrize("body,mime", [
    (JPEG, "image/jpeg"), (PNG, "image/png"), (PDF, "application/pdf"),
    (TEXT, None), (EXE, None), (b"", None), (b"GIF89a" + b"\x00" * 50, None),
    (b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 20, None),
])
def test_detect_receipt_mime_only_accepts_jpeg_png_and_pdf(body, mime):
    assert detect_receipt_mime(body) == mime


# ---- fetch_verified_receipt: o caminho da URL pré-assinada --------------------------------------

@pytest.mark.parametrize("ext,body,mime", [
    ("jpg", JPEG, "image/jpeg"), ("png", PNG, "image/png"), ("pdf", PDF, "application/pdf"),
])
def test_valid_file_is_accepted_and_hashed_by_the_server(minio, ext, body, mime):
    key = receipt_key(ext)
    minio.objects[key] = body

    content = make_storage().fetch_verified_receipt(TENANT, key)

    assert content.mime_type == mime
    assert content.size_bytes == len(body)
    assert content.sha256 == hashlib.sha256(body).hexdigest()
    assert content.data == body
    assert minio.has(key), "arquivo válido continua no armazenamento"
    assert minio.methods() == ["GET"]


def test_text_file_declared_as_jpeg_is_refused_and_removed_from_storage(minio):
    """Reprodução do relatório: .txt enviado com Content-Type image/jpeg."""
    key = receipt_key("jpg")
    minio.objects[key] = TEXT

    with pytest.raises(InvalidReceiptUpload, match="não corresponde ao formato declarado"):
        make_storage().fetch_verified_receipt(TENANT, key)

    assert not minio.has(key)
    assert minio.methods() == ["GET", "DELETE"]


@pytest.mark.parametrize("ext,body", [
    ("jpg", PNG),   # imagem de outro tipo
    ("png", JPEG),
    ("pdf", JPEG),
    ("jpg", PDF),
    ("jpg", EXE),   # executável disfarçado
    ("png", b""),   # objeto vazio
])
def test_content_that_does_not_match_the_declared_type_is_refused_and_removed(minio, ext, body):
    key = receipt_key(ext)
    minio.objects[key] = body

    with pytest.raises(InvalidReceiptUpload):
        make_storage().fetch_verified_receipt(TENANT, key)

    assert not minio.has(key)


def test_oversized_object_is_refused_removed_and_not_read_whole(minio):
    storage = make_storage(max_size_bytes=64)
    key = receipt_key("jpg")
    minio.objects[key] = JPEG + b"\x00" * 100_000

    with pytest.raises(InvalidReceiptUpload, match="no máximo"):
        storage.fetch_verified_receipt(TENANT, key)

    assert not minio.has(key)
    assert minio.read_sizes == [65], "lê no máximo max_size_bytes + 1, não o objeto inteiro"


def test_missing_object_is_not_found_and_nothing_is_deleted(minio):
    with pytest.raises(ReceiptNotInStorage):
        make_storage().fetch_verified_receipt(TENANT, receipt_key("jpg"))
    assert minio.methods() == ["GET"]


@pytest.mark.parametrize("failure", [500, 403, TimeoutError()])
def test_storage_failure_is_reported_without_url_or_key_and_deletes_nothing(minio, failure):
    key = receipt_key("jpg")
    minio.objects[key] = TEXT
    minio.fail = failure

    with pytest.raises(ReceiptStorageError) as exc:
        make_storage().fetch_verified_receipt(TENANT, key)

    assert key not in str(exc.value) and "X-Amz" not in str(exc.value)
    assert minio.methods() == ["GET"]


def test_a_refused_file_that_cannot_be_deleted_is_not_reported_as_handled(minio):
    key = receipt_key("jpg")
    minio.objects[key] = TEXT
    minio.fail_delete = 503

    with pytest.raises(ReceiptStorageError):
        make_storage().fetch_verified_receipt(TENANT, key)

    assert minio.has(key), "o chamador sabe que o arquivo recusado ainda está lá"


def test_other_tenant_and_unexpected_keys_are_refused_before_any_request(minio):
    for key in (
        receipt_key("jpg", tenant=OTHER_TENANT),
        f"{TENANT}/receipts/../{OTHER_TENANT}/receipts/{uuid4()}.jpg",
        f"{TENANT}/receipts/{uuid4()}.exe",
        f"{TENANT}/receipts/{uuid4()}",
    ):
        with pytest.raises(InvalidReceiptUpload):
            make_storage().fetch_verified_receipt(TENANT, key)
    assert minio.calls == []


def test_server_reads_use_the_internal_endpoint(minio):
    key = receipt_key("jpg")
    minio.objects[key] = JPEG
    make_storage().fetch_verified_receipt(TENANT, key)
    assert {host for _, host, _ in minio.calls} == {"minio:9000"}


def test_receipt_content_repr_does_not_leak_the_file_bytes():
    content = ReceiptContent(data=b"dado-pessoal-da-nota", mime_type="image/png", sha256="a" * 64,
                             size_bytes=20)
    assert "dado-pessoal" not in repr(content)


# ---- o OCR só recebe arquivo conferido (download_receipt) ----------------------------------------

def test_download_for_ocr_returns_only_verified_bytes(minio):
    key = receipt_key("png")
    minio.objects[key] = PNG
    assert make_storage().download_receipt(TENANT, key) == PNG


def test_download_for_ocr_refuses_and_removes_a_text_file_declared_as_image(minio):
    key = receipt_key("jpg")
    minio.objects[key] = TEXT
    with pytest.raises(InvalidReceiptUpload):
        make_storage().download_receipt(TENANT, key)
    assert not minio.has(key)


@pytest.mark.anyio
async def test_ocr_worker_never_runs_ocr_on_a_file_whose_content_does_not_match(
    minio, tmp_path: Path
):
    """Caminho real: Celery baixa pelo storage, que confere o conteúdo antes do Tesseract."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ocr.db'}", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    category, key = uuid4(), receipt_key("jpg")
    async with sessions() as db:
        db.add(Tenant(id=TENANT, name="A", cnpj="11222333000181", status="ativo"))
        await db.flush()
        db.add(ExpenseCategory(id=category, tenant_id=TENANT, name="Extra"))
        trip = Trip(tenant_id=TENANT, user_id=uuid4(), origin_city="Brasília",
                    start_date=date(2026, 11, 1), status=TripStatus.aberta)
        db.add(trip)
        await db.flush()
        expense_id, receipt_id = uuid4(), uuid4()
        db.add(Expense(id=expense_id, tenant_id=TENANT, trip_id=trip.id, category_id=category,
                       amount=Decimal("10.00"),
                       expense_date=date(2026, 11, 2),
                       status="registrada", has_receipt=True, policy_reasons=[]))
        await db.flush()
        db.add(Receipt(id=receipt_id, tenant_id=TENANT, expense_id=expense_id, object_key=key,
                       ocr_status=ReceiptOcrStatus.pendente))
        await db.commit()

    minio.objects[key] = TEXT
    reset_ocr_worker_state()
    configure_ocr_worker(session_factory=sessions, storage=make_storage())
    try:
        with patch("app.modules.ocr.worker.pytesseract.image_to_string") as tesseract:
            with patch("app.modules.ocr.worker._extract_with_llm") as llm:
                # Conteúdo recusado é falha permanente: marca `falhou` na hora, sem as 3 tentativas.
                result = process_receipt_ocr(str(receipt_id), str(TENANT))
        tesseract.assert_not_called()
        llm.assert_not_called()
    finally:
        reset_ocr_worker_state()

    assert result == {"receipt_id": str(receipt_id), "ocr_status": "falhou"}
    assert not minio.has(key)
    async with sessions() as db:
        assert (await db.get(Receipt, receipt_id)).ocr_status == ReceiptOcrStatus.falhou
    await engine.dispose()


# ---- PUT interno do servidor (seed de demonstração) ----------------------------------------------

def test_internal_upload_sends_a_valid_file_to_the_internal_endpoint(minio):
    key = receipt_key("jpg")
    make_storage().upload_receipt(TENANT, key, JPEG)
    assert minio.objects[key] == JPEG
    assert [(m, host) for m, host, _ in minio.calls] == [("PUT", "minio:9000")]


@pytest.mark.parametrize("ext,content_type,body", [
    ("jpg", "image/jpeg", TEXT),   # o .txt do relatório, agora no PUT interno
    ("jpg", "image/jpeg", PNG),    # imagem de outro tipo
    ("png", "image/png", EXE),
    ("pdf", "application/pdf", JPEG),
    ("jpg", "image/png", PNG),     # tipo declarado não bate com a extensão da chave
])
def test_internal_upload_refuses_content_that_does_not_match_before_sending(
    minio, ext, content_type, body
):
    key = receipt_key(ext)
    with pytest.raises(InvalidReceiptUpload):
        make_storage().upload_receipt(TENANT, key, body, content_type=content_type)
    assert minio.calls == [] and not minio.has(key)


def test_the_demo_seed_images_pass_the_content_check_end_to_end(minio):
    """O seed envia JPEG renderizado pelo PUT interno; a conferência nova não pode barrá-lo."""
    from app.db.seed_demo import NotaDemo, chave_da_nota, renderizar_nota

    key = chave_da_nota(TENANT, uuid4())
    nota = NotaDemo(tenant_id=TENANT, object_key=key, estabelecimento="Restaurante Central",
                    cnpj="11.222.333/0001-81", cliente="Empresa A", categoria="Alimentação",
                    valor=Decimal("58.90"), data=date(2026, 11, 2))
    storage = make_storage()

    storage.upload_receipt(TENANT, key, renderizar_nota(nota))

    content = storage.fetch_verified_receipt(TENANT, key)
    assert content.mime_type == "image/jpeg" and minio.has(key)


# ---- POST /uploads/receipts/confirm: o app confere antes de registrar a despesa -----------------

@pytest.mark.anyio
async def test_confirm_refuses_and_removes_a_text_file_sent_as_jpeg(monkeypatch):
    """Roteiro do relatório de ponta a ponta: pede a URL, "envia" um .txt como JPEG, confirma."""
    flow = await build_flow(monkeypatch)
    try:
        upload = await flow.client.post(
            "/uploads/receipts", json={"content_type": "image/jpeg", "size_bytes": len(TEXT)}
        )
        assert upload.status_code == 201
        key = upload.json()["object_key"]
        flow.minio.objects[key] = TEXT  # o MinIO aceita: a URL só assina tipo e tamanho

        confirm = await flow.client.post("/uploads/receipts/confirm", json={"object_key": key})

        assert confirm.status_code == 422
        assert "não corresponde ao formato declarado" in confirm.json()["detail"]
        assert not flow.minio.has(key)
    finally:
        await flow.close()


@pytest.mark.anyio
@pytest.mark.parametrize("ext,body,mime", [
    ("jpg", JPEG, "image/jpeg"), ("png", PNG, "image/png"), ("pdf", PDF, "application/pdf"),
])
async def test_confirm_accepts_a_real_file_and_reports_the_detected_type(
    monkeypatch, ext, body, mime
):
    flow = await build_flow(monkeypatch)
    try:
        key = owned_key(flow.app, OWNER, ext)
        flow.minio.objects[key] = body
        response = await flow.client.post("/uploads/receipts/confirm", json={"object_key": key})
        assert response.status_code == 200
        assert response.json() == {
            "object_key": key, "content_type": mime, "size_bytes": len(body)
        }
        assert flow.minio.has(key)
        assert "sha256" not in response.json(), "o hash fica no comprovante, não vai ao cliente"
    finally:
        await flow.close()


@pytest.mark.anyio
async def test_confirm_stores_the_server_computed_sha256_on_the_existing_receipt(monkeypatch):
    flow = await build_flow(monkeypatch)
    try:
        assert (await flow.receipt(flow.owner_key)).content_sha256 is None
        flow.minio.objects[flow.owner_key] = JPEG

        response = await flow.client.post(
            "/uploads/receipts/confirm", json={"object_key": flow.owner_key}
        )

        assert response.status_code == 200
        assert (await flow.receipt(flow.owner_key)).content_sha256 == hashlib.sha256(JPEG).hexdigest()
        # a nota do colega não é tocada
        assert (await flow.receipt(flow.colleague_key)).content_sha256 is None
    finally:
        await flow.close()


@pytest.mark.anyio
async def test_confirm_of_an_invalid_attached_file_removes_it_and_stores_no_hash(monkeypatch):
    flow = await build_flow(monkeypatch)
    try:
        flow.minio.objects[flow.owner_key] = TEXT
        response = await flow.client.post(
            "/uploads/receipts/confirm", json={"object_key": flow.owner_key}
        )
        assert response.status_code == 422
        assert not flow.minio.has(flow.owner_key)
        assert (await flow.receipt(flow.owner_key)).content_sha256 is None
    finally:
        await flow.close()


@pytest.mark.anyio
async def test_confirm_is_404_for_the_receipt_of_another_collaborator_and_touches_nothing(
    monkeypatch,
):
    flow = await build_flow(monkeypatch, user=COLLEAGUE)
    try:
        flow.minio.objects[flow.owner_key] = TEXT  # nem apagar a nota alheia o colega consegue
        response = await flow.client.post(
            "/uploads/receipts/confirm", json={"object_key": flow.owner_key}
        )
        assert response.status_code == 404
        assert flow.minio.calls == []
        assert flow.minio.has(flow.owner_key)
        assert (await flow.receipt(flow.owner_key)).content_sha256 is None
    finally:
        await flow.close()


@pytest.mark.anyio
async def test_confirm_is_for_collaborators_only_and_stays_inside_the_tenant(monkeypatch):
    flow = await build_flow(monkeypatch, user=ADMIN)
    try:
        key = receipt_key("jpg")
        flow.minio.objects[key] = JPEG
        denied = await flow.client.post("/uploads/receipts/confirm", json={"object_key": key})
        assert denied.status_code == 403

        flow.act_as(OWNER)
        foreign = await flow.client.post(
            "/uploads/receipts/confirm", json={"object_key": receipt_key("jpg", tenant=OTHER_TENANT)}
        )
        assert foreign.status_code == 404
        arbitrary = await flow.client.post(
            "/uploads/receipts/confirm", json={"object_key": f"{TENANT}/receipts/qualquer.jpg"}
        )
        assert arbitrary.status_code == 404
        assert flow.minio.calls == []
    finally:
        await flow.close()


@pytest.mark.anyio
async def test_confirm_maps_missing_object_to_404_and_storage_failure_to_503(monkeypatch):
    flow = await build_flow(monkeypatch)
    try:
        key = owned_key(flow.app, OWNER)
        missing = await flow.client.post("/uploads/receipts/confirm", json={"object_key": key})
        assert (missing.status_code, missing.json()["detail"]) == (404, "Nota não encontrada")

        flow.minio.objects[key] = JPEG
        flow.minio.fail = 500
        down = await flow.client.post("/uploads/receipts/confirm", json={"object_key": key})
        assert (down.status_code, down.json()["detail"]) == (
            503, "Armazenamento de notas indisponível"
        )
    finally:
        await flow.close()


def test_confirm_route_is_documented_in_openapi_like_the_other_upload_routes():
    from app.infrastructure.settings import Settings
    from app.main import create_app

    schema = create_app(Settings(
        jwt_secret="test-only-signing-key-with-at-least-32-bytes", _env_file=None,
    )).openapi()
    operation = schema["paths"]["/uploads/receipts/confirm"]["post"]
    assert operation["summary"] and operation["security"] == [{"BearerAuth": []}]
    for code in ("401", "403", "404", "422", "503"):
        body = operation["responses"][code]["content"]["application/json"]
        assert body["schema"]["$ref"].endswith("/ErrorResponse")
        assert body["example"]["detail"]
    for name in ("ReceiptConfirmRequest", "ReceiptConfirmResponse"):
        assert schema["components"]["schemas"][name].get("examples"), name
    read = schema["paths"]["/uploads/receipts/read"]["post"]["responses"]
    assert {"401", "403", "404", "503"} <= set(read)
