"""S3ReceiptStorage: apagar objeto (DELETE), conferir existência (HEAD) e o uso nos endpoints."""
import io
import logging
import urllib.error
import urllib.request
from datetime import date, datetime
from decimal import Decimal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.object_storage import InvalidReceiptUpload, ReceiptStorageError, S3ReceiptStorage
from app.db.postgres.models import (
    Base, Expense, ExpenseCategory, Receipt, Tenant, Trip, TripStatus, User, UserRole,
)
from app.domain.auth import AuthenticatedUser
from app.infrastructure.settings import Settings
from app.main import create_app
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.trips import session as trips_session
from receipt_flow_support import build_flow

TENANT = UUID("bc715849-43e7-4ffd-9a02-f1d886be6567")
OTHER_TENANT = UUID("74377a81-dd68-4f36-b2ef-09bbe9db260a")
KEY = f"{TENANT}/receipts/4d3c2b1a-0f9e-4d8c-b7a6-5e4d3c2b1a0f.jpg"
SECRET = "receipt-delete-tests-use-a-secret-longer-than-32-bytes"


def storage(**extra) -> S3ReceiptStorage:
    return S3ReceiptStorage(
        endpoint="http://localhost:9000", access_key="access", secret_key="secret",
        bucket="private-receipts", **extra,
    )


class FakeResponse:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class UrlopenRecorder:
    """Substitui urllib.request.urlopen: guarda método e URL, responde com o programado."""

    def __init__(self, outcome=204):
        self.outcome = outcome
        self.calls: list[tuple[str, str]] = []
        self.requests: list[urllib.request.Request] = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        self.calls.append((request.get_method(), request.full_url))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        if isinstance(self.outcome, int) and self.outcome >= 400:
            raise urllib.error.HTTPError(request.full_url, self.outcome, "x", {}, io.BytesIO())
        return FakeResponse(self.outcome)


@pytest.fixture
def urlopen(monkeypatch):
    recorder = UrlopenRecorder()
    monkeypatch.setattr("app.core.object_storage.urllib.request.urlopen", recorder)
    return recorder


def test_delete_sends_a_signed_delete_to_the_object(urlopen):
    storage().delete_receipt(TENANT, KEY)

    (method, url), = urlopen.calls
    assert method == "DELETE"
    assert urlsplit(url).path == f"/private-receipts/{KEY}"
    assert "X-Amz-Signature=" in url


def test_server_side_calls_use_the_internal_endpoint(urlopen):
    internal = storage(internal_endpoint="http://minio:9000")
    internal.delete_receipt(TENANT, KEY)
    internal.receipt_exists(TENANT, KEY)

    assert [urlsplit(url).netloc for _, url in urlopen.calls] == ["minio:9000", "minio:9000"]
    # as URLs entregues ao app continuam apontando para o endereço público
    assert urlsplit(internal.create_receipt_read_url(TENANT, KEY).url).netloc == "localhost:9000"


def test_signature_is_bound_to_the_host_that_receives_the_request(urlopen):
    internal = storage(internal_endpoint="http://minio:9000")
    internal.receipt_exists(TENANT, KEY)
    (_, url), = urlopen.calls
    assert "X-Amz-SignedHeaders=host" in url
    # mesma chave e mesmo instante em hosts diferentes dão assinaturas diferentes
    now = datetime(2026, 11, 19, 12, 0, 0)
    public = internal._presign("HEAD", KEY, now=now)
    private = internal._presign("HEAD", KEY, now=now, internal=True)
    assert public.split("X-Amz-Signature=")[1] != private.split("X-Amz-Signature=")[1]


def test_upload_sends_a_signed_put_with_the_bytes_to_the_internal_endpoint(urlopen):
    internal = storage(internal_endpoint="http://minio:9000")
    internal.upload_receipt(TENANT, KEY, b"\xff\xd8\xff-jpeg")

    (request,) = urlopen.requests
    assert request.get_method() == "PUT" and request.data == b"\xff\xd8\xff-jpeg"
    assert urlsplit(request.full_url).netloc == "minio:9000"
    assert urlsplit(request.full_url).path == f"/private-receipts/{KEY}"
    # tamanho e tipo entram na assinatura, como nas URLs de envio do app
    assert "X-Amz-SignedHeaders=content-length%3Bcontent-type%3Bhost" in request.full_url
    assert request.get_header("Content-type") == "image/jpeg"


