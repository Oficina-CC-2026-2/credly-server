"""CNPJ do emitente digitado na despesa (item 10 da rodada 2).

Antes só o OCR preenchia ``Expense.issuer_cnpj``: sem leitura da nota a exportação contábil saía
sem CNPJ e o colaborador não tinha como informá-lo. Agora ele pode digitar no registro, na edição
e na correção do OCR. O digitado prevalece na exportação; se a nota lida diz outro CNPJ, o
aprovador vê o alerta ``divergencia_cnpj``. As regras de duplicidade continuam olhando só o que a
leitura da nota encontrou.
"""

import pytest
from sqlalchemy import select

from app.db.postgres.models import Expense, Receipt, ReceiptOcrStatus, Trip, TripStatus
from app.domain.cnpj import format_cnpj, is_valid_cnpj
from app.modules.expenses import antifraud
from app.presentation.http import payments as payments_module

# Reusa o cenário (SQLite em memória, usuários, storage e OCR em memória) das regressões antifraude.
from test_antifraud_regressions import (  # noqa: F401
    EXPENSE_DAY,
    access_key,
    FOOD,
    OTHERS,
    TRIP_START,
    codes,
    read_receipt,
    register,
    scenario,
    trip_detail,
)

TYPED = "11222333000181"
READ = "19257042000130"
THIRD = "45723174000110"


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_the_cnpjs_used_here_are_valid_and_distinct():
    assert all(is_valid_cnpj(value) for value in (TYPED, READ, THIRD))
    assert len({TYPED, READ, THIRD}) == 3


def test_format_cnpj():
    assert format_cnpj("11222333000181") == "11.222.333/0001-81"
    assert format_cnpj("11.222.333/0001-81") == "11.222.333/0001-81"
    assert format_cnpj("123") == "123"


async def stored_cnpjs(s, expense_id):
    async with s.sessions() as database:
        expense = await database.get(Expense, expense_id)
        receipt = await database.scalar(select(Receipt).where(Receipt.expense_id == expense_id))
        return expense.issuer_cnpj, receipt.issuer_cnpj if receipt else None


async def admin_expense(s, trip="main"):
    s.act_as("admin")
    return (await trip_detail(s, trip))["expenses"][0]


# ---------------------------------------------------------------------------------------------
# Registro
# ---------------------------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("typed", [TYPED, "11.222.333/0001-81", " 11222333000181 "])
async def test_create_accepts_the_cnpj_with_or_without_punctuation_and_stores_14_digits(
    scenario, typed
):
    s = scenario
    response = await s.client.post(
        f"/trips/{s.trips['main']}/expenses",
        json={"category_id": str(FOOD), "amount": "50.00",
              "expense_date": EXPENSE_DAY.isoformat(), "issuer_cnpj": typed},
    )
    assert response.status_code == 201, response.text
    assert response.json()["issuer_cnpj"] == TYPED
    async with s.sessions() as database:
        assert (await database.scalar(select(Expense.issuer_cnpj))) == TYPED


@pytest.mark.anyio
@pytest.mark.parametrize("typed", [
    "11222333000182",        # dígito verificador errado
    "11222333000",           # curto
    "11111111111111",        # repetido
    "abcdefghijklmn",
    "",
])
async def test_create_refuses_an_invalid_cnpj(scenario, typed):
    s = scenario
    response = await s.client.post(
        f"/trips/{s.trips['main']}/expenses",
        json={"category_id": str(FOOD), "amount": "50.00",
              "expense_date": EXPENSE_DAY.isoformat(), "issuer_cnpj": typed},
    )
    assert response.status_code == 422, response.text
    async with s.sessions() as database:
        assert (await database.scalar(select(Expense))) is None


@pytest.mark.anyio
async def test_create_without_cnpj_keeps_working_and_response_has_the_field_empty(scenario):
    s = scenario
    created = await register(s, content=b"nota-sem-cnpj")
    assert created.status_code == 201, created.text
    assert created.json()["issuer_cnpj"] is None


