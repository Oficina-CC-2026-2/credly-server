import asyncio
import json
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
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from app.application.use_cases.ocr_extraction import ExtractReceiptOcrUseCase
from app.core.middleware.tenant_context import tenant_context
from app.db.mongo.collections import MongoReceiptOcrCollection, OcrStorageUnavailable
from app.db.postgres.models import (
    Base, Expense, ExpenseCategory, ExpenseOcrCorrection, ReimbursementPolicy, PolicyRule, PolicyRuleType, Receipt, ReceiptOcrStatus, Tenant,
    Trip, TripStatus, User, UserRole,
)
from app.db.session import async_session_factory
from app.db.session import engine as tenant_engine
from app.domain.auth import AuthenticatedUser, AuthUser
from app.domain.entities.ocr_validation import CategoryOption, OcrStatus
from app.infrastructure.settings import get_settings
from app.infrastructure.tokens import TokenService
from app.main import create_app
from app.modules.expenses.ocr import ReceiptOcrResult, persist_extracted_receipt_ocr, persist_receipt_ocr
from app.presentation.http.trips import receipt_ocr_collection, session
from fake_receipt_storage import FakeReceiptStorage
from receipt_ownership_support import owned_key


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
        policy = ReimbursementPolicy(
            id=uuid4(), tenant_id=tenant_id, nome="Política de teste", versao=1,
            vigente_desde=date(2026, 1, 1), ativa=True,
        )
        db.add(policy)
        await db.flush()
        db.add(PolicyRule(
            id=uuid4(), policy_id=policy.id, category_id=candidate_category_id,
            tipo=PolicyRuleType.limite_por_despesa, valor=Decimal("100.00"), unidade="BRL",
        ))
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


def client(case, role=None, user_id=None, tenant_id=None, *, session_factory=None):
    secret = "synthetic-test-secret-used-only-by-s5-03"
    settings = get_settings().model_copy(update={"jwt_secret": SecretStr(secret)})
    app = create_app(settings)
    app.state.receipt_storage = FakeReceiptStorage()
    # Estes tokens usam atores sintéticos (ids e papéis que não existem no banco), então a
    # conferência do usuário no banco fica de fora; ela é testada em test_session_revocation.py.
    app.state.sessions = None
    headers = {}
    if role is not None:
        user = AuthUser(
            id=user_id or case.owner, tenant_id=tenant_id or case.tenant,
            role=role, is_active=True, password_hash="fixture",
        )
        token = TokenService(secret, settings.jwt_issuer, settings.jwt_audience).create_access_token(user)
        headers["Authorization"] = f"Bearer {token}"

    async def get_session():
        async with (session_factory or case.sessions)() as db:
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
    assert (expense.policy_status, expense.policy_reasons) == ("conforme", [])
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
    async with client(case, "colaborador") as http:
        new_key = owned_key(http._transport.app, AuthenticatedUser(
            id=case.owner, tenant_id=case.tenant, role="colaborador"))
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


async def persist_s502_extraction(case, *, typed_amount=None, threshold=0.85):
    llm_result = json.dumps({
        "valor": "R$ 80,99",
        "data": "2026-11-07",
        "cnpj_emissor": "45.997.418/0001-53",
        "categoria_sugerida": "Extraída",
        "confianca_campos": {"valor": 0.97, "data": 1, "cnpj_emissor": 1, "categoria_sugerida": 0.98},
    })
    provider = SimpleNamespace(model_name="fixture", extract_json=lambda prompt, sanitized_text: llm_result)
    settings = get_settings().model_copy(update={"ocr_confidence_threshold": threshold})
    extraction = ExtractReceiptOcrUseCase(provider).execute(
        raw_ocr_text="Nota de teste\nCNPJ 45.997.418/0001-53\nEMISSAO 07/11/2026\nTOTAL R$ 80,99\nCPF 000.000.000-00",
        available_categories=[CategoryOption(id=str(case.candidate_category), name="Extraída")],
        typed_amount=typed_amount,
    )
    result = await persist_extracted_receipt_ocr(
        extraction, tenant_id=case.tenant, receipt_id=case.receipt, object_key=case.result.object_key,
        settings=settings, sessions=case.sessions, collection=case.store,
    )
    assert result == "persisted"
    return extraction


