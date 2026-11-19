"""TripResponse: rejection_reason, submitted_at, decided_at e decided_by."""
import asyncio
from uuid import uuid4

from sqlalchemy import select

from app.db.postgres.models import Trip, TripStatus
from trip_flow_support import (
    ADMIN, ADMIN2, ADMIN_ID, COLAB, COLAB_ID, FINANCEIRO, build_scenario, trip_spec, utc,
)

NEW_FIELDS = {"rejection_reason", "submitted_at", "decided_at", "decided_by"}


def run(coro):
    return asyncio.run(coro)


def test_new_trip_and_open_trip_expose_null_decision_fields():
    async def scenario():
        s = await build_scenario(COLAB, {"open": trip_spec(status=TripStatus.aberta)})
        created = await s.client.post("/trips", json={"origin_city": "Recife",
                                                      "start_date": "2026-11-10"})
        assert created.status_code == 201
        body = created.json()
        assert NEW_FIELDS <= set(body)
        assert all(body[field] is None for field in NEW_FIELDS)

        detail = (await s.client.get(f"/trips/{s.trips['open']}")).json()
        assert all(detail[field] is None for field in NEW_FIELDS)
        listed = (await s.client.get("/trips")).json()["items"]
        assert all(item[field] is None for item in listed for field in NEW_FIELDS)
        await s.close()

    run(scenario())


def test_close_records_submitted_at_and_clears_a_previous_decision():
    async def scenario():
        s = await build_scenario(COLAB, {"reopened": trip_spec(
            status=TripStatus.aberta, rejection_reason="Sem nota", decided_at=utc(2026, 11, 5),
            decided_by_user_id=ADMIN_ID, submitted_at=utc(2026, 11, 4),
        )})
        before = (await s.client.get(f"/trips/{s.trips['reopened']}")).json()
        assert before["rejection_reason"] == "Sem nota"  # o colaborador vê o que corrigir
        assert before["decided_by"] == {"id": str(ADMIN_ID), "name": "Gestor Ana"}

        closed = await s.client.patch(f"/trips/{s.trips['reopened']}/close",
                                      json={"end_date": "2026-11-06"})
        assert closed.status_code == 200
        body = closed.json()
        assert body["status"] == "aguardando_aprovacao"
        assert body["submitted_at"] is not None and body["submitted_at"] != before["submitted_at"]
        assert body["rejection_reason"] is None
        assert body["decided_at"] is None and body["decided_by"] is None

        async with s.sessions() as db:
            trip = await db.scalar(select(Trip).where(Trip.id == s.trips["reopened"]))
            assert trip.decided_by_user_id is None
        await s.close()

    run(scenario())


def test_approval_exposes_who_and_when():
    async def scenario():
        s = await build_scenario(ADMIN, {"t": trip_spec(submitted_at=utc(2026, 11, 3))})
        trip_id = s.trips["t"]
        approved = await s.client.post(f"/trips/{trip_id}/approve")
        assert approved.status_code == 200
        body = approved.json()
        assert body["status"] == "aprovada"
        assert body["decided_by"] == {"id": str(ADMIN_ID), "name": "Gestor Ana"}
        assert body["decided_at"] is not None
        assert body["submitted_at"].startswith("2026-11-03")
        assert body["rejection_reason"] is None

        detail = (await s.client.get(f"/trips/{trip_id}")).json()
        listed = (await s.client.get("/trips")).json()["items"][0]
        for view in (detail, listed):
            assert view["decided_by"] == body["decided_by"]
            assert view["decided_at"] == body["decided_at"]
        await s.close()

    run(scenario())


def test_rejection_reason_reaches_the_owner_and_the_financeiro():
    async def scenario():
        s = await build_scenario(ADMIN, {"t": trip_spec(submitted_at=utc(2026, 11, 3))})
        trip_id = s.trips["t"]
        rejected = await s.client.post(f"/trips/{trip_id}/reject",
                                       json={"reason": "  Falta comprovante do hotel "})
        assert rejected.status_code == 200
        body = rejected.json()
        assert body["status"] == "rejeitada"
        assert body["rejection_reason"] == "Falta comprovante do hotel"
        assert body["decided_by"]["name"] == "Gestor Ana"

        for viewer in (COLAB, FINANCEIRO, ADMIN2):
            s.act_as(viewer)
            detail = (await s.client.get(f"/trips/{trip_id}")).json()
            assert detail["rejection_reason"] == "Falta comprovante do hotel"
            assert detail["decided_by"] == body["decided_by"]
            assert detail["decided_at"] == body["decided_at"]
            listed = (await s.client.get("/trips")).json()["items"]
            assert listed[0]["rejection_reason"] == "Falta comprovante do hotel"
        await s.close()

    run(scenario())


def test_batch_approval_returns_the_decider_on_every_trip():
    async def scenario():
        s = await build_scenario(ADMIN2, {"a": trip_spec(), "b": trip_spec()})
        response = await s.client.post(
            "/approvals/trips/approve",
            json={"trip_ids": [str(s.trips["a"]), str(s.trips["b"])]},
        )
        assert response.status_code == 200
        approved = response.json()["approved"]
        assert len(approved) == 2
        for trip in approved:
            assert trip["decided_by"] == {"id": str(ADMIN2.id), "name": "Gestor Beto"}
            assert trip["decided_at"] is not None and trip["rejection_reason"] is None
        await s.close()

    run(scenario())


def test_pending_queue_items_carry_the_new_fields_empty():
    async def scenario():
        s = await build_scenario(ADMIN, {"t": trip_spec(submitted_at=utc(2026, 11, 3))})
        item = (await s.client.get("/approvals/trips")).json()["items"][0]
        assert item["submitted_at"].startswith("2026-11-03")
        assert item["decided_at"] is None and item["decided_by"] is None
        assert item["rejection_reason"] is None
        await s.close()

    run(scenario())


def test_decider_that_no_longer_exists_is_reported_without_failing():
    async def scenario():
        gone = uuid4()
        s = await build_scenario(ADMIN, {"t": trip_spec(
            status=TripStatus.aprovada, decided_at=utc(2026, 11, 5), decided_by_user_id=gone)})
        body = (await s.client.get(f"/trips/{s.trips['t']}")).json()
        assert body["decided_by"] == {"id": str(gone), "name": "Usuário removido"}
        # decisões anteriores à migração não têm autor nem motivo
        legacy = await build_scenario(ADMIN, {"t": trip_spec(status=TripStatus.aprovada)})
        old = (await legacy.client.get(f"/trips/{legacy.trips['t']}")).json()
        assert old["decided_by"] is None and old["rejection_reason"] is None
        await s.close()
        await legacy.close()

    run(scenario())
