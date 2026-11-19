"""B7: viagem sem despesas não é enviada para aprovação; valores só em decimal simples."""
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select
from trip_flow_support import CATEGORY_ID, COLAB, build_scenario, trip_spec

from app.db.postgres.models import Expense, Trip, TripStatus
from app.presentation.http.policy_schemas import RuleCreate
from app.presentation.http.trip_schemas import ExpenseCreate, ExpenseOcrCorrectionInput, ExpenseUpdate

EMPTY_TRIP_DETAIL = "Viagem sem despesas não pode ser enviada para aprovação"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_trip_without_expenses_cannot_be_closed():
    scenario = await build_scenario(COLAB, {
        "empty": trip_spec(status=TripStatus.aberta, expenses=[]),
    })
    trip_id = scenario.trips["empty"]

    response = await scenario.client.patch(f"/trips/{trip_id}/close", json={"end_date": "2026-11-03"})

    assert (response.status_code, response.json()["detail"]) == (409, EMPTY_TRIP_DETAIL)
    async with scenario.sessions() as db:
        trip = await db.get(Trip, trip_id)
        assert trip.status == TripStatus.aberta and trip.end_date is None and trip.submitted_at is None
    # Nada entra na fila do gestor nem notifica ninguém.
    assert scenario.mail.sent == []
    await scenario.close()


@pytest.mark.anyio
async def test_trip_with_an_expense_still_closes_and_deleting_it_blocks_the_close_again():
    scenario = await build_scenario(COLAB, {
        "one": trip_spec(status=TripStatus.aberta),
    })
    trip_id = scenario.trips["one"]
    expense_id = scenario.expenses["one:0"]

    assert (await scenario.client.delete(f"/expenses/{expense_id}")).status_code == 204
    blocked = await scenario.client.patch(f"/trips/{trip_id}/close", json={"end_date": "2026-11-03"})
    assert blocked.status_code == 409

    created = await scenario.client.post(f"/trips/{trip_id}/expenses", json={
        "category_id": str(CATEGORY_ID), "amount": "40.00", "expense_date": "2026-11-02",
    })
    assert created.status_code == 201, created.text
    closed = await scenario.client.patch(f"/trips/{trip_id}/close", json={"end_date": "2026-11-03"})
    assert closed.status_code == 200
    assert closed.json()["status"] == "aguardando_aprovacao"
    await scenario.close()


NOT_PLAIN = ["1e3", "1E3", "1e-2", "1_000", " 10", "10 ", "+5", "-1", "Infinity", "NaN", "0x10", "10,50", "", "abc"]


@pytest.mark.anyio
@pytest.mark.parametrize("amount", NOT_PLAIN)
async def test_http_rejects_amounts_that_are_not_plain_decimals(amount):
    scenario = await build_scenario(COLAB, {"open": trip_spec(status=TripStatus.aberta)})
    trip_id = scenario.trips["open"]
    expense_id = scenario.expenses["open:0"]

    created = await scenario.client.post(f"/trips/{trip_id}/expenses", json={
        "category_id": str(CATEGORY_ID), "amount": amount, "expense_date": "2026-11-02",
    })
    edited = await scenario.client.patch(f"/expenses/{expense_id}", json={"amount": amount})

    assert created.status_code == 422 and edited.status_code == 422
    async with scenario.sessions() as db:
        count = await db.scalar(select(func.count(Expense.id)).where(Expense.trip_id == trip_id))
    assert count == 1  # só a despesa que o cenário já trazia
    await scenario.close()


@pytest.mark.anyio
@pytest.mark.parametrize("amount", ["1000", "1000.5", "120.00", "0.01", 75.5, 10])
async def test_http_accepts_plain_decimal_strings_and_json_numbers(amount):
    scenario = await build_scenario(COLAB, {"open": trip_spec(status=TripStatus.aberta, expenses=[])})
    trip_id = scenario.trips["open"]

    created = await scenario.client.post(f"/trips/{trip_id}/expenses", json={
        "category_id": str(CATEGORY_ID), "amount": amount, "expense_date": "2026-11-02",
    })

    assert created.status_code == 201, created.text
    assert Decimal(created.json()["amount"]) == Decimal(str(amount))
    await scenario.close()


@pytest.mark.parametrize("model, extra", [
    (ExpenseCreate, {"category_id": uuid4(), "expense_date": date(2026, 11, 2)}),
    (ExpenseUpdate, {}),
    (ExpenseOcrCorrectionInput, {"category_id": uuid4(), "expense_date": date(2026, 11, 2)}),
])
def test_every_expense_schema_shares_the_plain_decimal_rule(model, extra):
    assert model(amount="1000", **extra).amount == Decimal("1000")
    with pytest.raises(ValidationError):
        model(amount="1e3", **extra)


def test_policy_rule_value_uses_the_same_rule():
    base = {"category_id": uuid4(), "tipo": "limite_por_despesa"}
    assert RuleCreate(valor="150.00", **base).valor == Decimal("150.00")
    with pytest.raises(ValidationError):
        RuleCreate(valor="1e3", **base)