@pytest.mark.anyio
@pytest.mark.parametrize("threshold,typed_amount,expected", [
    (0.85, None, "validado"),
    (0.995, None, "revisar"),
    (0.85, 50.00, "revisar"),
])
async def test_s504_uses_configured_confidence_and_respects_extractor_review(case, threshold, typed_amount, expected):
    extraction = await persist_s502_extraction(case, typed_amount=typed_amount, threshold=threshold)
    if typed_amount is not None:
        assert extraction.overall_confidence >= threshold
        assert extraction.ocr_status == OcrStatus.REVISAR.value
        assert "divergencia_valor_digitado" in extraction.alerts
    elif expected == "revisar":
        assert extraction.ocr_status == OcrStatus.VALIDADO.value
        assert extraction.overall_confidence < threshold

    expense, receipt = await read_rows(case)
    assert expense.status == expected
    assert expense.amount == (Decimal("80.99") if expected == "validado" else Decimal("50.00"))
    document = await case.raw_mongo.find_one({"_id": receipt.mongo_ref_id})
    assert document["minimum_confidence"] == str(threshold)
    assert document["requires_review"] is (typed_amount is not None)
    assert "000.000.000-00" not in document["ocr_text"]


def correction_payload(case, **changes):
    return {
        "amount": "69.95",
        "category_id": str(case.candidate_category),
        "expense_date": "2026-11-08",
        **changes,
    }


async def read_corrections(case):
    async with case.initial_data() as db:
        return (await db.scalars(
            select(ExpenseOcrCorrection).where(ExpenseOcrCorrection.expense_id == case.expense)
        )).all()


@pytest.mark.anyio
@pytest.mark.parametrize("role", ["colaborador", "admin"])
async def test_s504_corrects_and_audits_without_changing_extraction(case, role):
    await persist_s502_extraction(case, typed_amount=50.00)
    _, receipt = await read_rows(case)
    original = await case.raw_mongo.find_one({"_id": receipt.mongo_ref_id})
    actor = case.owner if role == "colaborador" else uuid4()

    async with client(case, role, user_id=actor) as http:
        url = f"/expenses/{case.expense}/ocr"
        response = await http.patch(url, json=correction_payload(case))
        assert response.status_code == 200
        # Correção do colaborador não valida sozinha; a do admin (que decide) confirma direto.
        assert response.json()["status"] == (
            "validado" if role == "admin" else "revisao_aprovador"
        )
        assert response.json()["policy_status"] == "conforme"
        assert response.json()["policy_reasons"] == []
        assert (await http.patch(url, json=correction_payload(case))).status_code == 409
        read_response = await http.get(url)

    assert read_response.json()["amount"] == "69.95"
    assert read_response.json()["expense_date"] == "2026-11-08"
    assert read_response.json()["extraction"]["amount"] == "80.99"
    expense, updated_receipt = await read_rows(case)
    assert updated_receipt.mongo_ref_id == receipt.mongo_ref_id
    assert await case.raw_mongo.find_one({"_id": receipt.mongo_ref_id}) == original
    assert await persist(case) == "already_persisted"
    assert expense.amount == Decimal("69.95")

    correction, = await read_corrections(case)
    assert correction.tenant_id == case.tenant
    assert correction.corrected_by == actor
    assert correction.corrected_at is not None
    assert correction.before_values == {
        "amount": "50.00", "category_id": str(case.original_category), "expense_date": "2026-11-06",
    }
    assert correction.after_values == correction_payload(case)
    if case.real_databases:
        tenant = tenant_context.set(str(case.other_tenant))
        try:
            async with case.sessions() as db:
                assert await db.scalar(
                    select(ExpenseOcrCorrection).where(ExpenseOcrCorrection.id == correction.id)
                ) is None
        finally:
            tenant_context.reset(tenant)


@pytest.mark.anyio
async def test_s504_enforces_roles_tenants_and_input_validation(case):
    await persist_s502_extraction(case, typed_amount=50.00)
    url = f"/expenses/{case.expense}/ocr"
    for role, actor, tenant, expected in (
        (None, None, None, 401),
        ("financeiro", case.owner, case.tenant, 403),
        ("colaborador", uuid4(), case.tenant, 404),
        ("admin", uuid4(), case.other_tenant, 404),
    ):
        async with client(case, role, user_id=actor, tenant_id=tenant) as http:
            assert (await http.patch(url, json=correction_payload(case))).status_code == expected

    async with case.initial_data.begin() as db:
        (await db.get(ExpenseCategory, case.candidate_category)).active = False
    async with client(case, "colaborador") as http:
        for invalid in (
            {"amount": "0", "category_id": str(case.original_category)},
            {"amount": "1.001", "category_id": str(case.original_category)},
            {"expense_date": "2026-11-05", "category_id": str(case.original_category)},
            {"category_id": str(case.foreign_category)},
            {"category_id": str(case.candidate_category)},
            {"corrected_by": str(uuid4())},
        ):
            assert (await http.patch(url, json=correction_payload(case, **invalid))).status_code == 422

    assert (await read_rows(case))[0].status == "revisar"
    assert await read_corrections(case) == []


