"""Achados baixos da revisão: teto de paginação, recalculate só para admin e auditoria órfã."""
import asyncio
import logging

import pytest
from sqlalchemy import select

from app.db.mongo.collections import InMemoryApprovalAuditCollection
from app.db.postgres.models import CategorySpendForecast, Trip, TripStatus
from app.presentation.http import trips as trips_module
from app.presentation.http.trips import get_approval_audit_collection_dep
from trip_flow_support import (
    ADMIN, COLAB2_ID, COLAB_ID, FINANCEIRO, build_scenario, trip_spec,
)


def run(coro):
    return asyncio.run(coro)


# --- L3: offset gigante vira 422, não 500 ------------------------------------------------------

def test_huge_offset_and_page_are_rejected_with_422():
    async def scenario():
        s = await build_scenario(ADMIN, {"t": trip_spec()})
        for url in (
            "/trips?offset=99999999999999999999",
            f"/trips?offset={trips_module.MAX_OFFSET + 1}",
            f"/trips?page={trips_module.MAX_PAGE + 1}",
            f"/approvals/trips?page={trips_module.MAX_PAGE + 1}",
            "/approvals/trips?page=99999999999999999999",
        ):
            assert (await s.client.get(url)).status_code == 422, url
        # o teto ainda cobre qualquer listagem real
        assert (await s.client.get(f"/trips?offset={trips_module.MAX_OFFSET}")).status_code == 200
        assert (await s.client.get("/trips?offset=0&limit=10")).json()["total"] == 1
        assert (await s.client.get(f"/trips?page={trips_module.MAX_PAGE}")).status_code == 200
        await s.close()

    run(scenario())


# --- L4: financeiro não recalcula previsões ----------------------------------------------------

def test_financeiro_cannot_recalculate_forecasts_but_admin_can():
    async def scenario():
        s = await build_scenario(FINANCEIRO, {"t": trip_spec(status=TripStatus.aprovada)})
        payload = {"window_months": 24, "horizon_months": 12, "reference_month": "2020-01-01"}
        denied = await s.client.post("/analytics/forecasts/recalculate", json=payload)
        assert denied.status_code == 403
        assert denied.json()["detail"] == "Apenas admin recalcula as previsões"
        async with s.sessions() as db:
            assert (await db.scalars(select(CategorySpendForecast))).all() == []
        # financeiro continua lendo o dashboard e as previsões
        assert (await s.client.get("/analytics/forecasts")).status_code == 200
        s.act_as(ADMIN)
        assert (await s.client.post("/analytics/forecasts/recalculate", json=payload)).status_code == 200
        await s.close()

    run(scenario())


# --- L1: auditoria órfã ------------------------------------------------------------------------

class FailsOnCall(InMemoryApprovalAuditCollection):
    """Falha na N-ésima gravação; `stay_down` mantém o Mongo fora do ar depois disso."""

    def __init__(self, nth: int, stay_down: bool = False):
        super().__init__()
        self.nth, self.stay_down, self.calls = nth, stay_down, 0

    async def record(self, **fields):
        self.calls += 1
        if self.calls == self.nth or (self.stay_down and self.calls > self.nth):
            raise RuntimeError("mongo indisponível")
        return await super().record(**fields)


async def two_pending(audit):
    s = await build_scenario(ADMIN, {
        "a": trip_spec(owner=COLAB_ID, status=TripStatus.aguardando_aprovacao),
        "b": trip_spec(owner=COLAB2_ID, status=TripStatus.aguardando_aprovacao),
    })
    s.app.dependency_overrides[get_approval_audit_collection_dep] = lambda: audit
    return s


async def statuses(s):
    async with s.sessions() as db:
        return {t.id: t.status for t in (await db.scalars(select(Trip))).all()}


def test_failed_batch_leaves_a_compensating_entry_for_the_audit_already_written():
    async def scenario():
        audit = FailsOnCall(nth=2)
        s = await two_pending(audit)
        response = await s.client.post("/approvals/trips/approve", json={
            "trip_ids": [str(s.trips["a"]), str(s.trips["b"])]})
        assert response.status_code == 503
        assert set((await statuses(s)).values()) == {TripStatus.aguardando_aprovacao}
        assert [log["action"] for log in audit.logs] == ["aprovacao", "aprovacao_revertida"]
        first, reverted = audit.logs
        assert first["resource_id"] == reverted["resource_id"] == str(s.trips["a"])
        assert reverted["antes"] == first["depois"] and reverted["depois"] == first["antes"]
        assert reverted["batch_id"] == first["batch_id"]
        await s.close()

    run(scenario())


def test_orphan_that_cannot_be_compensated_is_logged(caplog):
    async def scenario():
        audit = FailsOnCall(nth=2, stay_down=True)
        s = await two_pending(audit)
        caplog.set_level(logging.ERROR, logger="credly.audit")
        response = await s.client.post("/approvals/trips/approve", json={
            "trip_ids": [str(s.trips["a"]), str(s.trips["b"])]})
        assert response.status_code == 503
        assert [log["action"] for log in audit.logs] == ["aprovacao"]
        assert str(s.trips["a"]) in caplog.text and "sem compensação" in caplog.text
        await s.close()

    run(scenario())


def test_successful_batch_writes_no_compensation():
    async def scenario():
        audit = InMemoryApprovalAuditCollection()
        s = await two_pending(audit)
        response = await s.client.post("/approvals/trips/approve", json={
            "trip_ids": [str(s.trips["a"]), str(s.trips["b"])]})
        assert response.status_code == 200 and len(response.json()["approved"]) == 2
        assert [log["action"] for log in audit.logs] == ["aprovacao", "aprovacao"]
        await s.close()

    run(scenario())


def test_commit_failure_after_the_audit_write_is_compensated_in_the_single_path():
    async def scenario():
        audit = InMemoryApprovalAuditCollection()
        s = await two_pending(audit)

        async def failing_commit_session():
            async with s.sessions() as db:
                async def boom():
                    raise RuntimeError("commit falhou")
                db.commit = boom
                yield db

        s.app.dependency_overrides[trips_module.session] = failing_commit_session
        with pytest.raises(RuntimeError, match="commit falhou"):
            await s.client.post(f"/trips/{s.trips['a']}/approve")
        assert [log["action"] for log in audit.logs] == ["aprovacao", "aprovacao_revertida"]
        assert set((await statuses(s)).values()) == {TripStatus.aguardando_aprovacao}
        await s.close()

    run(scenario())
