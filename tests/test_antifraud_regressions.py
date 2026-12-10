"""Regressões do "Teste antifraude ao vivo" da avaliação técnica.

Roteiro do relatório: lançar R$ 139,75, corrigir para R$ 1.500 em "Outros", enviar, conferir que
não está conforme nem apta ao lote e que o admin vê antes/depois; reenviar o mesmo arquivo na
mesma e em outra viagem; data futura; total da SEFAZ diferente do digitado.
"""

from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.mongo.collections import InMemoryApprovalAuditCollection
from app.db.postgres.models import (
    Base,
    Expense,
    ExpenseCategory,
    Receipt,
    ReceiptOcrStatus,
    ReimbursementPolicy,
    Tenant,
    Trip,
    TripStatus,
    User,
    UserRole,
)
from app.domain.auth import AuthenticatedUser
from app.domain.nfce.access_key import _check_digit
from app.main import create_app
from app.modules.expenses import antifraud
from app.modules.expenses.ocr import OcrExtraction, ReceiptOcrResult, persist_receipt_ocr
from app.presentation.http.dependencies import get_current_user
from app.presentation.http import trips as trips_module
from app.presentation.http.trips import (
    get_approval_audit_collection_dep,
    session as trips_session,
)
from app.core.object_storage import (
    CONTENT_MISMATCH_MESSAGE,
    InvalidReceiptUpload,
    ReceiptNotInStorage,
    ReceiptStorageError,
)
from fake_receipt_storage import FakeReceiptStorage
from receipt_ownership_support import owned_key


TENANT = UUID("a1111111-1111-1111-1111-111111111111")
OTHER_TENANT = UUID("a2222222-2222-2222-2222-222222222222")
COLLABORATOR = UUID("b2222222-2222-2222-2222-222222222222")
COLLABORATOR_2 = UUID("b3333333-3333-3333-3333-333333333333")
OTHER_TENANT_USER = UUID("b4444444-4444-4444-4444-444444444444")
ADMIN = UUID("c3333333-3333-3333-3333-333333333333")
FINANCE = UUID("c4444444-4444-4444-4444-444444444444")
FOOD = UUID("e5555555-5555-5555-5555-555555555555")
OTHERS = UUID("f6666666-6666-6666-6666-666666666666")
OTHER_TENANT_FOOD = UUID("e6666666-6666-6666-6666-666666666666")
CNPJ = "11222333000181"

TODAY = antifraud.today_sao_paulo()
TRIP_START = TODAY - timedelta(days=5)
EXPENSE_DAY = TODAY - timedelta(days=1)


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeOcrStore:
    """Coleção do OCR em memória: devolve o resultado como o Mongo devolveria."""

    async def record(self, **fields):
        return {
            "_id": f"ref-{fields['receipt_id']}",
            "extraction": fields["extraction"],
            "minimum_confidence": str(fields["minimum_confidence"]),
            "requires_review": fields["requires_review"],
            "expense_snapshot": fields["expense_snapshot"],
        }


def access_key(number: int, cnpj: str = CNPJ) -> str:
    body = f"352612{cnpj}65001{number:09d}1{number:08d}"
    return body + _check_digit(body)


