import asyncio
import os
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import SecretStr
from pymongo.errors import AutoReconnect
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from app.core.middleware.tenant_context import tenant_context
from app.db.mongo.collections import MongoReceiptOcrCollection, OcrStorageUnavailable
from app.db.postgres.models import (
    Base, Expense, ExpenseCategory, Receipt, ReceiptOcrStatus, Tenant, Trip, TripStatus, User, UserRole,
)
from app.db.session import async_session_factory
from app.db.session import engine as tenant_engine
from app.domain.auth import AuthUser
from app.infrastructure.settings import get_settings
from app.infrastructure.tokens import TokenService
from app.main import create_app
from app.modules.expenses.ocr import ReceiptOcrResult, persist_receipt_ocr
from app.presentation.http.trips import receipt_ocr_collection, session


@pytest.fixture
def anyio_backend():
    return "asyncio"


class MemoryMongo:
    def __init__(self):
        self.documents = {}
        self.unavailable = False

    async def find_one_and_update(self, query, update, *, upsert, return_document, projection):
        if self.unavailable:
            raise AutoReconnect()
        assert upsert and return_document
        document = self.documents.setdefault(query["_id"], update["$setOnInsert"])
        assert all(document[key] == value for key, value in query.items())
        return {"_id": document["_id"], **{key: document[key] for key in projection}}

    async def find_one(self, query, *, projection=None):
        if self.unavailable:
            raise AutoReconnect()
        document = self.documents.get(query["_id"])
        if document is None or any(document.get(key) != value for key, value in query.items()):
            return None
        if projection is None:
            return document
        return {key: document[key] for key, included in projection.items() if included}

    async def count_documents(self, query):
        return sum(all(doc.get(key) == val for key, val in query.items()) for doc in self.documents.values())


@pytest.fixture
async def case():
    settings = get_settings()
    real_databases = os.getenv("S503_REAL_DATABASES") == "1"
    if real_databases:
        engine = create_async_engine(settings.async_database_url)
        mongo_client = AsyncIOMotorClient(settings.mongo_url.get_secret_value())
        raw_mongo = mongo_client[settings.mongo_db][f"test_ocr_{uuid4().hex}"]
        sessions = async_session_factory
    else:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        raw_mongo = MemoryMongo()
        mongo_client = None
        sessions = async_sessionmaker(engine, expire_on_commit=False)

    initial_data = async_sessionmaker(engine, expire_on_commit=False)
    tenant_id, other_tenant_id, owner_id = uuid4(), uuid4(), uuid4()
    trip_id, expense_id, receipt_id = uuid4(), uuid4(), uuid4()
    original_category_id, candidate_category_id, foreign_category_id = uuid4(), uuid4(), uuid4()
    object_key = f"{tenant_id}/receipts/fixture.jpg"

    async with initial_data.begin() as db:
        db.add_all([
            Tenant(
                id=tenant_id, name="Tenant de teste A",
                cnpj=f"{tenant_id.int % 10**14:014d}", plan="pro", status="ativo",
            ),
            Tenant(
                id=other_tenant_id, name="Tenant de teste B",
                cnpj=f"{other_tenant_id.int % 10**14:014d}", plan="pro", status="ativo",
            ),
        ])
        await db.flush()
        db.add_all([
            User(
                id=owner_id, tenant_id=tenant_id, name="Pessoa de teste",
                email="ocr@example.invalid", hashed_password="fixture", role=UserRole.colaborador,
            ),
            ExpenseCategory(id=original_category_id, tenant_id=tenant_id, name="Original", active=True),
            ExpenseCategory(id=candidate_category_id, tenant_id=tenant_id, name="Extraída", active=True),
            ExpenseCategory(id=foreign_category_id, tenant_id=other_tenant_id, name="Outro tenant", active=True),
        ])
        await db.flush()
        db.add(Trip(
            id=trip_id, tenant_id=tenant_id, user_id=owner_id, origin_city="Cidade de teste",
            start_date=date(2026, 11, 6), status=TripStatus.aberta,
        ))
        await db.flush()
        db.add(Expense(
            id=expense_id, tenant_id=tenant_id, trip_id=trip_id, category_id=original_category_id,
            amount=Decimal("50.00"), expense_date=date(2026, 11, 6), status="registrada",
            has_receipt=True, policy_status="alerta", policy_reasons=["Motivo anterior"],
        ))
        await db.flush()
        db.add(Receipt(id=receipt_id, tenant_id=tenant_id, expense_id=expense_id, object_key=object_key))

    result = ReceiptOcrResult.model_validate({
        "tenant_id": tenant_id,
        "receipt_id": receipt_id,
        "object_key": object_key,
        "ocr_text": "DADO_BRUTO_DE_TESTE CPF 000.000.000-00. CNPJ 00.000.000/0000-00",
        "llm_response": {"nested": [{"cpf": "00000000000"}, {"text": "00000000000"}]},
        "extraction": {
            "amount": "80.99", "category_id": candidate_category_id,
            "expense_date": "2026-11-07", "confidence": "0.90",
        },
    })
    data = SimpleNamespace(
        store=MongoReceiptOcrCollection(raw_mongo), raw_mongo=raw_mongo, sessions=sessions,
        initial_data=initial_data, real_databases=real_databases, result=result, tenant=tenant_id,
        other_tenant=other_tenant_id, owner=owner_id, expense=expense_id, receipt=receipt_id,
        original_category=original_category_id, candidate_category=candidate_category_id,
        foreign_category=foreign_category_id, trip=trip_id,
    )
    try:
        yield data
    finally:
        if mongo_client is not None:
            await tenant_engine.dispose()
            await raw_mongo.drop()
            mongo_client.close()
            async with initial_data.begin() as db:
                for model, key in (
                    (Receipt, receipt_id), (Expense, expense_id), (Trip, trip_id),
                    (User, owner_id), (Tenant, tenant_id), (Tenant, other_tenant_id),
                ):
                    record = await db.get(model, key)
                    if record is not None:
                        await db.delete(record)
                        await db.flush()
        await engine.dispose()