@pytest.mark.anyio
async def test_s504_preserves_closed_trip_rule(case):
    await persist_s502_extraction(case, typed_amount=50.00)
    async with case.initial_data.begin() as db:
        trip = await db.get(Trip, case.trip)
        trip.status = TripStatus.encerrada
        trip.end_date = date(2026, 11, 9)

    async with client(case, "admin") as http:
        response = await http.patch(f"/expenses/{case.expense}/ocr", json=correction_payload(case))

    assert response.status_code == 409
    assert response.json()["detail"] == "Viagem encerrada"
    assert await read_corrections(case) == []


@pytest.mark.anyio
async def test_s504_concurrent_corrections_record_one_event(case):
    if not case.real_databases:
        pytest.skip("Exige bloqueio de linha do PostgreSQL")
    await persist_s502_extraction(case, typed_amount=50.00)
    async with client(case, "colaborador") as http:
        url = f"/expenses/{case.expense}/ocr"
        results = await asyncio.gather(
            http.patch(url, json=correction_payload(case, amount="60.00")),
            http.patch(url, json=correction_payload(case, amount="70.00")),
        )
    assert sorted(response.status_code for response in results) == [200, 409]
    correction, = await read_corrections(case)
    assert correction.after_values["amount"] == (await read_rows(case))[0].amount.to_eng_string()


@pytest.mark.anyio
async def test_s504_rolls_back_expense_when_audit_cannot_commit(case):
    await persist_s502_extraction(case, typed_amount=50.00)

    class FailingCorrectionSession(Session):
        pass

    @event.listens_for(FailingCorrectionSession, "before_commit")
    def fail_audit_commit(db):
        assert any(isinstance(row, ExpenseOcrCorrection) for row in db.new)
        db.flush()
        raise RuntimeError("falha simulada na transação da correção")

    failing_factory = async_sessionmaker(**case.sessions.kw, sync_session_class=FailingCorrectionSession)
    async with client(case, "colaborador", session_factory=failing_factory) as http:
        with pytest.raises(RuntimeError, match="falha simulada na transação"):
            await http.patch(f"/expenses/{case.expense}/ocr", json=correction_payload(case))

    expense, _ = await read_rows(case)
    assert (expense.status, expense.amount) == ("revisar", Decimal("50.00"))
    assert await read_corrections(case) == []


async def add_policy_rule(case, rule_type, amount):
    async with case.initial_data.begin() as db:
        policy = await db.scalar(select(ReimbursementPolicy).where(
            ReimbursementPolicy.tenant_id == case.tenant,
            ReimbursementPolicy.ativa.is_(True),
        ))
        db.add(PolicyRule(
            id=uuid4(), policy_id=policy.id, category_id=case.candidate_category,
            tipo=rule_type, valor=amount, unidade="BRL",
        ))


@pytest.mark.anyio
async def test_s506_ocr_and_manual_correction_update_policy_reasons(case):
    await add_policy_rule(case, PolicyRuleType.categoria_nao_reembolsavel, None)
    await persist(case)
    expense, _ = await read_rows(case)
    assert expense.policy_status == "violacao"
    assert "não reembolsável" in expense.policy_reasons[0]

    async with case.initial_data.begin() as db:
        (await db.get(Expense, case.expense)).status = "revisar"
    async with client(case, "colaborador") as http:
        response = await http.patch(
            f"/expenses/{case.expense}/ocr",
            json=correction_payload(case, category_id=str(case.original_category)),
        )
    assert response.status_code == 200
    assert response.json()["policy_status"] == "conforme"
    assert response.json()["policy_reasons"] == []