@pytest.fixture
async def scenario():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    trips = {name: uuid4() for name in ("main", "second", "other_tenant")}
    async with sessions.begin() as database:
        database.add_all([
            Tenant(id=TENANT, name="Empresa", cnpj="11222333000181"),
            Tenant(id=OTHER_TENANT, name="Outra", cnpj="45723174000110"),
        ])
        await database.flush()
        database.add_all([
            User(id=COLLABORATOR, tenant_id=TENANT, name="Ana", email="ana@example.com",
                 hashed_password="hash", role=UserRole.colaborador),
            User(id=COLLABORATOR_2, tenant_id=TENANT, name="Bruno", email="bruno@example.com",
                 hashed_password="hash", role=UserRole.colaborador),
            User(id=ADMIN, tenant_id=TENANT, name="Gestor", email="gestor@example.com",
                 hashed_password="hash", role=UserRole.admin),
            User(id=FINANCE, tenant_id=TENANT, name="Fabi", email="fabi@example.com",
                 hashed_password="hash", role=UserRole.financeiro),
            User(id=OTHER_TENANT_USER, tenant_id=OTHER_TENANT, name="Carla",
                 email="carla@example.com", hashed_password="hash", role=UserRole.colaborador),
        ])
        database.add_all([
            ExpenseCategory(id=FOOD, tenant_id=TENANT, name="Alimentação", active=True),
            ExpenseCategory(id=OTHERS, tenant_id=TENANT, name="Outros", active=True),
            ExpenseCategory(id=OTHER_TENANT_FOOD, tenant_id=OTHER_TENANT, name="Alimentação",
                            active=True),
        ])
        database.add_all([
            ReimbursementPolicy(id=uuid4(), tenant_id=TENANT, nome="Padrão", versao=1,
                                vigente_desde=date(2026, 1, 1), ativa=True),
            ReimbursementPolicy(id=uuid4(), tenant_id=OTHER_TENANT, nome="Padrão", versao=1,
                                vigente_desde=date(2026, 1, 1), ativa=True),
        ])
        await database.flush()
        database.add_all([
            Trip(id=trips["main"], tenant_id=TENANT, user_id=COLLABORATOR, origin_city="São Paulo",
                 start_date=TRIP_START, status=TripStatus.aberta),
            Trip(id=trips["second"], tenant_id=TENANT, user_id=COLLABORATOR_2, origin_city="Rio",
                 start_date=TRIP_START, status=TripStatus.aberta),
            Trip(id=trips["other_tenant"], tenant_id=OTHER_TENANT, user_id=OTHER_TENANT_USER,
                 origin_city="Recife", start_date=TRIP_START, status=TripStatus.aberta),
        ])

    users = {
        "colab": AuthenticatedUser(id=COLLABORATOR, tenant_id=TENANT, role="colaborador"),
        "colab2": AuthenticatedUser(id=COLLABORATOR_2, tenant_id=TENANT, role="colaborador"),
        "admin": AuthenticatedUser(id=ADMIN, tenant_id=TENANT, role="admin"),
        "finance": AuthenticatedUser(id=FINANCE, tenant_id=TENANT, role="financeiro"),
        "other": AuthenticatedUser(id=OTHER_TENANT_USER, tenant_id=OTHER_TENANT,
                                   role="colaborador"),
    }
    current = {"user": users["colab"]}
    storage = FakeReceiptStorage()
    audit = InMemoryApprovalAuditCollection()
    app = create_app()
    app.state.receipt_storage = storage

    async def user_override():
        return current["user"]

    async def session_override():
        async with sessions() as database:
            yield database

    app.dependency_overrides[get_current_user] = user_override
    app.dependency_overrides[trips_session] = session_override
    app.dependency_overrides[get_approval_audit_collection_dep] = lambda: audit
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    class Scenario:
        pass

    s = Scenario()
    s.client, s.sessions, s.users, s.current = client, sessions, users, current
    s.storage, s.audit, s.trips, s.app = storage, audit, trips, app
    s.act_as = lambda name: current.__setitem__("user", users[name])
    yield s
    await client.aclose()
    await engine.dispose()


def new_key(s, tenant: UUID = TENANT) -> str:
    """Chave que o servidor emitiria (POST /uploads/receipts) para o colaborador do tenant."""
    return owned_key(s.app, s.users["colab" if tenant == TENANT else "other"])


async def register(s, *, trip="main", amount="139.75", category=FOOD, day=None, content=None,
                   key=None, idempotency_key=None, as_user=None, tenant=TENANT):
    """Registra despesa com comprovante; ``content`` são os bytes do arquivo no storage."""
    if as_user:
        s.act_as(as_user)
    object_key = key or owned_key(s.app, s.current["user"])  # nota emitida para quem registra
    if content is not None:
        s.storage.contents[object_key] = content
    payload = {
        "category_id": str(category),
        "amount": amount,
        "expense_date": (day or EXPENSE_DAY).isoformat(),
        "object_key": object_key,
        "has_receipt": True,
    }
    if idempotency_key:
        payload["idempotency_key"] = idempotency_key
    return await s.client.post(f"/trips/{s.trips[trip]}/expenses", json=payload)


async def read_receipt(s, expense_id, *, amount, category=None, day=None, cnpj=CNPJ,
                       confidence="0.95", key=None, sefaz=False, content_sha256=None):
    """Roda a persistência do resultado do OCR (o que o worker faz) para a despesa."""
    async with s.sessions() as database:
        receipt = await database.scalar(select(Receipt).where(Receipt.expense_id == expense_id))
        tenant_id, receipt_id, object_key = receipt.tenant_id, receipt.id, receipt.object_key
    if sefaz and category is None:
        category = FOOD  # a NFC-e não traz categoria: o leitor devolve a declarada
    llm_response = {"fonte": "sefaz_qrcode", "chave_acesso": key, "cnpj_emissor": cnpj} if sefaz else {}
    result = ReceiptOcrResult(
        tenant_id=tenant_id,
        receipt_id=receipt_id,
        object_key=object_key,
        ocr_text="texto da nota",
        llm_response=llm_response,
        extraction=OcrExtraction(
            amount=Decimal(amount),
            category_id=category,
            expense_date=day or EXPENSE_DAY,
            confidence=Decimal(confidence),
        ),
        requires_review=Decimal(confidence) < Decimal("0.85"),
        issuer_cnpj=None if sefaz else cnpj,
        nfce_access_key=None if sefaz else key,
        content_sha256=content_sha256,
    )
    outcome = await persist_receipt_ocr(
        result, minimum_confidence=Decimal("0.85"), sessions=s.sessions, collection=FakeOcrStore()
    )
    assert outcome == "persisted"


async def trip_detail(s, trip="main"):
    response = await s.client.get(f"/trips/{s.trips[trip]}")
    assert response.status_code == 200, response.text
    return response.json()


