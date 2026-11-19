"""POST /trips/{id}/reopen: o dono reabre a viagem rejeitada para corrigir e reenviar."""
import asyncio
from datetime import date

from sqlalchemy import select

from app.db.postgres.models import Expense, Trip, TripStatus
from app.presentation.http.trips import get_approval_audit_collection_dep
from trip_flow_support import (
    ADMIN, ADMIN2, COLAB, COLAB2, COLAB_ID, FINANCEIRO, OTHER_TENANT_ADMIN, build_scenario,
    trip_spec, utc,
)

REASON = "Falta comprovante do hotel"


def rejected_trip(**extra):
    return trip_spec(
        status=TripStatus.rejeitada, submitted_at=utc(2026, 11, 3), decided_at=utc(2026, 11, 4),
        closed_at=utc(2026, 11, 3), approval_status="rejeitada", rejection_reason=REASON,
        decided_by_user_id=ADMIN.id, **extra,
    )


def run(coro):
    return asyncio.run(coro)


def test_owner_reopens_a_rejected_trip_and_keeps_the_reason():
    async def scenario():
        s = await build_scenario(COLAB, {"t": rejected_trip()})
        response = await s.client.post(f"/trips/{s.trips['t']}/reopen")
        assert response.status_code == 200
        body = response.json()
        assert body["id"] == str(s.trips["t"])
        assert body["status"] == "aberta"
        assert body["end_date"] is None
        assert body["submitted_at"] is None and body["decided_at"] is None
        assert body["decided_by"] is None
        assert body["rejection_reason"] == REASON  # o colaborador vê o que corrigir

        async with s.sessions() as db:
            trip = await db.get(Trip, s.trips["t"])
            assert trip.status == TripStatus.aberta and trip.end_date is None
            assert trip.closed_at is None and trip.approved_at is None
            assert trip.approval_status == "pendente" and trip.decided_by_user_id is None

        log = s.audit.logs[-1]
        assert (log["action"], log["resource_type"]) == ("reabertura", "trip")
        assert log["user_id"] == str(COLAB_ID) and log["resource_id"] == str(s.trips["t"])
        assert log["antes"]["status"] == "rejeitada" and log["depois"]["status"] == "aberta"
        assert (await s.client.get(f"/trips/{s.trips['t']}")).json()["status"] == "aberta"
        await s.close()

    run(scenario())


def test_reopened_trip_can_be_resubmitted_and_then_approved():
    async def scenario():
        s = await build_scenario(COLAB, {"t": rejected_trip(expenses=[
            ("aprovada", "conforme", "10.00"), ("rejeitada", "conforme", "20.00"),
            ("registrada", "conforme", "5.00"),
        ])})
        trip_id = s.trips["t"]
        # sem reabrir, a viagem rejeitada continua fechada para edição
        assert (await s.client.patch(f"/trips/{trip_id}/close", json={})).status_code == 409

        assert (await s.client.post(f"/trips/{trip_id}/reopen")).status_code == 200
        reopen_log = s.audit.logs[-1]
        detail = (await s.client.get(f"/trips/{trip_id}")).json()
        assert sorted(e["status"] for e in detail["expenses"]) == [
            "registrada", "registrada", "rejeitada"
        ]

        blocked = await s.client.patch(f"/trips/{trip_id}/close", json={"end_date": "2026-11-08"})
        assert blocked.status_code == 409
        assert blocked.json()["detail"] == "Há despesa rejeitada; corrija ou exclua antes de reenviar"

        unchanged = await s.client.patch(
            f"/expenses/{s.expenses['t:1']}", json={"amount": "20.00"}
        )
        assert unchanged.status_code == 200
        assert unchanged.json()["status"] == "rejeitada"

        # Só uma mudança real feita pelo dono limpa a decisão da despesa e reavalia a política.
        edited = await s.client.patch(
            f"/expenses/{s.expenses['t:1']}", json={"amount": "21.00"}
        )
        assert edited.status_code == 200
        assert edited.json()["status"] == "registrada"

        # nova data de término e novo envio: limpa a decisão anterior
        resubmitted = await s.client.patch(f"/trips/{trip_id}/close", json={"end_date": "2026-11-08"})
        assert resubmitted.status_code == 200
        assert resubmitted.json()["status"] == "aguardando_aprovacao"
        assert resubmitted.json()["rejection_reason"] is None
        assert resubmitted.json()["submitted_at"] is not None

        s.act_as(ADMIN)
        approved = await s.client.post(f"/trips/{trip_id}/approve")
        assert approved.status_code == 200 and approved.json()["status"] == "aprovada"
        assert reopen_log["depois"]["despesas_reabertas"] == 1
        assert reopen_log["depois"]["despesas_rejeitadas_mantidas"] == 1
        await s.close()

    run(scenario())