async def persist(case, result=None, *, sessions=None, threshold=Decimal("0.90")):
    return await persist_receipt_ocr(
        result or case.result, sessions=sessions or case.sessions,
        collection=case.store, minimum_confidence=threshold,
    )


async def read_rows(case):
    async with case.initial_data() as db:
        return await db.get(Expense, case.expense), await db.get(Receipt, case.receipt)


def client(case, role=None, user_id=None, tenant_id=None):
    secret = "synthetic-test-secret-used-only-by-s5-03"
    settings = get_settings().model_copy(update={"jwt_secret": SecretStr(secret)})
    app = create_app(settings)
    app.state.sessions = case.initial_data
    headers = {}
    if role is not None:
        user = AuthUser(
            id=user_id or case.owner, tenant_id=tenant_id or case.tenant,
            role=role, is_active=True, password_hash="fixture",
        )
        token = TokenService(secret, settings.jwt_issuer, settings.jwt_audience).create_access_token(user)
        headers["Authorization"] = f"Bearer {token}"

    async def get_session():
        async with case.sessions() as db:
            yield db

    app.dependency_overrides[session] = get_session
    app.dependency_overrides[receipt_ocr_collection] = lambda: case.store
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=headers)


@pytest.mark.anyio
async def test_persists_redacted_audit_and_exposes_only_structured_data(case):
    assert await persist(case) == "persisted"
    assert await persist(case) == "already_persisted"
    assert await case.raw_mongo.count_documents({}) == 1
    expense, receipt = await read_rows(case)
    assert expense.amount == Decimal("80.99")
    assert expense.category_id == case.candidate_category
    assert expense.expense_date == date(2026, 11, 6)
    assert expense.status == "validado"
    assert (expense.policy_status, expense.policy_reasons) == ("alerta", ["Motivo anterior"])
    assert receipt.ocr_status == ReceiptOcrStatus.concluido
    document = await case.raw_mongo.find_one({"_id": receipt.mongo_ref_id})
    assert document["tenant_id"] == str(case.tenant)
    assert document["expense_id"] == str(case.expense)
    assert document["receipt_id"] == str(case.receipt)
    assert document["ocr_text"] == "DADO_BRUTO_DE_TESTE CPF [CPF REDIGIDO]. CNPJ 00.000.000/0000-00"
    assert document["llm_response"] == {"nested": [{"cpf": "[CPF REDIGIDO]"}, {"text": "[CPF REDIGIDO]"}]}

    for role in ("colaborador", "admin"):
        async with client(case, role) as http:
            response = await http.get(f"/expenses/{case.expense}/ocr")
        assert response.status_code == 200
        assert response.json() == {
            "expense_id": str(case.expense),
            "amount": "80.99",
            "category_id": str(case.candidate_category),
            "expense_date": "2026-11-06",
            "status": "validado",
            "ocr_status": "concluido",
            "extraction": {
                "amount": "80.99", "category_id": str(case.candidate_category),
                "expense_date": "2026-11-07", "confidence": "0.90",
            },
        }