async def submit(s, trip="main", as_user="colab"):
    s.act_as(as_user)
    response = await s.client.patch(
        f"/trips/{s.trips[trip]}/close", json={"end_date": TODAY.isoformat()}
    )
    assert response.status_code == 200, response.text


def codes(expense_json) -> list[str]:
    return [alert["code"] for alert in expense_json["antifraud"]["risk_alerts"]]


async def batch_approve(s, *trips):
    s.act_as("admin")
    response = await s.client.post(
        "/approvals/trips/approve", json={"trip_ids": [str(s.trips[t]) for t in trips]}
    )
    assert response.status_code == 200, response.text
    return response.json()


# ---------------------------------------------------------------------------------------------
# Item 1 e 2: correção do colaborador, sinais de risco visíveis ao aprovador
# ---------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_live_script_correction_never_validates_and_admin_sees_before_and_after(scenario):
    s = scenario
    created = await register(s, content=b"nota-real-139,75")
    assert created.status_code == 201, created.text
    expense_id = UUID(created.json()["id"])
    # O OCR leu 139,75 em Alimentação, mas com pouca confiança: vai para revisão.
    await read_receipt(s, expense_id, amount="139.75", category=FOOD, confidence="0.61")

    corrected = await s.client.patch(
        f"/expenses/{expense_id}/ocr",
        json={"amount": "1500.00", "category_id": str(OTHERS),
              "expense_date": EXPENSE_DAY.isoformat()},
    )
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()["status"] == "revisao_aprovador"  # nunca "validado" sozinho
    assert corrected.json()["antifraud"] is None  # o colaborador não recebe os sinais de risco
    assert (await trip_detail(s))["expenses"][0]["antifraud"] is None

    await submit(s)

    s.act_as("admin")
    detail = await trip_detail(s)
    expense = detail["expenses"][0]
    assert expense["status"] == "revisao_aprovador"
    assert expense["amount"] == "1500.00"
    antifraud_block = expense["antifraud"]
    assert antifraud_block["requires_approver_review"] is True
    assert antifraud_block["ocr"] == {
        "source": "ocr", "amount": "139.75", "category_id": str(FOOD),
        "category_name": "Alimentação", "expense_date": EXPENSE_DAY.isoformat(),
        "issuer_cnpj": CNPJ, "confidence": "0.6100", "nfce_access_key": None,
    }
    correction, = antifraud_block["corrections"]
    assert correction["before"] == {
        "amount": "139.75", "category_id": str(FOOD), "category_name": "Alimentação",
        "expense_date": EXPENSE_DAY.isoformat(),
    }
    assert correction["after"] == {
        "amount": "1500.00", "category_id": str(OTHERS), "category_name": "Outros",
        "expense_date": EXPENSE_DAY.isoformat(),
    }
    assert correction["corrected_by"] == {"id": str(COLLABORATOR), "name": "Ana"}
    assert correction["corrected_at"]
    assert codes(expense) == ["divergencia_valor", "divergencia_categoria"]
    value_alert = antifraud_block["risk_alerts"][0]
    assert value_alert["details"] == {"declared": "1500.00", "read": "139.75", "source": "ocr"}
    assert "R$ 1.500,00" in value_alert["message"] and "R$ 139,75" in value_alert["message"]
    assert detail["antifraud"] == {
        "requires_approver_review": True, "expenses_to_review": 1,
        "corrected_expenses": 1, "risk_alert_count": 2, "informational_alert_count": 0,
    }

    queue = (await s.client.get("/approvals/trips")).json()["items"][0]
    assert queue["compliant"] is False
    assert queue["noncompliance_reason"] == "Há despesa com correção manual do colaborador"
    assert queue["antifraud"]["corrected_expenses"] == 1

    only_compliant = (await s.client.get("/approvals/trips?compliant_only=true")).json()
    assert only_compliant["items"] == []

    batch = await batch_approve(s, "main")
    assert batch["approved"] == []
    assert batch["skipped"][0]["code"] == "nao_conforme"
    assert batch["skipped"][0]["reason"] == "Há despesa com correção manual do colaborador"

    direct = await s.client.post(f"/trips/{s.trips['main']}/approve")
    assert direct.status_code == 409
    assert "decisão do gestor" in direct.json()["detail"]

    approved_expense = await s.client.post(f"/expenses/{expense_id}/approve")
    assert approved_expense.status_code == 200, approved_expense.text
    assert approved_expense.json()["status"] == "aprovada"
    assert approved_expense.json()["antifraud"]["requires_approver_review"] is False
    # A trilha registra o que o gestor tinha diante de si ao decidir.
    decision = next(log for log in s.audit.logs if log["resource_type"] == "expense")
    assert decision["antes"]["alertas_antifraude"] == ["divergencia_valor", "divergencia_categoria"]
    assert decision["antes"]["correcoes_manuais"] == 1
    assert (await s.client.post(f"/trips/{s.trips['main']}/approve")).status_code == 200