def test_only_rejected_trips_can_be_reopened():
    async def scenario():
        s = await build_scenario(COLAB, {
            "open": trip_spec(status=TripStatus.aberta),
            "pending": trip_spec(),
            "approved": trip_spec(status=TripStatus.aprovada),
            "rejected": rejected_trip(),
        })
        for key in ("open", "pending", "approved"):
            response = await s.client.post(f"/trips/{s.trips[key]}/reopen")
            assert response.status_code == 409, key
            assert response.json()["detail"] == "Apenas viagens rejeitadas podem ser reabertas"
        assert (await s.client.post(f"/trips/{s.trips['rejected']}/reopen")).status_code == 200
        again = await s.client.post(f"/trips/{s.trips['rejected']}/reopen")
        assert again.status_code == 409
        assert len([log for log in s.audit.logs if log["action"] == "reabertura"]) == 1
        await s.close()

    run(scenario())


def test_only_the_owner_reopens_and_other_tenants_cannot_see_it():
    async def scenario():
        s = await build_scenario(COLAB2, {"t": rejected_trip()})
        trip_id = s.trips["t"]
        assert (await s.client.post(f"/trips/{trip_id}/reopen")).status_code == 404  # outro colaborador

        for user in (ADMIN, ADMIN2, FINANCEIRO):
            s.act_as(user)
            denied = await s.client.post(f"/trips/{trip_id}/reopen")
            assert denied.status_code == 403
            assert denied.json()["detail"] == "Apenas o dono da viagem pode reabri-la"

        s.act_as(OTHER_TENANT_ADMIN)
        assert (await s.client.post(f"/trips/{trip_id}/reopen")).status_code == 404
        s.act_as(COLAB)
        assert (await s.client.post("/trips/00000000-0000-0000-0000-000000000000/reopen")
                ).status_code == 404
        assert s.audit.logs == []
        async with s.sessions() as db:
            assert (await db.get(Trip, trip_id)).status == TripStatus.rejeitada
        await s.close()

    run(scenario())


def test_manager_whose_own_trip_was_rejected_can_reopen_it():
    async def scenario():
        s = await build_scenario(ADMIN2, {"mine": trip_spec(owner=ADMIN.id)})
        s.act_as(ADMIN2)
        rejected = await s.client.post(f"/trips/{s.trips['mine']}/reject", json={"reason": "Rever"})
        assert rejected.status_code == 200
        s.act_as(ADMIN)
        reopened = await s.client.post(f"/trips/{s.trips['mine']}/reopen")
        assert reopened.status_code == 200 and reopened.json()["rejection_reason"] == "Rever"
        await s.close()

    run(scenario())


def test_reopen_is_refused_and_nothing_changes_when_the_audit_trail_is_down():
    async def scenario():
        s = await build_scenario(COLAB, {"t": rejected_trip(expenses=[
            ("rejeitada", "conforme", "20.00")])})

        class BrokenAudit:
            async def record(self, **fields):
                raise ConnectionError("mongo fora do ar")

        s.app.dependency_overrides[get_approval_audit_collection_dep] = lambda: BrokenAudit()
        response = await s.client.post(f"/trips/{s.trips['t']}/reopen")
        assert response.status_code == 503
        async with s.sessions() as db:
            trip = await db.get(Trip, s.trips["t"])
            assert trip.status == TripStatus.rejeitada
            assert trip.end_date == date(2026, 11, 3) and trip.decided_by_user_id == ADMIN.id
            expense = await db.scalar(select(Expense).where(Expense.trip_id == s.trips["t"]))
            assert expense.status == "rejeitada"
        await s.close()

    run(scenario())