@pytest.mark.anyio
async def test_the_listing_and_the_trip_detail_carry_the_typed_cnpj(scenario):
    s = scenario
    response = await s.client.post(
        f"/trips/{s.trips['main']}/expenses",
        json={"category_id": str(FOOD), "amount": "50.00",
              "expense_date": EXPENSE_DAY.isoformat(), "issuer_cnpj": TYPED},
    )
    assert response.status_code == 201, response.text
    detail = await trip_detail(s)
    assert detail["expenses"][0]["issuer_cnpj"] == TYPED


# ---------------------------------------------------------------------------------------------
# Leitura da nota x digitado
# ---------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_ocr_fills_the_cnpj_when_nobody_typed_it(scenario):
    s = scenario
    created = await register(s, content=b"nota-1")
    expense_id = created.json()["id"]
    await read_receipt(s, _uuid(expense_id), amount="139.75", category=FOOD, cnpj=READ)
    assert await stored_cnpjs(s, _uuid(expense_id)) == (READ, READ)
    assert "divergencia_cnpj" not in codes(await admin_expense(s))


@pytest.mark.anyio
async def test_typed_cnpj_equal_to_the_read_one_raises_no_alert(scenario):
    s = scenario
    created = await _create_with_receipt(s, b"nota-2", issuer_cnpj=READ)
    await read_receipt(s, _uuid(created["id"]), amount="139.75", category=FOOD, cnpj=READ)
    assert await stored_cnpjs(s, _uuid(created["id"])) == (READ, READ)
    assert "divergencia_cnpj" not in codes(await admin_expense(s))


@pytest.mark.anyio
async def test_typed_cnpj_different_from_the_read_one_prevails_and_alerts_the_approver(scenario):
    s = scenario
    created = await _create_with_receipt(s, b"nota-3", issuer_cnpj=TYPED)
    expense_id = _uuid(created["id"])
    await read_receipt(s, expense_id, amount="139.75", category=FOOD, cnpj=READ)

    # O digitado fica na despesa (é o que a exportação usa); o lido fica no comprovante.
    assert await stored_cnpjs(s, expense_id) == (TYPED, READ)

    expense = await admin_expense(s)
    assert expense["issuer_cnpj"] == TYPED
    assert codes(expense) == ["divergencia_cnpj"]
    alert = expense["antifraud"]["risk_alerts"][0]
    assert alert["details"] == {"declared": TYPED, "read": READ, "source": "ocr"}
    assert format_cnpj(TYPED) in alert["message"] and format_cnpj(READ) in alert["message"]
    assert expense["antifraud"]["requires_approver_review"] is True
    assert expense["antifraud"]["ocr"]["issuer_cnpj"] == READ  # o lido continua visível

    # O colaborador não recebe o bloco antifraude, como nos outros alertas.
    s.act_as("colab")
    assert (await trip_detail(s))["expenses"][0]["antifraud"] is None


@pytest.mark.anyio
async def test_a_trip_with_a_cnpj_divergence_is_not_compliant_for_the_batch(scenario):
    s = scenario
    created = await _create_with_receipt(s, b"nota-4", issuer_cnpj=TYPED)
    await read_receipt(s, _uuid(created["id"]), amount="139.75", category=FOOD, cnpj=READ)
    s.act_as("colab")
    closed = await s.client.patch(
        f"/trips/{s.trips['main']}/close", json={"end_date": antifraud.today_sao_paulo().isoformat()}
    )
    assert closed.status_code == 200, closed.text
    s.act_as("admin")
    batch = await s.client.post(
        "/approvals/trips/approve", json={"trip_ids": [str(s.trips["main"])]}
    )
    assert batch.status_code == 200, batch.text
    assert batch.json()["approved"] == []
    assert batch.json()["skipped"][0]["code"] == "nao_conforme"


@pytest.mark.anyio
async def test_sefaz_reading_also_compares_the_cnpj(scenario):
    s = scenario
    created = await _create_with_receipt(s, b"nota-5", issuer_cnpj=TYPED)
    await read_receipt(
        s, _uuid(created["id"]), amount="139.75", cnpj=READ, sefaz=True,
        key=access_key(1, READ),
    )
    expense = await admin_expense(s)
    alert = next(a for a in expense["antifraud"]["risk_alerts"] if a["code"] == "divergencia_cnpj")
    assert alert["details"]["source"] == "sefaz"
    assert "SEFAZ" in alert["message"]