@pytest.mark.anyio
async def test_editing_a_validated_expense_is_a_correction_too(scenario):
    s = scenario
    created = await register(s, content=b"nota-validada")
    expense_id = UUID(created.json()["id"])
    await read_receipt(s, expense_id, amount="139.75", category=FOOD)
    assert (await trip_detail(s))["expenses"][0]["status"] == "validado"

    edited = await s.client.patch(f"/expenses/{expense_id}", json={"amount": "1500.00"})
    assert edited.status_code == 200, edited.text
    assert edited.json()["status"] == "revisao_aprovador"
    await submit(s)

    s.act_as("admin")
    expense = (await trip_detail(s))["expenses"][0]
    assert codes(expense) == ["divergencia_valor"]
    assert expense["antifraud"]["corrections"][0]["before"]["amount"] == "139.75"
    assert expense["antifraud"]["corrections"][0]["after"]["amount"] == "1500.00"
    batch = await batch_approve(s, "main")
    assert batch["approved"] == [] and batch["skipped"][0]["code"] == "nao_conforme"


@pytest.mark.anyio
async def test_edit_back_to_the_read_value_clears_the_divergence_but_keeps_the_correction(scenario):
    s = scenario
    expense_id = UUID((await register(s, content=b"nota-a")).json()["id"])
    await read_receipt(s, expense_id, amount="139.75", category=FOOD)
    await s.client.patch(f"/expenses/{expense_id}", json={"amount": "1500.00"})
    await s.client.patch(f"/expenses/{expense_id}", json={"amount": "139.75"})
    await submit(s)

    s.act_as("admin")
    expense = (await trip_detail(s))["expenses"][0]
    assert codes(expense) == []
    assert len(expense["antifraud"]["corrections"]) == 2
    assert expense["antifraud"]["requires_approver_review"] is True


@pytest.mark.anyio
async def test_clean_expense_without_signals_still_goes_in_the_batch(scenario):
    s = scenario
    expense_id = UUID((await register(s, content=b"nota-limpa")).json()["id"])
    await read_receipt(s, expense_id, amount="139.75", category=FOOD)
    await submit(s)

    s.act_as("admin")
    expense = (await trip_detail(s))["expenses"][0]
    assert expense["antifraud"]["requires_approver_review"] is False
    assert expense["antifraud"]["risk_alerts"] == []
    batch = await batch_approve(s, "main")
    assert [trip["id"] for trip in batch["approved"]] == [str(s.trips["main"])]


@pytest.mark.anyio
async def test_admin_correction_is_visible_and_keeps_the_trip_out_of_the_batch(scenario):
    s = scenario
    expense_id = UUID((await register(s, content=b"nota-admin")).json()["id"])
    await read_receipt(s, expense_id, amount="139.75", category=FOOD, confidence="0.61")
    s.act_as("admin")
    corrected = await s.client.patch(
        f"/expenses/{expense_id}/ocr",
        json={"amount": "150.00", "category_id": str(FOOD), "expense_date": EXPENSE_DAY.isoformat()},
    )
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()["status"] == "validado"
    assert corrected.json()["antifraud"]["corrections"][0]["corrected_by"]["name"] == "Gestor"
    await submit(s)
    batch = await batch_approve(s, "main")
    assert batch["approved"] == [] and batch["skipped"][0]["code"] == "nao_conforme"


@pytest.mark.anyio
async def test_finance_sees_antifraud_block_and_collaborator_does_not(scenario):
    s = scenario
    expense_id = UUID((await register(s, content=b"nota-fin")).json()["id"])
    await read_receipt(s, expense_id, amount="139.75", category=FOOD)
    await s.client.patch(f"/expenses/{expense_id}", json={"amount": "900.00"})
    await submit(s)

    s.act_as("finance")
    assert (await trip_detail(s))["expenses"][0]["antifraud"]["corrections"]
    s.act_as("colab")
    detail = await trip_detail(s)
    assert detail["expenses"][0]["antifraud"] is None and detail["antifraud"] is None


@pytest.mark.anyio
async def test_ocr_alerts_cnpj_and_confidence_reach_the_approver(scenario):
    s = scenario
    expense_id = UUID((await register(s, content=b"nota-ocr-alertas")).json()["id"])
    async with s.sessions() as database:
        receipt = await database.scalar(select(Receipt).where(Receipt.expense_id == expense_id))
        tenant_id, receipt_id, object_key = receipt.tenant_id, receipt.id, receipt.object_key
    result = ReceiptOcrResult(
        tenant_id=tenant_id, receipt_id=receipt_id, object_key=object_key, ocr_text="t",
        llm_response={},
        extraction=OcrExtraction(amount=Decimal("139.75"), category_id=FOOD,
                                 expense_date=EXPENSE_DAY, confidence=Decimal("0.40")),
        requires_review=True, issuer_cnpj=CNPJ,
        ocr_alerts=["cnpj_invalido_digito_verificador", "divergencia_valor_digitado"],
    )
    await persist_receipt_ocr(result, minimum_confidence=Decimal("0.85"),
                              sessions=s.sessions, collection=FakeOcrStore())
    s.act_as("admin")
    block = (await trip_detail(s))["expenses"][0]["antifraud"]
    assert [alert["code"] for alert in block["risk_alerts"]] == ["cnpj_invalido_digito_verificador"]
    assert block["ocr"]["issuer_cnpj"] == CNPJ and block["ocr"]["confidence"] == "0.4000"