@pytest.mark.anyio
@pytest.mark.parametrize("condition", ["low_confidence", "missing_amount", "foreign_category", "closed_trip"])
async def test_unusable_extraction_preserves_existing_data(case, condition):
    extraction = case.result.extraction
    if condition == "closed_trip":
        async with case.initial_data.begin() as db:
            trip = await db.get(Trip, case.trip)
            trip.status = TripStatus.encerrada
            trip.end_date = date(2026, 11, 8)
    else:
        values = {
            "low_confidence": {"confidence": Decimal("0.89")},
            "missing_amount": {"amount": None},
            "foreign_category": {"category_id": case.foreign_category},
        }
        extraction = extraction.model_copy(update=values[condition])
    assert await persist(case, case.result.model_copy(update={"extraction": extraction})) == "persisted"
    expense, receipt = await read_rows(case)
    assert (expense.status, expense.amount, expense.category_id) == ("revisar", Decimal("50.00"), case.original_category)
    assert receipt.mongo_ref_id is not None
    assert receipt.ocr_status == ReceiptOcrStatus.concluido
    if condition == "foreign_category":
        document = await case.raw_mongo.find_one({"_id": receipt.mongo_ref_id})
        assert document["extraction"]["category_id"] is None


@pytest.mark.anyio
async def test_write_rejects_cross_tenant_and_stale_object(case):
    for update in (
        {"tenant_id": case.other_tenant},
        {"object_key": f"{case.tenant}/receipts/previous.jpg"},
    ):
        assert await persist(case, case.result.model_copy(update=update)) == "ignored"
    assert await case.raw_mongo.count_documents({}) == 0
    assert (await read_rows(case))[1].mongo_ref_id is None


@pytest.mark.anyio
async def test_read_denies_other_tenant_other_owner_and_finance(case):
    assert await persist(case) == "persisted"
    for role, user_id, tenant_id, expected in (
        (None, None, None, 401),
        ("admin", uuid4(), case.other_tenant, 404),
        ("colaborador", uuid4(), case.tenant, 404),
        ("financeiro", case.owner, case.tenant, 403),
    ):
        async with client(case, role, user_id, tenant_id) as http:
            response = await http.get(f"/expenses/{case.expense}/ocr")
        assert response.status_code == expected
        assert "extraction" not in response.json()


@pytest.mark.anyio
async def test_read_handles_pending_and_rejects_mismatched_mongo_scope(case):
    async with client(case, "colaborador") as http:
        response = await http.get(f"/expenses/{case.expense}/ocr")
        assert response.status_code == 200
        assert response.json()["ocr_status"] == "pendente"
        assert response.json()["extraction"] is None
        assert await persist(case) == "persisted"
        _, receipt = await read_rows(case)
        with pytest.raises(OcrStorageUnavailable):
            await case.store.find_extraction(
                reference=receipt.mongo_ref_id, tenant_id=case.other_tenant, expense_id=case.expense,
                receipt_id=case.receipt, object_key=case.result.object_key,
            )
        async with case.initial_data.begin() as db:
            row = await db.get(Receipt, case.receipt)
            row.mongo_ref_id = "incorrect"
        response = await http.get(f"/expenses/{case.expense}/ocr")
    assert response.status_code == 503
    assert response.json() == {"detail": "Resultado do OCR indisponível"}


