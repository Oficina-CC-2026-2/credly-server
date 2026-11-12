from uuid import uuid4

import httpx
import pytest

from app.core.object_storage import InvalidReceiptUpload, S3ReceiptStorage

TENANT = uuid4()

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 300
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 300
PDF = b"%PDF-1.7\n" + b"0" * 300
EXE = b"MZ\x90\x00" + b"\x00" * 300


def storage() -> S3ReceiptStorage:
    return S3ReceiptStorage(
        endpoint="http://minio.test:9000",
        access_key="test-access",
        secret_key="test-secret-key-123",
        bucket="credly-receipts",
    )


def fake_minio(body: bytes, status: int = 206, seen: list | None = None) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(status, content=body)
    return httpx.Client(transport=httpx.MockTransport(handler))


def key(ext: str, tenant=TENANT) -> str:
    return f"{tenant}/receipts/{uuid4()}.{ext}"


@pytest.mark.parametrize("ext,body,mime", [
    ("jpg", JPEG, "image/jpeg"),
    ("png", PNG, "image/png"),
    ("pdf", PDF, "application/pdf"),
])
def test_aceita_arquivo_legitimo(ext, body, mime):
    assert storage().verify_receipt_content(TENANT, key(ext), client=fake_minio(body)) == mime


def test_le_so_o_inicio_do_arquivo():
    seen = []
    storage().verify_receipt_content(TENANT, key("jpg"), client=fake_minio(JPEG, seen=seen))
    assert seen[0].headers["Range"] == "bytes=0-2047"


def test_rejeita_executavel_disfarcado_de_jpg():
    with pytest.raises(InvalidReceiptUpload):
        storage().verify_receipt_content(TENANT, key("jpg"), client=fake_minio(EXE))


def test_rejeita_png_com_extensao_jpg():
    with pytest.raises(InvalidReceiptUpload):
        storage().verify_receipt_content(TENANT, key("jpg"), client=fake_minio(PNG))


def test_rejeita_objeto_inexistente():
    with pytest.raises(InvalidReceiptUpload):
        storage().verify_receipt_content(TENANT, key("jpg"), client=fake_minio(b"", status=404))


def test_rejeita_chave_de_outro_tenant():
    with pytest.raises(InvalidReceiptUpload):
        storage().verify_receipt_content(TENANT, key("jpg", tenant=uuid4()), client=fake_minio(JPEG))