@pytest.mark.anyio
async def test_an_unreadable_cnpj_in_the_note_is_not_a_divergence(scenario):
    s = scenario
    created = await _create_with_receipt(s, b"nota-6", issuer_cnpj=TYPED)
    await read_receipt(s, _uuid(created["id"]), amount="139.75", category=FOOD, cnpj="12345678000100")
    assert "divergencia_cnpj" not in codes(await admin_expense(s))
    assert (await stored_cnpjs(s, _uuid(created["id"])))[0] == TYPED


@pytest.mark.anyio
async def test_reading_again_does_not_overwrite_the_typed_cnpj(scenario):
    s = scenario
    created = await _create_with_receipt(s, b"nota-7", issuer_cnpj=TYPED)
    expense_id = _uuid(created["id"])
    await read_receipt(s, expense_id, amount="139.75", category=FOOD, cnpj=READ)
    await _allow_new_reading(s, expense_id)
    await read_receipt(s, expense_id, amount="139.75", category=FOOD, cnpj=THIRD)
    assert await stored_cnpjs(s, expense_id) == (TYPED, THIRD)
    alert = next(
        a for a in (await admin_expense(s))["antifraud"]["risk_alerts"]
        if a["code"] == "divergencia_cnpj"
    )
    assert alert["details"]["read"] == THIRD


@pytest.mark.anyio
async def test_reading_again_replaces_a_cnpj_that_came_from_the_previous_reading(scenario):
    s = scenario
    created = await register(s, content=b"nota-8")  # ninguém digitou
    expense_id = _uuid(created.json()["id"])
    await read_receipt(s, expense_id, amount="139.75", category=FOOD, cnpj=READ)
    await _allow_new_reading(s, expense_id)
    await read_receipt(s, expense_id, amount="139.75", category=FOOD, cnpj=THIRD)
    assert await stored_cnpjs(s, expense_id) == (THIRD, THIRD)


# ---------------------------------------------------------------------------------------------
# Correção do OCR e edição
# ---------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_ocr_correction_can_inform_the_cnpj_and_the_divergence_follows_it(scenario):
    s = scenario
    created = await register(s, content=b"nota-9")
    expense_id = _uuid(created.json()["id"])
    await read_receipt(s, expense_id, amount="139.75", category=FOOD, cnpj=READ, confidence="0.61")

    body = {"amount": "139.75", "category_id": str(FOOD), "expense_date": EXPENSE_DAY.isoformat()}
    corrected = await s.client.patch(
        f"/expenses/{expense_id}/ocr", json={**body, "issuer_cnpj": "11.222.333/0001-81"}
    )
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()["issuer_cnpj"] == TYPED
    assert corrected.json()["status"] == "revisao_aprovador"
    assert await stored_cnpjs(s, expense_id) == (TYPED, READ)
    assert "divergencia_cnpj" in codes(await admin_expense(s))


@pytest.mark.anyio
async def test_ocr_correction_without_the_cnpj_keeps_the_one_the_expense_has(scenario):
    s = scenario
    created = await register(s, content=b"nota-10")
    expense_id = _uuid(created.json()["id"])
    await read_receipt(s, expense_id, amount="139.75", category=FOOD, cnpj=READ, confidence="0.61")
    corrected = await s.client.patch(
        f"/expenses/{expense_id}/ocr",
        json={"amount": "140.00", "category_id": str(FOOD), "expense_date": EXPENSE_DAY.isoformat()},
    )
    assert corrected.status_code == 200, corrected.text
    assert await stored_cnpjs(s, expense_id) == (READ, READ)


@pytest.mark.anyio
async def test_ocr_correction_refuses_an_invalid_cnpj(scenario):
    s = scenario
    created = await register(s, content=b"nota-11")
    expense_id = _uuid(created.json()["id"])
    await read_receipt(s, expense_id, amount="139.75", category=FOOD, cnpj=READ, confidence="0.61")
    response = await s.client.patch(
        f"/expenses/{expense_id}/ocr",
        json={"amount": "139.75", "category_id": str(FOOD),
              "expense_date": EXPENSE_DAY.isoformat(), "issuer_cnpj": "11222333000182"},
    )
    assert response.status_code == 422, response.text
    assert await stored_cnpjs(s, expense_id) == (READ, READ)


