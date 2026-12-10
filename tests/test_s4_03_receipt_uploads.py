from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from receipt_flow_support import build_flow

from app.core.object_storage import InvalidReceiptUpload, S3ReceiptStorage
from app.domain.auth import AuthenticatedUser
from app.infrastructure.settings import Settings
from app.main import create_app
from app.presentation.http.dependencies import get_current_user


TENANT_A = UUID("bc715849-43e7-4ffd-9a02-f1d886be6567")
TENANT_B = UUID("74377a81-dd68-4f36-b2ef-09bbe9db260a")
SECRET = "s4-03-tests-use-a-secret-longer-than-32-bytes"


def storage() -> S3ReceiptStorage:
    return S3ReceiptStorage(
        endpoint="http://localhost:9000",
        access_key="test-access",
        secret_key="test-secret",
        bucket="private-receipts",
        expires_in=300,
        max_size_bytes=10 * 1024 * 1024,
    )


def test_upload_url_is_short_lived_tenant_scoped_and_signs_required_headers() -> None:
    result = storage().create_receipt_upload(
        TENANT_A, content_type="image/jpeg", size_bytes=1024
    )
    parsed = urlsplit(result.url)
    query = parse_qs(parsed.query)

    assert result.object_key.startswith(f"{TENANT_A}/receipts/")
    assert result.object_key.endswith(".jpg")
    assert query["X-Amz-Expires"] == ["300"]
    assert unquote(query["X-Amz-SignedHeaders"][0]) == "content-length;content-type;host"
    assert result.headers == {"Content-Length": "1024", "Content-Type": "image/jpeg"}
    assert "X-Amz-Signature" in query


def test_offline_retry_reuses_the_same_private_object_key() -> None:
    operation_id = uuid4()
    first = storage().create_receipt_upload(
        TENANT_A, content_type="image/jpeg", size_bytes=1024, object_id=operation_id
    )
    retry = storage().create_receipt_upload(
        TENANT_A, content_type="image/jpeg", size_bytes=1024, object_id=operation_id
    )
    assert first.object_key == retry.object_key
    assert first.object_key.endswith(f"/{operation_id}.jpg")


@pytest.mark.parametrize(
    ("content_type", "suffix"),
    [("image/jpeg", ".jpg"), ("image/png", ".png"), ("application/pdf", ".pdf")],
)
def test_only_supported_receipt_formats_are_accepted(content_type: str, suffix: str) -> None:
    assert storage().create_receipt_upload(
        TENANT_A, content_type=content_type, size_bytes=1
    ).object_key.endswith(suffix)


def test_invalid_format_and_oversized_receipt_are_rejected() -> None:
    with pytest.raises(InvalidReceiptUpload, match="Formato inválido"):
        storage().create_receipt_upload(TENANT_A, content_type="image/gif", size_bytes=1)
    with pytest.raises(InvalidReceiptUpload, match="10 MB"):
        storage().create_receipt_upload(
            TENANT_A, content_type="image/png", size_bytes=10 * 1024 * 1024 + 1
        )


def test_read_url_rejects_another_tenants_key() -> None:
    own_key = f"{TENANT_A}/receipts/{uuid4()}.pdf"
    result = storage().create_receipt_read_url(TENANT_A, own_key)
    assert result.object_key == own_key
    assert "X-Amz-Signature=" in result.url
    assert own_key not in repr(result)
    assert result.url not in repr(result)

    with pytest.raises(InvalidReceiptUpload, match="tenant"):
        storage().create_receipt_read_url(
            TENANT_A, f"{TENANT_B}/receipts/{uuid4()}.pdf"
        )


@pytest.mark.parametrize(
    "object_key",
    [
        f"{TENANT_A}/receipts/arbitrary.pdf",
        f"{TENANT_A}/receipts/{uuid4()}.exe",
        f"{TENANT_A}/receipts/nested/{uuid4()}.jpg",
        f"{TENANT_A}/receipts/../{uuid4()}.jpg",
    ],
)
def test_read_url_only_accepts_keys_generated_by_the_receipt_service(
    object_key: str,
) -> None:
    with pytest.raises(InvalidReceiptUpload, match="tenant"):
        storage().create_receipt_read_url(TENANT_A, object_key)