@pytest.mark.anyio
async def test_category_and_date_divergence_are_flagged_even_when_ocr_auto_applies(scenario):
    s = scenario
    expense_id = UUID((await register(s, content=b"nota-cat-data")).json()["id"])
    read_day = EXPENSE_DAY - timedelta(days=2)
    await read_receipt(s, expense_id, amount="139.75", category=OTHERS, day=read_day)
    s.act_as("admin")
    expense = (await trip_detail(s))["expenses"][0]
    assert expense["status"] == "validado"
    assert expense["category_id"] == str(OTHERS)  # a categoria lida substituiu a declarada...
    alerts = {alert["code"]: alert for alert in expense["antifraud"]["risk_alerts"]}
    assert set(alerts) == {"divergencia_categoria", "divergencia_data"}  # ...mas ficou o alerta
    assert alerts["divergencia_categoria"]["details"]["declared_name"] == "Alimentação"
    assert alerts["divergencia_categoria"]["details"]["read_name"] == "Outros"
    assert alerts["divergencia_data"]["details"] == {
        "declared": EXPENSE_DAY.isoformat(), "read": read_day.isoformat(), "source": "ocr",
    }


# ---------------------------------------------------------------------------------------------
# Item 5: total da SEFAZ
# ---------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_sefaz_total_that_differs_from_typed_value_raises_an_alert(scenario):
    s = scenario
    expense_id = UUID((await register(s, amount="100.00", content=b"nota-sefaz")).json()["id"])
    await read_receipt(s, expense_id, amount="120.00", sefaz=True, key=access_key(1),
                       confidence="0.99")
    s.act_as("admin")
    expense = (await trip_detail(s))["expenses"][0]
    assert expense["amount"] == "120.00"  # o total da SEFAZ segue como referência
    alert, = expense["antifraud"]["risk_alerts"]
    assert alert["code"] == "divergencia_valor"
    assert alert["details"] == {"declared": "100.00", "read": "120.00", "source": "sefaz"}
    assert "SEFAZ" in alert["message"] and "R$ 100,00" in alert["message"]
    assert expense["antifraud"]["ocr"]["source"] == "sefaz"
    assert expense["antifraud"]["ocr"]["nfce_access_key"] == access_key(1)
    assert expense["antifraud"]["ocr"]["category_id"] is None  # a NFC-e não traz categoria
    await submit(s, as_user="colab")
    batch = await batch_approve(s, "main")
    assert batch["approved"] == [] and batch["skipped"][0]["reason"] == "Há despesa com alerta antifraude"


@pytest.mark.anyio
async def test_sefaz_total_within_tolerance_raises_no_alert(scenario):
    s = scenario
    expense_id = UUID((await register(s, amount="100.00", content=b"nota-sefaz-ok")).json()["id"])
    await read_receipt(s, expense_id, amount="100.03", sefaz=True, key=access_key(2),
                       confidence="0.99")
    s.act_as("admin")
    assert (await trip_detail(s))["expenses"][0]["antifraud"]["risk_alerts"] == []


# ---------------------------------------------------------------------------------------------
# Item 3: duplicidade
# ---------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_same_file_is_refused_in_the_same_trip_in_another_trip_and_by_another_user(scenario):
    s = scenario
    first = await register(s, content=b"mesmo-arquivo")
    again_same_trip = await register(s, content=b"mesmo-arquivo")
    other_trip = await register(s, trip="second", content=b"mesmo-arquivo", as_user="colab2")
    assert first.status_code == 201, first.text
    assert again_same_trip.status_code == 409
    assert again_same_trip.json()["detail"] == "Comprovante duplicado"
    assert other_trip.status_code == 409
    assert other_trip.json()["detail"] == "Comprovante duplicado"
    async with s.sessions() as database:
        assert len((await database.scalars(select(Receipt))).all()) == 1


@pytest.mark.anyio
async def test_same_file_in_another_tenant_is_not_a_duplicate(scenario):
    s = scenario
    assert (await register(s, content=b"arquivo-x")).status_code == 201
    s.act_as("other")
    key = new_key(s, OTHER_TENANT)
    s.storage.contents[key] = b"arquivo-x"
    response = await s.client.post(
        f"/trips/{s.trips['other_tenant']}/expenses",
        json={"category_id": str(OTHER_TENANT_FOOD), "amount": "10.00",
              "expense_date": EXPENSE_DAY.isoformat(), "object_key": key},
    )
    assert response.status_code == 201, response.text