@pytest.mark.anyio
async def test_s506_daily_and_trip_limits_exclude_current_expense(case):
    await add_policy_rule(case, PolicyRuleType.limite_por_dia, Decimal("100.00"))
    await add_policy_rule(case, PolicyRuleType.teto_por_viagem, Decimal("100.00"))
    await persist(case)
    expense, _ = await read_rows(case)
    assert expense.policy_status == "conforme"

    async with case.initial_data.begin() as db:
        db.add(Expense(
            id=uuid4(), tenant_id=case.tenant, trip_id=case.trip,
            category_id=case.candidate_category, amount=Decimal("30.00"),
            expense_date=date(2026, 11, 6), status="registrada", has_receipt=False,
        ))
        (await db.get(Expense, case.expense)).status = "revisar"
    async with client(case, "colaborador") as http:
        response = await http.patch(
            f"/expenses/{case.expense}/ocr",
            json=correction_payload(case, amount="80.00", expense_date="2026-11-06"),
        )
    assert response.status_code == 200
    assert response.json()["policy_status"] == "alerta"
    assert any("diário" in reason for reason in response.json()["policy_reasons"])
    assert any("viagem" in reason for reason in response.json()["policy_reasons"])


@pytest.mark.anyio
async def test_s506_missing_policy_rolls_back_and_can_retry(case):
    async with case.initial_data.begin() as db:
        policy = await db.scalar(select(ReimbursementPolicy).where(
            ReimbursementPolicy.tenant_id == case.tenant,
        ))
        policy.vigente_desde = date(2027, 1, 1)
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as error:
        await persist(case)
    assert error.value.status_code == 409
    expense, receipt = await read_rows(case)
    assert expense.amount == Decimal("50.00")
    assert expense.status == "registrada"
    assert receipt.mongo_ref_id is None
    assert await case.raw_mongo.count_documents({}) == 1
    async with case.initial_data.begin() as db:
        policy = await db.scalar(select(ReimbursementPolicy).where(
            ReimbursementPolicy.tenant_id == case.tenant,
        ))
        policy.vigente_desde = date(2026, 1, 1)
    assert await persist(case) == "persisted"


@pytest.mark.anyio
async def test_s506_uses_policy_version_for_expense_date(case):
    async with case.initial_data.begin() as db:
        old = await db.scalar(select(ReimbursementPolicy).where(
            ReimbursementPolicy.tenant_id == case.tenant,
        ))
        old.ativa = False
        await db.flush()
        newer = ReimbursementPolicy(
            id=uuid4(), tenant_id=case.tenant, nome="Versão seguinte", versao=2,
            vigente_desde=date(2026, 11, 8), ativa=True,
        )
        db.add(newer)
        await db.flush()
        db.add(PolicyRule(
            id=uuid4(), policy_id=newer.id, category_id=case.candidate_category,
            tipo=PolicyRuleType.limite_por_despesa, valor=Decimal("10.00"), unidade="BRL",
        ))
    await persist(case)
    assert (await read_rows(case))[0].policy_status == "conforme"
    async with case.initial_data.begin() as db:
        (await db.get(Expense, case.expense)).status = "revisar"
    async with client(case, "admin") as http:
        response = await http.patch(f"/expenses/{case.expense}/ocr", json=correction_payload(case))
    assert response.json()["policy_status"] == "alerta"
    assert response.json()["policy_reasons"]