@pytest.mark.anyio
async def test_editing_only_the_cnpj_recomputes_the_divergence(scenario):
    s = scenario
    created = await register(s, content=b"nota-12")
    expense_id = _uuid(created.json()["id"])
    await read_receipt(s, expense_id, amount="139.75", category=FOOD, cnpj=READ)
    assert "divergencia_cnpj" not in codes(await admin_expense(s))

    s.act_as("colab")
    edited = await s.client.patch(f"/expenses/{expense_id}", json={"issuer_cnpj": TYPED})
    assert edited.status_code == 200, edited.text
    assert edited.json()["issuer_cnpj"] == TYPED
    assert "divergencia_cnpj" in codes(await admin_expense(s))

    s.act_as("colab")
    back = await s.client.patch(f"/expenses/{expense_id}", json={"issuer_cnpj": READ})
    assert back.status_code == 200, back.text
    assert "divergencia_cnpj" not in codes(await admin_expense(s))


@pytest.mark.anyio
async def test_edit_refuses_null_and_invalid_cnpj(scenario):
    s = scenario
    created = await register(s, content=b"nota-13")
    expense_id = created.json()["id"]
    for payload in ({"issuer_cnpj": None}, {"issuer_cnpj": "123"}, {"issuer_cnpj": "11222333000182"}):
        response = await s.client.patch(f"/expenses/{expense_id}", json=payload)
        assert response.status_code == 422, (payload, response.text)


@pytest.mark.anyio
async def test_changing_the_cnpj_of_an_approved_expense_sends_it_back_to_registered(scenario):
    s = scenario
    created = await register(s, content=b"nota-14")
    expense_id = _uuid(created.json()["id"])
    async with s.sessions.begin() as database:
        (await database.get(Expense, expense_id)).status = "aprovada"
    edited = await s.client.patch(f"/expenses/{expense_id}", json={"issuer_cnpj": TYPED})
    assert edited.status_code == 200, edited.text
    assert edited.json()["status"] == "registrada"


@pytest.mark.anyio
async def test_replacing_the_receipt_drops_the_cnpj_that_came_from_the_old_reading_only(scenario):
    s = scenario
    # a) CNPJ veio da leitura: some com a nota antiga.
    created = await register(s, content=b"nota-15")
    expense_id = _uuid(created.json()["id"])
    await read_receipt(s, expense_id, amount="139.75", category=FOOD, cnpj=READ)
    from receipt_ownership_support import owned_key
    new_key = owned_key(s.app, s.current["user"])
    s.storage.contents[new_key] = b"nota-15-nova"
    replaced = await s.client.patch(f"/expenses/{expense_id}", json={"object_key": new_key})
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["issuer_cnpj"] is None
    assert await stored_cnpjs(s, expense_id) == (None, None)

    # b) CNPJ digitado: continua valendo e o alerta antigo não sobrevive à nota nova.
    created = await _create_with_receipt(s, b"nota-16", issuer_cnpj=TYPED, trip="second", as_user="colab2")
    expense_id = _uuid(created["id"])
    await read_receipt(s, expense_id, amount="139.75", category=FOOD, cnpj=READ)
    newer_key = owned_key(s.app, s.current["user"])
    s.storage.contents[newer_key] = b"nota-16-nova"
    replaced = await s.client.patch(f"/expenses/{expense_id}", json={"object_key": newer_key})
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["issuer_cnpj"] == TYPED
    assert await stored_cnpjs(s, expense_id) == (TYPED, None)
    assert "divergencia_cnpj" not in codes(await admin_expense(s, "second"))