@pytest.mark.anyio
async def test_offline_replay_with_the_same_idempotency_key_is_not_a_duplicate(scenario):
    s = scenario
    key = new_key(s)
    idem = str(uuid4())
    first = await register(s, content=b"arquivo-offline", key=key, idempotency_key=idem)
    replay = await register(s, key=key, idempotency_key=idem)
    assert first.status_code == 201 and replay.status_code == 200
    assert replay.headers["Idempotency-Replayed"] == "true"
    assert replay.json()["id"] == first.json()["id"]


@pytest.mark.anyio
async def test_deleting_the_expense_frees_the_file_and_replacing_the_file_checks_duplicates(scenario):
    s = scenario
    first = await register(s, content=b"arquivo-1")
    second = await register(s, content=b"arquivo-2")
    second_id = second.json()["id"]
    new = new_key(s)
    s.storage.contents[new] = b"arquivo-1"
    replaced = await s.client.patch(f"/expenses/{second_id}", json={"object_key": new})
    assert replaced.status_code == 409 and replaced.json()["detail"] == "Comprovante duplicado"

    assert (await s.client.delete(f"/expenses/{first.json()['id']}")).status_code == 204
    replaced = await s.client.patch(f"/expenses/{second_id}", json={"object_key": new})
    assert replaced.status_code == 200, replaced.text
    async with s.sessions() as database:
        receipt = await database.scalar(
            select(Receipt).where(Receipt.expense_id == UUID(second_id))
        )
        assert receipt.object_key == new
        assert receipt.content_sha256 == sha256(b"arquivo-1").hexdigest()


@pytest.mark.anyio
async def test_missing_and_unreachable_files_are_not_registered(scenario):
    s = scenario

    class Down(FakeReceiptStorage):
        def fetch_verified_receipt(self, tenant_id, object_key, timeout=10.0):
            raise ReceiptStorageError("Armazenamento indisponível (OSError) em GET")

    class Missing(FakeReceiptStorage):
        def fetch_verified_receipt(self, tenant_id, object_key, timeout=10.0):
            raise ReceiptNotInStorage("Nota não encontrada no armazenamento")

    class Rejected(FakeReceiptStorage):
        def fetch_verified_receipt(self, tenant_id, object_key, timeout=10.0):
            raise InvalidReceiptUpload(CONTENT_MISMATCH_MESSAGE)

    s.app.state.receipt_storage = Down()
    response = await register(s, content=None)
    assert response.status_code == 503
    assert response.json()["detail"] == "Armazenamento de notas indisponível"
    s.app.state.receipt_storage = Missing()
    response = await register(s, content=None)
    assert response.status_code == 422
    assert response.json()["detail"] == "Nota não encontrada no armazenamento"
    s.app.state.receipt_storage = Rejected()
    response = await register(s, content=None)
    assert response.status_code == 422
    assert response.json()["detail"] == CONTENT_MISMATCH_MESSAGE
    async with s.sessions() as database:
        assert (await database.scalars(select(Expense))).all() == []


@pytest.mark.anyio
async def test_same_nfce_access_key_flags_both_expenses_across_trips_and_removes_them_from_the_batch(scenario):
    s = scenario
    first = UUID((await register(s, content=b"foto-1", amount="50.00")).json()["id"])
    second = UUID((await register(
        s, trip="second", content=b"foto-2", amount="50.00", as_user="colab2")).json()["id"])
    key = access_key(7)
    await read_receipt(s, first, amount="50.00", sefaz=True, key=key, confidence="0.99")
    await read_receipt(s, second, amount="50.00", sefaz=True, key=key, confidence="0.99")
    await submit(s, "main", "colab")
    await submit(s, "second", "colab2")

    s.act_as("admin")
    for trip, other in (("main", second), ("second", first)):
        expense = (await trip_detail(s, trip))["expenses"][0]
        alert, = expense["antifraud"]["risk_alerts"]
        assert alert["code"] == "duplicidade_chave_nfce"
        match, = alert["details"]["matches"]
        assert match["expense_id"] == str(other)
        assert match["trip_id"] == str(s.trips["second" if trip == "main" else "main"])
        assert expense["antifraud"]["requires_approver_review"] is True
    batch = await batch_approve(s, "main", "second")
    assert batch["approved"] == []
    assert {skip["code"] for skip in batch["skipped"]} == {"nao_conforme"}
    assert {skip["reason"] for skip in batch["skipped"]} == {"Há despesa com alerta antifraude"}