@pytest.mark.anyio
async def test_s616_dashboard_counts_and_role_restriction(case):
    from datetime import datetime, timezone
    from sqlalchemy import func
    from app.core.middleware.tenant_context import super_admin_context

    secret = "synthetic-test-secret-used-only-by-s6-16"
    settings = get_settings().model_copy(update={"jwt_secret": SecretStr(secret)})
    app = create_app(settings)

    async def get_session():
        async with case.sessions() as db:
            yield db

    app.dependency_overrides[session] = get_session
    user = AuthUser(id=uuid4(), tenant_id=None, role="super_admin", is_active=True, password_hash="fixture")
    token = TokenService(secret, settings.jwt_issuer, settings.jwt_audience).create_access_token(user)
    async with case.initial_data.begin() as db:
        (await db.get(Receipt, case.receipt)).ocr_status = ReceiptOcrStatus.falhou
        (await db.get(Tenant, case.other_tenant)).status = "suspenso"
    now = datetime.now(timezone.utc).date()
    current_month = now.year * 12 + now.month - 1
    earliest = date((current_month - 5) // 12, (current_month - 5) % 12 + 1, 1)
    outside = date((current_month - 6) // 12, (current_month - 6) % 12 + 1, 1)
    async with case.initial_data.begin() as db:
        foreign_owner = User(
            id=uuid4(), tenant_id=case.other_tenant, name="Outro colaborador",
            email="other@example.invalid", hashed_password="fixture", role=UserRole.colaborador,
        )
        db.add(foreign_owner)
        await db.flush()
        db.add_all([
            Trip(id=uuid4(), tenant_id=case.other_tenant, user_id=foreign_owner.id,
                 origin_city="Outra cidade", start_date=earliest, status=TripStatus.aberta),
            Trip(id=uuid4(), tenant_id=case.other_tenant, user_id=foreign_owner.id,
                 origin_city="Outra cidade", start_date=outside, status=TripStatus.aberta),
        ])
    async with case.initial_data() as db:
        expected_active = await db.scalar(select(func.count(Tenant.id)).where(Tenant.status == "ativo"))
        expected_failed = await db.scalar(select(func.count(Receipt.id)).where(Receipt.ocr_status == ReceiptOcrStatus.falhou))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        assert (await http.get("/super-admin/dashboard")).status_code == 401
        response = await http.get("/super-admin/dashboard", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    data = response.json()
    assert data["active_tenants"] == expected_active
    assert data["failed_receipts"] == expected_failed
    assert len(data["trips_by_month"]) == 6
    async with case.initial_data() as db:
        month_end = date((current_month + 1) // 12, (current_month + 1) % 12 + 1, 1)
        expected_trips = await db.scalar(select(func.count(Trip.id)).where(
            Trip.start_date >= earliest, Trip.start_date < month_end,
        ))
    assert sum(item["count"] for item in data["trips_by_month"]) == expected_trips
    assert data["trips_by_month"][0]["count"] >= 1
    assert data["trips_by_month"][-1]["month"] == datetime.now(timezone.utc).strftime("%Y-%m")
    assert super_admin_context.get() is False

    for role in ("admin", "colaborador", "financeiro"):
        async with client(case, role) as http:
            assert (await http.get("/super-admin/dashboard")).status_code == 403

    if case.real_databases:
        tenant = tenant_context.set(str(case.other_tenant))
        try:
            async with case.sessions() as db:
                assert await db.get(Receipt, case.receipt) is None
                assert await db.get(Trip, case.trip) is None
        finally:
            tenant_context.reset(tenant)


@pytest.mark.anyio
async def test_s506_engine_failure_does_not_confirm_ocr_and_retry_converges(case, monkeypatch):
    from app.modules.expenses import policy_evaluation

    def fail_engine(*args):
        raise RuntimeError("falha sintetica do motor")

    with monkeypatch.context() as patch:
        patch.setattr(policy_evaluation, "evaluate", fail_engine)
        with pytest.raises(RuntimeError, match="falha sintetica do motor"):
            await persist(case)
    expense, receipt = await read_rows(case)
    assert (expense.status, expense.amount) == ("registrada", Decimal("50.00"))
    assert (expense.policy_status, expense.policy_reasons) == ("alerta", ["Motivo anterior"])
    assert receipt.mongo_ref_id is None
    assert await case.raw_mongo.count_documents({}) == 1
    assert await persist(case) == "persisted"
    expense, receipt = await read_rows(case)
    assert (expense.status, expense.policy_status, expense.policy_reasons) == ("validado", "conforme", [])
    assert receipt.mongo_ref_id is not None
    assert await case.raw_mongo.count_documents({}) == 1


@pytest.mark.anyio
async def test_s506_engine_failure_rolls_back_manual_correction_and_audit(case, monkeypatch):
    from app.modules.expenses import policy_evaluation

    await persist_s502_extraction(case, typed_amount=50.00)

    def fail_engine(*args):
        raise RuntimeError("falha sintetica do motor")

    with monkeypatch.context() as patch:
        patch.setattr(policy_evaluation, "evaluate", fail_engine)
        async with client(case, "colaborador") as http:
            with pytest.raises(RuntimeError, match="falha sintetica do motor"):
                await http.patch(f"/expenses/{case.expense}/ocr", json=correction_payload(case))
    expense, _ = await read_rows(case)
    assert (expense.status, expense.amount) == ("revisar", Decimal("50.00"))
    assert await read_corrections(case) == []
    async with client(case, "colaborador") as http:
        response = await http.patch(f"/expenses/{case.expense}/ocr", json=correction_payload(case))
    assert response.status_code == 200
    assert response.json()["policy_status"] == "conforme"
    assert len(await read_corrections(case)) == 1