@pytest.mark.anyio
async def test_mongo_failure_leaves_postgres_pending(case):
    if isinstance(case.raw_mongo, MemoryMongo):
        case.raw_mongo.unavailable = True
    else:
        # Exerce indisponibilidade sem parar o serviço compartilhado entre os testes.
        unavailable_client = AsyncIOMotorClient("mongodb://127.0.0.1:1", serverSelectionTimeoutMS=100)
        case.store = MongoReceiptOcrCollection(unavailable_client["test"]["ocr"])
    try:
        with pytest.raises(OcrStorageUnavailable):
            await persist(case)
    finally:
        if case.real_databases:
            unavailable_client.close()
    expense, receipt = await read_rows(case)
    assert expense.status == "registrada"
    assert receipt.ocr_status == ReceiptOcrStatus.pendente
    assert receipt.mongo_ref_id is None
    assert await case.raw_mongo.count_documents({}) == 0


@pytest.mark.anyio
@pytest.mark.parametrize("edit_before_retry", [False, True])
async def test_retry_after_postgres_rollback_preserves_first_result_and_manual_edit(case, edit_before_retry):
    class FailingSession(Session):
        pass

    @event.listens_for(FailingSession, "before_commit")
    def fail_commit(session):
        raise RuntimeError("falha simulada no commit SQL")

    failing_factory = async_sessionmaker(**case.sessions.kw, sync_session_class=FailingSession)
    with pytest.raises(RuntimeError, match="falha simulada"):
        await persist(case, sessions=failing_factory)
    expense, receipt = await read_rows(case)
    assert (expense.status, receipt.ocr_status, receipt.mongo_ref_id) == ("registrada", ReceiptOcrStatus.pendente, None)
    assert await case.raw_mongo.count_documents({}) == 1
    assert tenant_context.get() is None

    if edit_before_retry:
        async with client(case, "colaborador") as http:
            response = await http.patch(f"/expenses/{case.expense}", json={"amount": "65.00"})
        assert response.status_code == 200
        assert response.json()["status"] == "registrada"

    changed = case.result.model_copy(update={
        "extraction": case.result.extraction.model_copy(update={"amount": Decimal("90.00")})
    })
    assert await persist(case, changed, threshold=Decimal("0.99")) == "persisted"
    expense, receipt = await read_rows(case)
    expected = (Decimal("65.00"), "revisar") if edit_before_retry else (Decimal("80.99"), "validado")
    assert (expense.amount, expense.status) == expected
    assert await case.raw_mongo.count_documents({}) == 1

    async with case.initial_data.begin() as db:
        (await db.get(Expense, case.expense)).amount = Decimal("75.00")
    assert await persist(case, changed) == "already_persisted"
    assert (await read_rows(case))[0].amount == Decimal("75.00")


@pytest.mark.anyio
async def test_replaced_receipt_hides_old_extraction_and_ignores_old_result(case):
    assert await persist(case) == "persisted"
    new_key = f"{case.tenant}/receipts/replacement.jpg"
    async with client(case, "colaborador") as http:
        response = await http.patch(f"/expenses/{case.expense}", json={"object_key": new_key})
        assert response.status_code == 200
        response = await http.get(f"/expenses/{case.expense}/ocr")
        assert response.json()["extraction"] is None
        assert response.json()["ocr_status"] == "pendente"
    assert await persist(case) == "ignored"
    assert await persist(case, case.result.model_copy(update={"object_key": new_key})) == "persisted"
    assert await case.raw_mongo.count_documents({}) == 2


@pytest.mark.anyio
async def test_concurrent_delivery_keeps_one_document(case):
    if not case.real_databases:
        pytest.skip("Exige bloqueio de linha do PostgreSQL e MongoDB real")
    outcomes = await asyncio.gather(persist(case), persist(case))
    assert sorted(outcomes) == ["already_persisted", "persisted"]
    assert await case.raw_mongo.count_documents({}) == 1
