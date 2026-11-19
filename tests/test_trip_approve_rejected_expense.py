"""Aprovação individual da viagem aplica a regra da aprovação em lote para despesa rejeitada."""
import asyncio

from app.db.postgres.models import Trip, TripStatus
from trip_flow_support import ADMIN, ADMIN2, build_scenario, trip_spec

REJECTED_DETAIL = "Há despesa rejeitada"


def run(coro):
    return asyncio.run(coro)


async def trip_status(s, key):
    async with s.sessions() as db:
        return (await db.get(Trip, s.trips[key])).status


def test_single_approval_is_refused_while_an_expense_is_rejected_like_the_batch():
    async def scenario():
        s = await build_scenario(ADMIN, {
            "bad": trip_spec(expenses=[("registrada", "conforme", "10.00"),
                                       ("rejeitada", "conforme", "20.00")]),
            "ok": trip_spec(),
        })
        single = await s.client.post(f"/trips/{s.trips['bad']}/approve")
        assert single.status_code == 409
        assert single.json()["detail"] == REJECTED_DETAIL
        assert await trip_status(s, "bad") == TripStatus.aguardando_aprovacao
        assert s.audit.logs == [] and s.mail.sent == []

        # o lote recusa a mesma viagem pelo mesmo motivo
        batch = await s.client.post("/approvals/trips/approve",
                                    json={"trip_ids": [str(s.trips["bad"])]})
        skipped = batch.json()["skipped"][0]
        assert (skipped["code"], skipped["reason"]) == ("nao_conforme", single.json()["detail"])

        # viagem sem despesa rejeitada segue aprovando normalmente
        approved = await s.client.post(f"/trips/{s.trips['ok']}/approve")
        assert approved.status_code == 200 and approved.json()["status"] == "aprovada"
        await s.close()

    run(scenario())


def test_rejecting_a_trip_with_a_rejected_expense_is_still_allowed():
    async def scenario():
        s = await build_scenario(ADMIN, {"bad": trip_spec(
            expenses=[("rejeitada", "conforme", "20.00")])})
        rejected = await s.client.post(f"/trips/{s.trips['bad']}/reject",
                                       json={"reason": "Despesa sem nota"})
        assert rejected.status_code == 200 and rejected.json()["status"] == "rejeitada"
        await s.close()

    run(scenario())


def test_expense_rejected_through_the_api_blocks_the_trip_approval():
    async def scenario():
        s = await build_scenario(ADMIN, {"t": trip_spec(
            expenses=[("registrada", "conforme", "10.00"), ("registrada", "conforme", "20.00")])})
        expense_id = s.expenses["t:1"]
        rejected = await s.client.post(f"/expenses/{expense_id}/reject",
                                       json={"reason": "Valor incompatível"})
        assert rejected.status_code == 200
        blocked = await s.client.post(f"/trips/{s.trips['t']}/approve")
        assert blocked.status_code == 409 and blocked.json()["detail"] == REJECTED_DETAIL
        # despesa aprovada não impede
        s2 = await build_scenario(ADMIN2, {"t": trip_spec(
            expenses=[("aprovada", "conforme", "10.00"), ("registrada", "alerta", "20.00")])})
        assert (await s2.client.post(f"/trips/{s2.trips['t']}/approve")).status_code == 200
        await s.close()
        await s2.close()

    run(scenario())


def test_other_guards_still_win_before_the_expense_check():
    async def scenario():
        s = await build_scenario(ADMIN, {
            "done": trip_spec(status=TripStatus.aprovada,
                              expenses=[("rejeitada", "conforme", "20.00")]),
            "mine": trip_spec(owner=ADMIN.id, expenses=[("rejeitada", "conforme", "20.00")]),
        })
        not_waiting = await s.client.post(f"/trips/{s.trips['done']}/approve")
        assert not_waiting.status_code == 409
        assert not_waiting.json()["detail"] == "Viagem não está aguardando aprovação"
        own = await s.client.post(f"/trips/{s.trips['mine']}/approve")
        assert own.status_code == 403
        assert (await s.client.post(f"/trips/{s.trips['mine']}/approve")).status_code == 403
        await s.close()

    run(scenario())
