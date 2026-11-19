"""M2: somente o dono pode alterar despesas e enviar a viagem."""
import pytest

from app.db.postgres.models import TripStatus
from trip_flow_support import ADMIN, COLAB, COLAB2, FINANCEIRO, build_scenario, trip_spec


WRITE_CASES = (
    ("post", "Apenas o dono da viagem pode adicionar despesas"),
    ("patch", "Apenas o dono da viagem pode editar a despesa"),
    ("delete", "Apenas o dono da viagem pode excluir a despesa"),
    ("close", "Apenas o dono da viagem pode encerrá-la"),
)


@pytest.mark.anyio
async def test_admin_and_financeiro_cannot_write_another_users_trip():
    scenario = await build_scenario(COLAB, {"trip": trip_spec(status=TripStatus.aberta)})
    trip_id = scenario.trips["trip"]
    expense_id = scenario.expenses["trip:0"]
    payload = {
        "category_id": "f6666666-6666-6666-6666-666666666666",
        "amount": "30.00",
        "expense_date": "2026-11-02",
    }

    for user in (ADMIN, FINANCEIRO):
        scenario.act_as(user)
        responses = (
            await scenario.client.post(f"/trips/{trip_id}/expenses", json=payload),
            await scenario.client.patch(f"/expenses/{expense_id}", json={"amount": "26.00"}),
            await scenario.client.delete(f"/expenses/{expense_id}"),
            await scenario.client.patch(f"/trips/{trip_id}/close", json={"end_date": "2026-11-03"}),
        )
        assert [(response.status_code, response.json()["detail"]) for response in responses] == [
            (403, detail) for _, detail in WRITE_CASES
        ]

    scenario.act_as(COLAB)
    owner_close = await scenario.client.patch(
        f"/trips/{trip_id}/close", json={"end_date": "2026-11-03"}
    )
    assert owner_close.status_code == 200
    await scenario.close()


@pytest.mark.anyio
async def test_another_collaborator_keeps_write_endpoints_hidden():
    scenario = await build_scenario(COLAB2, {"trip": trip_spec()})
    trip_id = scenario.trips["trip"]
    expense_id = scenario.expenses["trip:0"]
    scenario.act_as(COLAB2)

    responses = (
        await scenario.client.post(
            f"/trips/{trip_id}/expenses",
            json={
                "category_id": "f6666666-6666-6666-6666-666666666666",
                "amount": "30.00",
                "expense_date": "2026-11-02",
            },
        ),
        await scenario.client.patch(f"/expenses/{expense_id}", json={"amount": "26.00"}),
        await scenario.client.delete(f"/expenses/{expense_id}"),
        await scenario.client.patch(f"/trips/{trip_id}/close", json={"end_date": "2026-11-03"}),
    )
    assert [response.status_code for response in responses] == [404] * 4
    await scenario.close()