@pytest.mark.parametrize(
    "endpoint",
    [
        "ftp://localhost:9000",
        "http://user:password@localhost:9000",
        "http://localhost:9000/internal",
        "http://localhost:9000?secret=value",
    ],
)
def test_storage_rejects_ambiguous_or_credential_bearing_endpoints(endpoint: str) -> None:
    with pytest.raises(ValueError, match="endpoint"):
        S3ReceiptStorage(
            endpoint=endpoint,
            access_key="access",
            secret_key="secret",
            bucket="private-receipts",
        )


def test_development_bucket_is_initialized_without_anonymous_access() -> None:
    compose = (Path(__file__).resolve().parents[1] / "docker-compose.yml").read_text()
    assert "image: credly-minio:local" in compose
    assert "dockerfile: docker/minio/Dockerfile" in compose
    assert '"${MINIO_HOST_IP:-127.0.0.1}:9000:9000"' in compose
    assert '"127.0.0.1:9001:9001"' in compose
    assert "github.com/minio/minio@${MINIO_VERSION}" in (
        Path(__file__).resolve().parents[1] / "docker/minio/Dockerfile"
    ).read_text()
    assert "mc mb --ignore-existing" in compose
    assert "mc anonymous set none" in compose


@pytest.mark.anyio
async def test_http_upload_and_read_contracts_use_authenticated_tenant(monkeypatch) -> None:
    flow = await build_flow(monkeypatch)  # colaborador dono de um comprovante já vinculado
    try:
        upload = await flow.client.post(
            "/uploads/receipts",
            json={"content_type": "application/pdf", "size_bytes": 4096},
        )
        assert upload.status_code == 201
        payload = upload.json()
        assert payload["object_key"].startswith(f"{TENANT_A}/receipts/")
        assert payload["expires_in"] == 300

        # A leitura confere o dono: a chave recém-emitida ainda não tem comprovante (404);
        # a de um comprovante do próprio colaborador responde 200.
        flow.minio.objects[payload["object_key"]] = b"%PDF-1.7 x"
        assert (await flow.client.post(
            "/uploads/receipts/read", json={"object_key": payload["object_key"]}
        )).status_code == 404
        flow.minio.objects[flow.owner_key] = b"\xff\xd8\xff\xe0 x"
        read = await flow.client.post(
            "/uploads/receipts/read", json={"object_key": flow.owner_key}
        )
        assert read.status_code == 200
        assert read.json()["object_key"] == flow.owner_key
    finally:
        await flow.close()


@pytest.mark.anyio
async def test_http_rejects_wrong_role_type_size_and_cross_tenant_read() -> None:
    app = create_app(Settings(jwt_secret=SECRET, database_url=None, _env_file=None))

    async def admin() -> AuthenticatedUser:
        return AuthenticatedUser(id=uuid4(), tenant_id=TENANT_A, role="admin")

    app.dependency_overrides[get_current_user] = admin
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post(
            "/uploads/receipts", json={"content_type": "image/png", "size_bytes": 1}
        )).status_code == 403
        other_key = f"{TENANT_B}/receipts/{uuid4()}.jpg"
        assert (await client.post(
            "/uploads/receipts/read", json={"object_key": other_key}
        )).status_code == 404

    async def collaborator() -> AuthenticatedUser:
        return AuthenticatedUser(id=uuid4(), tenant_id=TENANT_A, role="colaborador")

    app.dependency_overrides[get_current_user] = collaborator
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post(
            "/uploads/receipts", json={"content_type": "image/gif", "size_bytes": 1}
        )).status_code == 422
        assert (await client.post(
            "/uploads/receipts",
            json={"content_type": "image/jpeg", "size_bytes": 10 * 1024 * 1024 + 1},
        )).status_code == 422


def test_private_receipt_values_are_not_written_to_application_logs(caplog) -> None:
    caplog.set_level("DEBUG")
    result = storage().create_receipt_upload(
        TENANT_A, content_type="image/jpeg", size_bytes=128
    )
    storage().create_receipt_read_url(TENANT_A, result.object_key)

    output = caplog.text
    assert result.object_key not in output
    assert result.url not in output