@pytest.mark.anyio
async def test_same_cnpj_date_and_value_is_flagged_but_other_tenants_are_not(scenario):
    s = scenario
    first = UUID((await register(s, content=b"cupom-1", amount="42.50")).json()["id"])
    second = UUID((await register(
        s, trip="second", content=b"cupom-2", amount="42.50", as_user="colab2")).json()["id"])
    s.act_as("other")
    other_key = new_key(s, OTHER_TENANT)
    s.storage.contents[other_key] = b"cupom-3"
    other = await s.client.post(
        f"/trips/{s.trips['other_tenant']}/expenses",
        json={"category_id": str(OTHER_TENANT_FOOD), "amount": "42.50",
              "expense_date": EXPENSE_DAY.isoformat(), "object_key": other_key},
    )
    other_id = UUID(other.json()["id"])
    for expense_id in (first, second, other_id):
        await read_receipt(s, expense_id, amount="42.50", category=FOOD
                           if expense_id != other_id else OTHER_TENANT_FOOD)

    s.act_as("admin")
    flagged = (await trip_detail(s, "main"))["expenses"][0]
    assert codes(flagged) == ["duplicidade_cnpj_data_valor"]
    assert flagged["antifraud"]["risk_alerts"][0]["details"]["matches"][0]["expense_id"] == str(second)
    async with s.sessions() as database:
        other_receipt = await database.scalar(select(Receipt).where(Receipt.expense_id == other_id))
        assert other_receipt.risk_alerts == []  # outra empresa: nada é cruzado


@pytest.mark.anyio
async def test_deleting_one_of_the_duplicates_clears_the_flag_on_the_other(scenario):
    s = scenario
    first = UUID((await register(s, content=b"foto-a", amount="50.00")).json()["id"])
    second = UUID((await register(s, content=b"foto-b", amount="50.00")).json()["id"])
    key = access_key(9)
    await read_receipt(s, first, amount="50.00", sefaz=True, key=key, confidence="0.99")
    await read_receipt(s, second, amount="50.00", sefaz=True, key=key, confidence="0.99")
    assert (await s.client.delete(f"/expenses/{second}")).status_code == 204
    await submit(s)
    s.act_as("admin")
    assert (await trip_detail(s))["expenses"][0]["antifraud"]["risk_alerts"] == []


# ---------------------------------------------------------------------------------------------
# Item 4: data futura
# ---------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_future_expense_date_is_refused_with_422(scenario):
    s = scenario
    tomorrow = TODAY + timedelta(days=1)
    created = await register(s, day=tomorrow, content=b"nota-futura")
    assert created.status_code == 422
    assert created.json()["detail"] == "Data da despesa não pode estar no futuro"
    far = await s.client.post(
        f"/trips/{s.trips['main']}/expenses",
        json={"category_id": str(FOOD), "amount": "10.00", "expense_date": "2027-06-01"},
    )
    assert far.status_code == 422  # o caso do relatório: 01/06/2027 retornava 201

    today = await register(s, day=TODAY, content=b"nota-de-hoje")
    assert today.status_code == 201, today.text
    expense_id = today.json()["id"]
    assert (await s.client.patch(
        f"/expenses/{expense_id}", json={"expense_date": tomorrow.isoformat()}
    )).status_code == 422


@pytest.mark.anyio
async def test_future_date_in_ocr_correction_is_refused(scenario):
    s = scenario
    expense_id = UUID((await register(s, content=b"nota-corr")).json()["id"])
    await read_receipt(s, expense_id, amount="10.00", category=FOOD, confidence="0.5")
    response = await s.client.patch(
        f"/expenses/{expense_id}/ocr",
        json={"amount": "10.00", "category_id": str(FOOD),
              "expense_date": (TODAY + timedelta(days=1)).isoformat()},
    )
    assert response.status_code == 422