def test_upload_refuses_foreign_keys_bad_types_and_oversized_bodies(urlopen):
    small = storage(max_size_bytes=4)
    with pytest.raises(InvalidReceiptUpload):
        small.upload_receipt(TENANT, f"{OTHER_TENANT}/receipts/{uuid4()}.jpg", b"x")
    with pytest.raises(InvalidReceiptUpload):
        small.upload_receipt(TENANT, KEY, b"x", content_type="text/html")
    with pytest.raises(InvalidReceiptUpload):
        small.upload_receipt(TENANT, KEY, b"12345")
    with pytest.raises(InvalidReceiptUpload):
        small.upload_receipt(TENANT, KEY, b"")
    assert urlopen.requests == []


@pytest.mark.parametrize("outcome", [500, 403, urllib.error.URLError("refused"), TimeoutError()])
def test_upload_failures_raise_without_leaking_url_or_key(urlopen, outcome):
    urlopen.outcome = outcome
    with pytest.raises(ReceiptStorageError) as exc:
        storage().upload_receipt(TENANT, KEY, b"\xff\xd8\xff-jpeg")
    assert KEY not in str(exc.value) and "X-Amz" not in str(exc.value)


def test_delete_of_a_missing_object_is_not_an_error(urlopen):
    urlopen.outcome = 404
    storage().delete_receipt(TENANT, KEY)


@pytest.mark.parametrize("outcome", [500, 403, urllib.error.URLError("refused"), TimeoutError()])
def test_delete_failures_raise_without_leaking_url_or_key(urlopen, outcome):
    urlopen.outcome = outcome
    with pytest.raises(ReceiptStorageError) as exc:
        storage().delete_receipt(TENANT, KEY)
    assert KEY not in str(exc.value) and "X-Amz" not in str(exc.value)


def test_delete_and_exists_refuse_keys_of_another_tenant(urlopen):
    foreign = f"{OTHER_TENANT}/receipts/{uuid4()}.pdf"
    for call in (storage().delete_receipt, storage().receipt_exists):
        with pytest.raises(InvalidReceiptUpload):
            call(TENANT, foreign)
        with pytest.raises(InvalidReceiptUpload):
            call(TENANT, f"{TENANT}/receipts/../{OTHER_TENANT}/receipts/x.jpg")
    assert urlopen.calls == []


def test_exists_maps_head_status(urlopen):
    assert storage().receipt_exists(TENANT, KEY) is True
    assert urlopen.calls[0][0] == "HEAD"
    urlopen.outcome = 404
    assert storage().receipt_exists(TENANT, KEY) is False
    urlopen.outcome = 503
    with pytest.raises(ReceiptStorageError):
        storage().receipt_exists(TENANT, KEY)


# ---- POST /uploads/receipts/read -------------------------------------------------------------

async def _read_client(monkeypatch, *, exists: bool | Exception):
    """App com um comprovante de KEY vinculado ao próprio colaborador que lê."""
    def receipt_exists(self, tenant_id, object_key, timeout=5.0):
        if isinstance(exists, Exception):
            raise exists
        return exists

    monkeypatch.setattr(S3ReceiptStorage, "receipt_exists", receipt_exists)
    flow = await build_flow(monkeypatch)
    async with flow.sessions() as db:
        receipt = await db.scalar(select(Receipt).where(Receipt.object_key == flow.owner_key))
        receipt.object_key = KEY
        await db.commit()
    return flow


@pytest.mark.anyio
async def test_read_url_is_404_for_a_key_that_is_not_in_storage(monkeypatch):
    flow = await _read_client(monkeypatch, exists=False)
    try:
        response = await flow.client.post("/uploads/receipts/read", json={"object_key": KEY})
    finally:
        await flow.close()
    assert (response.status_code, response.json()["detail"]) == (404, "Nota não encontrada")