# ---------------------------------------------------------------------------------------------
# Duplicidade e exportação
# ---------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_typed_cnpj_never_feeds_the_duplicate_rules(scenario):
    s = scenario
    # Mesmo CNPJ digitado, mesma data e mesmo valor: sem leitura em comum, não há duplicidade.
    first = await _create_with_receipt(s, b"dup-1", issuer_cnpj=TYPED)
    second = await _create_with_receipt(
        s, b"dup-2", issuer_cnpj=TYPED, trip="second", as_user="colab2"
    )
    await read_receipt(s, _uuid(first["id"]), amount="139.75", category=FOOD, cnpj=READ)
    await read_receipt(s, _uuid(second["id"]), amount="139.75", category=FOOD, cnpj=THIRD)
    for trip in ("main", "second"):
        assert "duplicidade_cnpj_data_valor" not in codes(await admin_expense(s, trip))


@pytest.mark.anyio
async def test_duplicate_rule_still_uses_the_cnpj_read_from_the_note(scenario):
    s = scenario
    first = await _create_with_receipt(s, b"dup-3", issuer_cnpj=TYPED)
    second = await _create_with_receipt(
        s, b"dup-4", issuer_cnpj=THIRD, trip="second", as_user="colab2"
    )
    await read_receipt(s, _uuid(first["id"]), amount="139.75", category=FOOD, cnpj=READ)
    await read_receipt(s, _uuid(second["id"]), amount="139.75", category=FOOD, cnpj=READ)
    for trip in ("main", "second"):
        assert "duplicidade_cnpj_data_valor" in codes(await admin_expense(s, trip))


@pytest.mark.anyio
async def test_accounting_export_uses_the_typed_cnpj(scenario):
    s = scenario
    s.app.dependency_overrides[payments_module.session] = s.app.dependency_overrides[
        _trips_session()
    ]
    created = await _create_with_receipt(s, b"export-1", issuer_cnpj=TYPED)
    await read_receipt(s, _uuid(created["id"]), amount="139.75", category=FOOD, cnpj=READ)
    async with s.sessions.begin() as database:
        trip = await database.get(Trip, s.trips["main"])
        trip.end_date = antifraud.today_sao_paulo()  # a viagem aprovada precisa de data de encerramento
        trip.status = TripStatus.aprovada
    s.act_as("finance")
    exported = await s.client.get(
        "/payments/accounting-export",
        params={"start_date": TRIP_START.isoformat(), "end_date": antifraud.today_sao_paulo().isoformat(),
                "format": "json"},
    )
    assert exported.status_code == 200, exported.text
    rows = exported.json()
    assert [row["issuer_cnpj"] for row in rows] == [TYPED]


def test_issuer_cnpj_is_documented_in_the_openapi():
    from app.main import create_app

    schemas = create_app().openapi()["components"]["schemas"]
    for name in ("ExpenseCreate", "ExpenseUpdate", "ExpenseOcrCorrectionInput"):
        assert "issuer_cnpj" in schemas[name]["properties"], name
        assert "divergencia_cnpj" in schemas[name]["properties"]["issuer_cnpj"]["description"]
    assert "issuer_cnpj" in schemas["ExpenseResponse"]["properties"]


# ---------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------


async def _allow_new_reading(s, expense_id) -> None:
    """O worker só grava uma leitura por nota; reabre a nota como se fosse reprocessada."""
    async with s.sessions.begin() as database:
        receipt = await database.scalar(select(Receipt).where(Receipt.expense_id == expense_id))
        receipt.mongo_ref_id = None
        receipt.ocr_status = ReceiptOcrStatus.pendente


def _uuid(value):
    from uuid import UUID

    return UUID(str(value))


def _trips_session():
    from app.presentation.http.trips import session as trips_session

    return trips_session


async def _create_with_receipt(s, content: bytes, *, issuer_cnpj, trip="main", as_user=None) -> dict:
    """Registra a despesa com nota e CNPJ digitado; devolve o JSON da resposta."""
    from receipt_ownership_support import owned_key

    if as_user:
        s.act_as(as_user)
    object_key = owned_key(s.app, s.current["user"])
    s.storage.contents[object_key] = content
    response = await s.client.post(
        f"/trips/{s.trips[trip]}/expenses",
        json={"category_id": str(FOOD), "amount": "139.75", "expense_date": EXPENSE_DAY.isoformat(),
              "object_key": object_key, "has_receipt": True, "issuer_cnpj": issuer_cnpj},
    )
    assert response.status_code == 201, response.text
    return response.json()