def test_today_uses_the_sao_paulo_calendar(monkeypatch):
    import app.domain.clock as module
    from datetime import datetime, timezone

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            # 01:00 UTC de 10/12 ainda é noite de 09/12 em São Paulo (UTC-3).
            return datetime(2026, 12, 10, 1, 0, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(module, "datetime", FixedClock)
    assert module.today_sao_paulo() == date(2026, 12, 9)


# ---------------------------------------------------------------------------------------------
# Peças isoladas
# ---------------------------------------------------------------------------------------------


def test_access_key_is_found_in_ocr_text_with_or_without_spaces():
    key = access_key(5)
    spaced = " ".join(key[i:i + 4] for i in range(0, 44, 4))
    assert antifraud.find_access_key(f"Chave de acesso\n{spaced}\nConsulte") == key
    assert antifraud.find_access_key(f"CHAVE {key}") == key
    assert antifraud.find_access_key("3526 1211 2223 3300 0181") is None
    assert antifraud.find_access_key("1" * 44) is None  # dígito verificador não bate


def test_divergence_alerts_respect_the_tolerance_and_missing_reads():
    base = dict(declared_amount=Decimal("100.00"), declared_category_id=FOOD,
                declared_date=EXPENSE_DAY, source="ocr")
    assert antifraud.divergence_alerts(
        **base, read_amount=Decimal("100.05"), read_category_id=None, read_date=None) == []
    only_value = antifraud.divergence_alerts(
        **base, read_amount=Decimal("100.06"), read_category_id=None, read_date=None)
    assert [alert["code"] for alert in only_value] == ["divergencia_valor"]
    assert antifraud.divergence_alerts(
        **base, read_amount=None, read_category_id=None, read_date=None) == []


@pytest.mark.anyio
async def test_replacing_the_receipt_discards_the_old_reading_and_alerts(scenario):
    s = scenario
    expense_id = UUID((await register(s, content=b"nota-velha", amount="50.00")).json()["id"])
    await read_receipt(s, expense_id, amount="80.00", category=FOOD)
    async with s.sessions() as database:  # a leitura gravou o CNPJ também na despesa (exportação contábil)
        assert (await database.get(Expense, expense_id)).issuer_cnpj == CNPJ
    new = new_key(s)
    s.storage.contents[new] = b"nota-nova"
    assert (await s.client.patch(f"/expenses/{expense_id}", json={"object_key": new})).status_code == 200
    async with s.sessions() as database:
        receipt = await database.scalar(select(Receipt).where(Receipt.expense_id == expense_id))
        assert receipt.risk_alerts == [] and receipt.ocr_extracted_amount is None
        assert receipt.nfce_access_key is None and receipt.issuer_cnpj is None
        # o CNPJ da nota antiga não pode sobreviver na despesa e ir parar no arquivo contábil
        assert (await database.get(Expense, expense_id)).issuer_cnpj is None
        assert receipt.content_sha256 == sha256(b"nota-nova").hexdigest()


@pytest.mark.anyio
async def test_cnpj_with_a_wrong_check_digit_stays_on_the_receipt_but_not_on_the_expense(scenario):
    """A exportação contábil só aceita CNPJ válido; o lido errado fica na nota, como evidência."""
    s = scenario
    expense_id = UUID((await register(s, content=b"nota-cnpj", amount="50.00")).json()["id"])
    await read_receipt(s, expense_id, amount="50.00", category=FOOD, cnpj="11222333000182")
    async with s.sessions() as database:
        receipt = await database.scalar(select(Receipt).where(Receipt.expense_id == expense_id))
        assert receipt.issuer_cnpj == "11222333000182"
        assert (await database.get(Expense, expense_id)).issuer_cnpj is None


@pytest.mark.anyio
async def test_failed_reading_is_an_alert_and_keeps_the_trip_out_of_the_batch(scenario):
    s = scenario
    expense_id = UUID((await register(s, content=b"nota-ilegivel")).json()["id"])
    async with s.sessions.begin() as database:
        receipt = await database.scalar(select(Receipt).where(Receipt.expense_id == expense_id))
        receipt.ocr_status = ReceiptOcrStatus.falhou
    await submit(s)

    s.act_as("admin")
    expense = (await trip_detail(s))["expenses"][0]
    assert codes(expense) == ["leitura_da_nota_falhou"]
    assert expense["antifraud"]["requires_approver_review"] is True
    batch = await batch_approve(s, "main")
    assert batch["approved"] == []
    assert {skip["reason"] for skip in batch["skipped"]} == {"Há despesa com alerta antifraude"}
    pending = (await s.client.get("/approvals/trips")).json()["items"]
    assert pending[0]["compliant"] is False
    assert pending[0]["antifraud"]["requires_approver_review"] is True
    assert pending[0]["antifraud"]["risk_alert_count"] == 1


@pytest.mark.anyio
async def test_concurrent_submission_of_the_same_file_is_refused_with_409_not_500(scenario, monkeypatch):
    s = scenario
    assert (await register(s, content=b"mesmo-arquivo")).status_code == 201

    real = trips_module._reject_duplicate_file
    calls = {"count": 0}

    async def blind_on_first_check(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:  # a outra requisição ainda não tinha confirmado o arquivo
            return None
        return await real(*args, **kwargs)

    monkeypatch.setattr(trips_module, "_reject_duplicate_file", blind_on_first_check)
    response = await register(s, trip="second", content=b"mesmo-arquivo", as_user="colab2")
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "Comprovante duplicado"
    assert calls["count"] == 2
    async with s.sessions() as database:
        assert len((await database.scalars(select(Expense))).all()) == 1


@pytest.mark.anyio
async def test_file_replaced_after_registration_is_flagged_when_the_reader_reports_its_hash(scenario):
    s = scenario
    original = UUID((await register(s, content=b"original", amount="50.00")).json()["id"])
    await read_receipt(
        s, original, amount="50.00", category=FOOD, content_sha256=sha256(b"original").hexdigest()
    )
    swapped = UUID((await register(s, content=b"original-2", amount="60.00")).json()["id"])
    await read_receipt(
        s, swapped, amount="60.00", category=FOOD, content_sha256=sha256(b"trocado").hexdigest()
    )
    await submit(s)

    s.act_as("admin")
    expenses = {e["id"]: e for e in (await trip_detail(s))["expenses"]}
    assert codes(expenses[str(original)]) == []
    alert, = expenses[str(swapped)]["antifraud"]["risk_alerts"]
    assert alert["code"] == "arquivo_alterado_apos_registro"
    assert alert["details"] == {
        "registered_sha256": sha256(b"original-2").hexdigest(),
        "read_sha256": sha256(b"trocado").hexdigest(),
    }
