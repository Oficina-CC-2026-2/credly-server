"""GET /trips: filtros (status, from, to, user_id) e janela limit/offset."""
import asyncio
from datetime import date

from app.db.postgres.models import TripStatus
from trip_flow_support import (
    ADMIN, COLAB, COLAB2, COLAB2_ID, COLAB_ID, FINANCEIRO, OTHER_TENANT_ADMIN, OTHER_TENANT_USER,
    TENANT_B, build_scenario, trip_spec,
)


def run(coro):
    return asyncio.run(coro)


async def listing_scenario(caller=ADMIN):
    return await build_scenario(caller, {
        "t1": trip_spec(owner=COLAB_ID, status=TripStatus.aberta, start_date=date(2026, 10, 1)),
        "t2": trip_spec(owner=COLAB_ID, status=TripStatus.aguardando_aprovacao,
                        start_date=date(2026, 10, 15)),
        "t3": trip_spec(owner=COLAB2_ID, status=TripStatus.aprovada, start_date=date(2026, 11, 1)),
        "t4": trip_spec(owner=COLAB2_ID, status=TripStatus.rejeitada, start_date=date(2026, 11, 10)),
        "t5": trip_spec(owner=COLAB_ID, status=TripStatus.aprovada, start_date=date(2026, 11, 20)),
        "foreign": trip_spec(owner=OTHER_TENANT_USER, status=TripStatus.aprovada,
                             tenant=TENANT_B, start_date=date(2026, 11, 5)),
    })


def ids(response, scenario):
    names = {str(v): k for k, v in scenario.trips.items()}
    return [names[item["id"]] for item in response.json()["items"]]


def test_without_parameters_keeps_the_current_shape_and_order():
    async def scenario():
        s = await listing_scenario()
        response = await s.client.get("/trips")
        assert response.status_code == 200
        body = response.json()
        assert set(body) == {"items", "page", "page_size", "total"}
        assert (body["page"], body["page_size"], body["total"]) == (1, 20, 5)
        assert ids(response, s) == ["t5", "t4", "t3", "t2", "t1"]  # start_date desc, só do tenant
        legacy = await s.client.get("/trips", params={"page": 2, "page_size": 2})
        assert ids(legacy, s) == ["t3", "t2"]
        assert legacy.json()["page"] == 2 and legacy.json()["page_size"] == 2
        assert (await s.client.get("/trips", params={"page_size": 101})).status_code == 422
        await s.close()

    run(scenario())


def test_status_filter():
    async def scenario():
        s = await listing_scenario()
        approved = await s.client.get("/trips", params={"status": "aprovada"})
        assert ids(approved, s) == ["t5", "t3"] and approved.json()["total"] == 2
        awaiting = await s.client.get("/trips", params={"status": "aguardando_aprovacao"})
        assert ids(awaiting, s) == ["t2"]
        assert (await s.client.get("/trips", params={"status": "voando"})).status_code == 422
        await s.close()

    run(scenario())


def test_from_and_to_are_inclusive_on_the_trip_start_date():
    async def scenario():
        s = await listing_scenario()
        window = await s.client.get("/trips", params={"from": "2026-10-15", "to": "2026-11-10"})
        assert ids(window, s) == ["t4", "t3", "t2"]
        only_from = await s.client.get("/trips", params={"from": "2026-11-10"})
        assert ids(only_from, s) == ["t5", "t4"]
        only_to = await s.client.get("/trips", params={"to": "2026-10-15"})
        assert ids(only_to, s) == ["t2", "t1"]
        single_day = await s.client.get("/trips", params={"from": "2026-11-01", "to": "2026-11-01"})
        assert ids(single_day, s) == ["t3"]
        assert (await s.client.get("/trips", params={"from": "2026-11-10",
                                                     "to": "2026-11-01"})).status_code == 422
        assert (await s.client.get("/trips", params={"from": "ontem"})).status_code == 422
        await s.close()

    run(scenario())


def test_user_id_filter_respects_visibility_and_tenant():
    async def scenario():
        s = await listing_scenario()
        mine = await s.client.get("/trips", params={"user_id": str(COLAB2_ID)})
        assert ids(mine, s) == ["t4", "t3"]
        combined = await s.client.get("/trips", params={
            "user_id": str(COLAB_ID), "status": "aprovada", "from": "2026-11-01"})
        assert ids(combined, s) == ["t5"]
        # usuário de outro tenant: nada vaza
        assert (await s.client.get("/trips", params={"user_id": str(OTHER_TENANT_USER)})
                ).json()["items"] == []

        s.act_as(FINANCEIRO)
        assert ids(await s.client.get("/trips", params={"user_id": str(COLAB_ID)}), s) == [
            "t5", "t2", "t1"]

        s.act_as(COLAB)  # colaborador não enxerga viagens alheias nem com user_id
        assert (await s.client.get("/trips", params={"user_id": str(COLAB2_ID)})
                ).json()["items"] == []
        assert ids(await s.client.get("/trips", params={"user_id": str(COLAB_ID)}), s) == [
            "t5", "t2", "t1"]
        assert ids(await s.client.get("/trips", params={"status": "aprovada"}), s) == ["t5"]

        s.act_as(OTHER_TENANT_ADMIN)
        foreign = await s.client.get("/trips")
        assert ids(foreign, s) == ["foreign"] and foreign.json()["total"] == 1
        await s.close()

    run(scenario())


def test_limit_and_offset_window_keeps_the_pagination_shape():
    async def scenario():
        s = await listing_scenario()
        first = (await s.client.get("/trips", params={"limit": 2})).json()
        assert (first["page"], first["page_size"], first["total"]) == (1, 2, 5)
        assert len(first["items"]) == 2

        seen = []
        for offset in (0, 2, 4):
            body = (await s.client.get("/trips", params={"limit": 2, "offset": offset})).json()
            assert body["page"] == offset // 2 + 1 and body["total"] == 5
            seen += [item["id"] for item in body["items"]]
        assert len(seen) == 5 and len(set(seen)) == 5  # sem repetir nem perder

        unaligned = (await s.client.get("/trips", params={"limit": 2, "offset": 3})).json()
        assert unaligned["page"] == 2 and len(unaligned["items"]) == 2

        only_offset = (await s.client.get("/trips", params={"offset": 1})).json()
        assert only_offset["page_size"] == 50 and len(only_offset["items"]) == 4

        window_wins = (await s.client.get(
            "/trips", params={"limit": 3, "page": 9, "page_size": 1})).json()
        assert (window_wins["page"], window_wins["page_size"], len(window_wins["items"])) == (1, 3, 3)

        big = await s.client.get("/trips", params={"limit": 200})
        assert big.status_code == 200 and big.json()["page_size"] == 200
        beyond = (await s.client.get("/trips", params={"offset": 100})).json()
        assert beyond["items"] == [] and beyond["total"] == 5
        for bad in ({"limit": 0}, {"limit": 201}, {"offset": -1}, {"limit": "x"}):
            assert (await s.client.get("/trips", params=bad)).status_code == 422
        await s.close()

    run(scenario())


def test_total_and_window_apply_after_filters():
    async def scenario():
        s = await listing_scenario()
        body = (await s.client.get("/trips", params={
            "status": "aprovada", "limit": 1, "offset": 1})).json()
        assert body["total"] == 2 and body["page"] == 2 and len(body["items"]) == 1
        await s.close()

    run(scenario())