@pytest.mark.anyio
async def test_read_url_is_503_when_storage_is_down_and_200_when_object_exists(monkeypatch):
    flow = await _read_client(monkeypatch, exists=ReceiptStorageError("down"))
    try:
        assert (await flow.client.post(
            "/uploads/receipts/read", json={"object_key": KEY})).status_code == 503
    finally:
        await flow.close()
    flow = await _read_client(monkeypatch, exists=True)
    try:
        ok = await flow.client.post("/uploads/receipts/read", json={"object_key": KEY})
    finally:
        await flow.close()
    assert ok.status_code == 200 and ok.json()["object_key"] == KEY


# ---- DELETE /expenses/{id} -------------------------------------------------------------------

class RecordingStorage:
    def __init__(self, error: Exception | None = None):
        self.error = error
        self.deleted: list[tuple[UUID, str]] = []

    def delete_receipt(self, tenant_id, object_key):
        if self.error is not None:
            raise self.error
        self.deleted.append((tenant_id, object_key))


async def _expense_scenario(receipt_storage):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    owner, category = uuid4(), uuid4()
    expense_id = uuid4()
    async with sessions() as db:
        db.add(Tenant(id=TENANT, name="A", cnpj="11222333000181", status="ativo"))
        await db.flush()
        db.add(User(id=owner, tenant_id=TENANT, name="Dono", email="d@a.com",
                    hashed_password="x", role=UserRole.colaborador))
        db.add(ExpenseCategory(id=category, tenant_id=TENANT, name="Extra"))
        await db.flush()
        trip = Trip(tenant_id=TENANT, user_id=owner, origin_city="Brasília",
                    start_date=date(2026, 11, 1), status=TripStatus.aberta)
        db.add(trip)
        await db.flush()
        db.add(Expense(id=expense_id, tenant_id=TENANT, trip_id=trip.id, category_id=category,
                       amount=Decimal("10.00"), expense_date=date(2026, 11, 2),
                       status="registrada", has_receipt=True, policy_reasons=[]))
        await db.flush()
        db.add(Receipt(tenant_id=TENANT, expense_id=expense_id, object_key=KEY))
        await db.commit()

    app = create_app(Settings(jwt_secret=SECRET, database_url=None, _env_file=None))
    app.state.receipt_storage = receipt_storage

    async def current():
        return AuthenticatedUser(id=owner, tenant_id=TENANT, role="colaborador")

    async def session_override():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_current_user] = current
    app.dependency_overrides[trips_session] = session_override
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    return engine, sessions, client, expense_id


async def _rows(sessions, expense_id):
    async with sessions() as db:
        return await db.get(Expense, expense_id), await db.scalar(
            select(Receipt).where(Receipt.expense_id == expense_id))


@pytest.mark.anyio
async def test_deleting_an_expense_deletes_the_receipt_object():
    fake = RecordingStorage()
    engine, sessions, client, expense_id = await _expense_scenario(fake)
    async with client:
        response = await client.delete(f"/expenses/{expense_id}")
    assert response.status_code == 204
    assert fake.deleted == [(TENANT, KEY)]
    assert await _rows(sessions, expense_id) == (None, None)
    await engine.dispose()


@pytest.mark.anyio
async def test_storage_failure_is_logged_and_does_not_undo_the_delete(caplog):
    fake = RecordingStorage(error=ReceiptStorageError("Armazenamento respondeu 500 a DELETE"))
    engine, sessions, client, expense_id = await _expense_scenario(fake)
    with caplog.at_level(logging.ERROR, logger="credly.notifications"):
        async with client:
            response = await client.delete(f"/expenses/{expense_id}")
    assert response.status_code == 204
    assert await _rows(sessions, expense_id) == (None, None)
    assert "a nota não foi apagada do armazenamento" in caplog.text
    assert str(expense_id) in caplog.text
    assert KEY not in caplog.text
    await engine.dispose()
