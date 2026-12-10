"""Cenário compartilhado dos testes de upload de comprovantes.

`FakeMinio` substitui `urllib.request.urlopen` e guarda os objetos em memória: GET lê, HEAD
confere, PUT grava e DELETE apaga, como o MinIO. Assim os testes provam o estado final do
armazenamento ("o arquivo recusado sumiu") e não só que um método foi chamado.
"""
import io
import urllib.error
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from urllib.parse import unquote, urlsplit
from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.object_storage import S3ReceiptStorage
from app.db.postgres.models import (
    Base, Expense, ExpenseCategory, Receipt, Tenant, Trip, TripStatus, User, UserRole,
)
from app.domain.auth import AuthenticatedUser
from app.infrastructure.settings import Settings
from app.main import create_app
from app.presentation.http.dependencies import get_current_user

TENANT = UUID("bc715849-43e7-4ffd-9a02-f1d886be6567")
OTHER_TENANT = UUID("74377a81-dd68-4f36-b2ef-09bbe9db260a")
OWNER_ID = UUID("c3333333-3333-3333-3333-333333333333")
COLLEAGUE_ID = UUID("c3333333-3333-3333-3333-333333333334")
ADMIN_ID = UUID("d4444444-4444-4444-4444-444444444444")
FINANCEIRO_ID = UUID("f0000000-0000-0000-0000-000000000001")
BUCKET = "private-receipts"
SECRET = "receipt-flow-tests-use-a-secret-longer-than-32-bytes"

JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-body" * 40
PNG = b"\x89PNG\r\n\x1a\n" + b"png-body" * 40
PDF = b"%PDF-1.7\n" + b"pdf-body" * 40
TEXT = b"Isto e um arquivo de texto comum, nao uma imagem.\n" * 8
EXE = b"MZ\x90\x00" + b"\x00" * 200

OWNER = AuthenticatedUser(id=OWNER_ID, tenant_id=TENANT, role="colaborador")
COLLEAGUE = AuthenticatedUser(id=COLLEAGUE_ID, tenant_id=TENANT, role="colaborador")
ADMIN = AuthenticatedUser(id=ADMIN_ID, tenant_id=TENANT, role="admin")
FINANCEIRO = AuthenticatedUser(id=FINANCEIRO_ID, tenant_id=TENANT, role="financeiro")
OTHER_TENANT_ADMIN = AuthenticatedUser(id=uuid4(), tenant_id=OTHER_TENANT, role="admin")


def receipt_key(ext: str = "jpg", tenant: UUID = TENANT) -> str:
    return f"{tenant}/receipts/{uuid4()}.{ext}"


def make_storage(**extra) -> S3ReceiptStorage:
    return S3ReceiptStorage(
        endpoint="http://localhost:9000",
        internal_endpoint="http://minio:9000",
        access_key="access",
        secret_key="secret",
        bucket=BUCKET,
        **extra,
    )


class FakeResponse:
    def __init__(self, status: int, body: bytes = b"") -> None:
        self.status = status
        self._body = io.BytesIO(body)

    def read(self, size: int = -1) -> bytes:
        return self._body.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeMinio:
    """Armazenamento em memória no lugar de `urllib.request.urlopen`."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.calls: list[tuple[str, str, str]] = []  # (método, host, chave)
        self.fail: object | None = None  # status HTTP (int) ou exceção para qualquer chamada
        self.fail_delete: int | None = None
        self.read_sizes: list[int] = []

    def has(self, key: str) -> bool:
        return key in self.objects

    def methods(self) -> list[str]:
        return [method for method, _, _ in self.calls]

    def __call__(self, request, timeout=None):
        parts = urlsplit(request.full_url)
        key = unquote(parts.path.removeprefix(f"/{BUCKET}/"))
        method = request.get_method()
        self.calls.append((method, parts.netloc, key))
        failure = self.fail_delete if method == "DELETE" and self.fail_delete else self.fail
        if isinstance(failure, BaseException):
            raise failure
        if isinstance(failure, int):
            raise urllib.error.HTTPError(request.full_url, failure, "x", {}, io.BytesIO())
        if method == "PUT":
            self.objects[key] = request.data
            return FakeResponse(200)
        if method == "DELETE":
            self.objects.pop(key, None)
            return FakeResponse(204)
        if key not in self.objects:
            raise urllib.error.HTTPError(request.full_url, 404, "x", {}, io.BytesIO())
        if method == "HEAD":
            return FakeResponse(200)
        body = self.objects[key]
        response = FakeResponse(200, body)
        original = response.read

        def tracked(size=-1):
            self.read_sizes.append(size)
            return original(size)

        response.read = tracked
        return response


@dataclass
class Flow:
    """App com SQLite em memória, MinIO falso e um comprovante vinculado a cada colaborador."""

    app: object
    client: AsyncClient
    engine: object
    sessions: object
    minio: FakeMinio
    current: dict
    owner_key: str
    colleague_key: str

    def act_as(self, user: AuthenticatedUser) -> None:
        self.current["user"] = user

    async def receipt(self, key: str) -> Receipt | None:
        from sqlalchemy import select

        async with self.sessions() as db:
            return await db.scalar(select(Receipt).where(Receipt.object_key == key))

    async def close(self) -> None:
        await self.client.aclose()
        await self.engine.dispose()


async def _add_trip_with_receipt(db, owner_id: UUID, category_id: UUID, key: str) -> None:
    trip = Trip(tenant_id=TENANT, user_id=owner_id, origin_city="Brasília",
                start_date=date(2026, 11, 1), status=TripStatus.aberta)
    db.add(trip)
    await db.flush()
    expense_id = uuid4()
    db.add(Expense(id=expense_id, tenant_id=TENANT, trip_id=trip.id, category_id=category_id,
                   amount=Decimal("10.00"), expense_date=date(2026, 11, 2),
                   status="registrada", has_receipt=True, policy_reasons=[]))
    await db.flush()
    db.add(Receipt(tenant_id=TENANT, expense_id=expense_id, object_key=key))


async def build_flow(monkeypatch, *, user: AuthenticatedUser = OWNER) -> Flow:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:", poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    owner_key, colleague_key = receipt_key("jpg"), receipt_key("jpg")
    category = uuid4()
    async with sessions() as db:
        db.add(Tenant(id=TENANT, name="A", cnpj="11222333000181", status="ativo"))
        await db.flush()
        for user_id, name in ((OWNER_ID, "Dono"), (COLLEAGUE_ID, "Colega")):
            db.add(User(id=user_id, tenant_id=TENANT, name=name, email=f"{name}@a.com".lower(),
                        hashed_password="x", role=UserRole.colaborador))
        db.add(ExpenseCategory(id=category, tenant_id=TENANT, name="Extra"))
        await db.flush()
        await _add_trip_with_receipt(db, OWNER_ID, category, owner_key)
        await _add_trip_with_receipt(db, COLLEAGUE_ID, category, colleague_key)
        await db.commit()

    minio = FakeMinio()
    monkeypatch.setattr("app.core.object_storage.urllib.request.urlopen", minio)
    app = create_app(Settings(jwt_secret=SECRET, database_url=None, _env_file=None))
    app.state.receipt_storage = make_storage()
    app.state.tenant_sessions = sessions
    current = {"user": user}

    async def who():
        return current["user"]

    app.dependency_overrides[get_current_user] = who
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    return Flow(app, client, engine, sessions, minio, current, owner_key, colleague_key)
