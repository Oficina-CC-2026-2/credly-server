"""Ciclo financeiro depois da aprovação: situação de pagamento, lotes e exportação contábil.

Antes desta fatia a viagem aprovada não tinha situação de pagamento, o financeiro só lia e não
havia exportação para o ERP (models.py: Trip/Expense sem pagamento nem CNPJ do emitente).
"""
import asyncio
import csv
import io
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.mongo.collections import InMemoryApprovalAuditCollection
from app.db.postgres.models import (
    Base,
    Expense,
    ExpenseCategory,
    PaymentBatch,
    PaymentBatchTrip,
    PaymentStatus,
    Receipt,
    ReimbursementPolicy,
    Tenant,
    Trip,
    TripStatus,
    User,
    UserRole,
)
from app.domain.auth import AuthenticatedUser
from app.domain.entities.ocr_validation import FieldConfidence, OcrExtractionResult
from app.modules.expenses.ocr import (
    ReceiptOcrResult,
    persist_extracted_receipt_ocr,
    persist_receipt_ocr,
)
from app.presentation.http.payments import (
    _safe_csv_cell,
    get_payment_audit_collection,
    session as payments_session,
)
from trip_flow_support import (
    ADMIN,
    ADMIN2_ID,
    ADMIN_ID,
    CATEGORY_ID,
    COLAB,
    COLAB2,
    COLAB2_ID,
    COLAB_ID,
    FIN_ID,
    FINANCEIRO,
    OTHER_TENANT_USER,
    TENANT_A,
    TENANT_B,
    build_scenario,
    trip_spec,
    utc,
)

FIN2_ID = UUID("f0000000-0000-0000-0000-000000000002")
FINANCEIRO2 = AuthenticatedUser(id=FIN2_ID, tenant_id=TENANT_A, role="financeiro")
FINANCEIRO_B = AuthenticatedUser(id=uuid4(), tenant_id=TENANT_B, role="financeiro")
SUPER_ADMIN = AuthenticatedUser(id=uuid4(), tenant_id=None, role="super_admin")
CATEGORY_B = UUID("f6666666-6666-6666-6666-666666666667")
CSV_HEADER = [
    "cost_center", "category", "employee", "issuer_cnpj", "expense_date", "amount",
    "trip_id", "trip_origin", "batch_id", "payment_status",
]


def run(coro):
    return asyncio.run(coro)


def money(*amounts: str):
    return [("registrada", "conforme", amount) for amount in amounts]


def default_trips():
    approved = {"status": TripStatus.aprovada}
    return {
        "a1": trip_spec(**approved, city="Brasília", approved_at=utc(2026, 11, 10),
                        decided_by_user_id=ADMIN_ID, expenses=money("100.00", "50.50")),
        "a2": trip_spec(owner=COLAB2_ID, **approved, city="Goiânia", approved_at=utc(2026, 11, 11),
                        decided_by_user_id=ADMIN2_ID, expenses=money("80.00")),
        "a3": trip_spec(**approved, city="Recife", approved_at=utc(2026, 11, 12),
                        decided_by_user_id=ADMIN_ID, expenses=money("30.00")),
        "own": trip_spec(owner=FIN_ID, **approved, city="Manaus", approved_at=utc(2026, 11, 13),
                         decided_by_user_id=ADMIN_ID, expenses=money("20.00")),
        "empty": trip_spec(**approved, city="Natal", expenses=[]),
        "pending": trip_spec(city="Salvador"),
        "open": trip_spec(status=TripStatus.aberta, city="Belém"),
        "rejected": trip_spec(status=TripStatus.rejeitada, city="Fortaleza"),
        "other": trip_spec(owner=OTHER_TENANT_USER, tenant=TENANT_B, **approved, city="Curitiba",
                           expenses=[]),
    }


async def payments_scenario(caller=FINANCEIRO, trips=None):
    s = await build_scenario(caller, default_trips() if trips is None else trips)

    async def session_override():
        async with s.sessions() as db:
            yield db

    s.app.dependency_overrides[payments_session] = session_override
    s.app.dependency_overrides[get_payment_audit_collection] = lambda: s.audit
    async with s.sessions() as db:
        db.add(User(id=FIN2_ID, tenant_id=TENANT_A, name="Financeiro Beto",
                    email="beto@example.com", hashed_password="hash", role=UserRole.financeiro))
        db.add(ExpenseCategory(id=CATEGORY_B, tenant_id=TENANT_B, name="Alimentação B", active=True))
        await db.flush()
        if "other" in s.trips:
            db.add(Expense(id=uuid4(), tenant_id=TENANT_B, trip_id=s.trips["other"],
                           category_id=CATEGORY_B, amount=Decimal("999.00"),
                           expense_date=date(2026, 11, 2), status="registrada"))
        await db.commit()
    return s


async def get_row(s, model, key):
    async with s.sessions() as db:
        return await db.get(model, key)


async def all_rows(s, model):
    async with s.sessions() as db:
        return list((await db.scalars(select(model))).all())


async def trip_payment_status(s, key):
    return (await get_row(s, Trip, s.trips[key])).payment_status


async def batch_of(s, *keys, caller=None):
    if caller is not None:
        s.act_as(caller)
    response = await s.client.post(
        "/payments/batches", json={"trip_ids": [str(s.trips[key]) for key in keys]}
    )
    return response


def audit_actions(s, resource_type):
    return [(log["action"], log["resource_id"]) for log in s.audit.logs
            if log["resource_type"] == resource_type]


class BrokenAudit:
    async def record(self, **fields):
        raise RuntimeError("mongo fora do ar")


class FlakyAudit(InMemoryApprovalAuditCollection):
    """Falha numa única gravação (a de número ``fail_on``) e volta ao normal em seguida."""

    def __init__(self, fail_on: int) -> None:
        super().__init__()
        self.calls = 0
        self.fail_on = fail_on

    async def record(self, **fields):
        self.calls += 1
        if self.calls == self.fail_on:
            raise RuntimeError("mongo caiu no meio")
        return await super().record(**fields)


def csv_rows(response, delimiter=";"):
    return list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"), newline=""),
                               delimiter=delimiter))


# ------------------------------------------------------------ 1. situação de pagamento


def test_approval_puts_the_trip_in_the_financial_cycle_as_pending():
    async def scenario():
        s = await payments_scenario(ADMIN, {"single": trip_spec(), "bulk": trip_spec(),
                                            "open": trip_spec(status=TripStatus.aberta)})
        assert await trip_payment_status(s, "single") is None
        assert (await s.client.post(f"/trips/{s.trips['single']}/approve")).status_code == 200
        bulk = await s.client.post("/approvals/trips/approve",
                                   json={"trip_ids": [str(s.trips["bulk"])]})
        assert bulk.status_code == 200 and len(bulk.json()["approved"]) == 1

        s.act_as(COLAB)
        for key in ("single", "bulk"):
            body = (await s.client.get(f"/payments/trips/{s.trips[key]}")).json()
            assert body["payment_status"] == "pendente"
            assert body["approved_by_user_id"] == str(ADMIN_ID)
            assert body["approved_by_name"] == "Gestor Ana"
            assert body["batch_id"] is None and body["paid_by_user_id"] is None
            assert await trip_payment_status(s, key) is PaymentStatus.pendente
        assert await trip_payment_status(s, "open") is None
        await s.close()

    run(scenario())


def test_trip_that_is_not_approved_has_no_payment_status():
    async def scenario():
        s = await payments_scenario(COLAB)
        for key in ("pending", "open", "rejected"):
            response = await s.client.get(f"/payments/trips/{s.trips[key]}")
            assert response.status_code == 409, key
            assert await trip_payment_status(s, key) is None
        assert (await s.client.get(f"/payments/trips/{uuid4()}")).status_code == 404
        await s.close()

    run(scenario())


def test_database_only_lets_approved_trips_carry_a_payment_status():
    async def scenario():
        s = await payments_scenario(COLAB)
        async with s.sessions() as db:
            with pytest.raises(IntegrityError):
                await db.execute(update(Trip).where(Trip.id == s.trips["open"])
                                 .values(payment_status=PaymentStatus.pendente))
        async with s.sessions() as db:
            with pytest.raises(IntegrityError):
                await db.execute(update(Trip).where(Trip.id == s.trips["pending"])
                                 .values(payment_status=PaymentStatus.paga))
        await s.close()

    run(scenario())


def test_unrelated_update_does_not_reset_a_settled_payment_status():
    async def scenario():
        s = await payments_scenario()
        assert (await batch_of(s, "a1")).status_code == 201
        batch_id = (await all_rows(s, PaymentBatch))[0].id
        paid = await s.client.post(f"/payments/batches/{batch_id}/paid", json={"reference": "R1"})
        assert paid.status_code == 200
        async with s.sessions() as db:
            trip = await db.get(Trip, s.trips["a1"])
            trip.origin_city = "Brasília (corrigida)"
            await db.commit()
        assert await trip_payment_status(s, "a1") is PaymentStatus.paga
        await s.close()

    run(scenario())


def test_approved_trip_without_status_counts_as_pending_in_the_payment_routes():
    """UPDATE em massa, fora do ORM, não passa pelo evento do modelo: a rota não pode travar."""

    async def scenario():
        s = await payments_scenario()
        async with s.sessions() as db:
            await db.execute(text("UPDATE trip SET payment_status = NULL"))
            await db.commit()
        listed = (await s.client.get("/payments/trips?payment_status=pendente&page_size=100")).json()
        keys = {str(s.trips[key]) for key in ("a1", "a2", "a3", "own", "empty")}
        assert keys <= {item["trip_id"] for item in listed["items"]}
        assert {item["payment_status"] for item in listed["items"]} == {"pendente"}
        assert (await batch_of(s, "a1")).status_code == 201
        assert await trip_payment_status(s, "a1") is PaymentStatus.em_lote
        await s.close()

    run(scenario())


# ------------------------------------------------------------ 2. lote de pagamento


def test_only_financeiro_creates_payment_batches():
    async def scenario():
        s = await payments_scenario()
        for caller in (COLAB, ADMIN, SUPER_ADMIN):
            response = await batch_of(s, "a1", caller=caller)
            assert response.status_code == 403, caller.role
        assert await all_rows(s, PaymentBatch) == []
        assert await trip_payment_status(s, "a1") is PaymentStatus.pendente
        assert s.audit.logs == []
        await s.close()

    run(scenario())


def test_financeiro_creates_a_batch_with_approved_trips_and_audit():
    async def scenario():
        s = await payments_scenario()
        response = await batch_of(s, "a1", "a2")
        assert response.status_code == 201
        body = response.json()
        assert body["status"] == "em_lote"
        assert body["total"] == "230.50"
        assert body["created_by_user_id"] == str(FIN_ID)
        assert body["created_by_name"] == "Financeiro Fabi"
        assert body["paid_at"] is None and body["payment_reference"] is None
        assert body["paid_by_user_id"] is None and body["failure_reason"] is None
        by_trip = {item["trip_id"]: item for item in body["trips"]}
        assert by_trip[str(s.trips["a1"])]["amount"] == "150.50"
        assert by_trip[str(s.trips["a1"])]["owner_name"] == "Colaborador Um"
        assert by_trip[str(s.trips["a1"])]["approved_by_user_id"] == str(ADMIN_ID)
        assert by_trip[str(s.trips["a2"])]["amount"] == "80.00"
        assert {item["payment_status"] for item in body["trips"]} == {"em_lote"}

        for key in ("a1", "a2"):
            assert await trip_payment_status(s, key) is PaymentStatus.em_lote
        assert await trip_payment_status(s, "a3") is PaymentStatus.pendente

        batch_log = next(log for log in s.audit.logs if log["resource_type"] == "payment_batch")
        assert (batch_log["action"], batch_log["user_id"], batch_log["tenant_id"]) == (
            "criacao", str(FIN_ID), str(TENANT_A))
        assert batch_log["resource_id"] == body["id"]
        assert batch_log["depois"]["status"] == "em_lote"
        assert set(batch_log["depois"]["trip_ids"]) == {str(s.trips["a1"]), str(s.trips["a2"])}
        trip_logs = [log for log in s.audit.logs if log["resource_type"] == "trip"]
        assert {log["resource_id"] for log in trip_logs} == {str(s.trips["a1"]), str(s.trips["a2"])}
        for log in trip_logs:
            assert log["action"] == "pagamento_em_lote"
            assert (log["antes"]["payment_status"], log["depois"]["payment_status"]) == (
                "pendente", "em_lote")
            assert log["batch_id"] == body["id"]

        queue = (await s.client.get("/payments/trips?payment_status=pendente")).json()
        assert {item["trip_id"] for item in queue["items"]} >= {str(s.trips["a3"])}
        assert str(s.trips["a1"]) not in {item["trip_id"] for item in queue["items"]}
        await s.close()

    run(scenario())


def test_batch_total_ignores_rejected_expenses():
    async def scenario():
        s = await payments_scenario(trips={"mixed": trip_spec(
            status=TripStatus.aprovada,
            expenses=[("registrada", "conforme", "40.00"), ("rejeitada", "violacao", "15.00")])})
        response = await batch_of(s, "mixed")
        assert response.status_code == 201
        assert response.json()["total"] == "40.00"
        await s.close()

    run(scenario())


@pytest.mark.parametrize("blocked", ["pending", "open", "rejected", "empty", "other", "missing"])
def test_batch_refuses_trips_that_are_not_payable_and_changes_nothing(blocked):
    async def scenario():
        s = await payments_scenario()
        trip_ids = [str(s.trips["a1"]), str(uuid4() if blocked == "missing" else s.trips[blocked])]
        response = await s.client.post("/payments/batches", json={"trip_ids": trip_ids})
        assert response.status_code == 409
        assert trip_ids[1] in response.json()["detail"]
        assert await all_rows(s, PaymentBatch) == []
        assert await all_rows(s, PaymentBatchTrip) == []
        assert await trip_payment_status(s, "a1") is PaymentStatus.pendente
        assert s.audit.logs == []
        await s.close()

    run(scenario())


def test_trip_belongs_to_a_single_active_batch():
    async def scenario():
        s = await payments_scenario()
        first = await batch_of(s, "a1")
        assert first.status_code == 201
        second = await batch_of(s, "a1", "a3")
        assert second.status_code == 409
        assert await trip_payment_status(s, "a3") is PaymentStatus.pendente
        assert len(await all_rows(s, PaymentBatch)) == 1

        # a trava final é o índice único parcial, não só a checagem da rota
        async with s.sessions() as db:
            batch = PaymentBatch(id=uuid4(), tenant_id=TENANT_A, created_by_user_id=FIN2_ID)
            db.add(batch)
            await db.flush()
            db.add(PaymentBatchTrip(tenant_id=TENANT_A, batch_id=batch.id, trip_id=s.trips["a1"],
                                    amount=Decimal("1.00"), active=True))
            with pytest.raises(IntegrityError):
                await db.flush()
        await s.close()

    run(scenario())


def test_financeiro_cannot_batch_or_pay_a_trip_of_their_own():
    async def scenario():
        s = await payments_scenario()
        own = await batch_of(s, "a1", "own")
        assert own.status_code == 403
        assert await all_rows(s, PaymentBatch) == []

        created = await batch_of(s, "own", caller=FINANCEIRO2)
        assert created.status_code == 201
        s.act_as(FINANCEIRO)
        paid = await s.client.post(f"/payments/batches/{created.json()['id']}/paid",
                                   json={"reference": "AUTO-PAGAMENTO"})
        assert paid.status_code == 403
        batch = (await all_rows(s, PaymentBatch))[0]
        assert batch.status is PaymentStatus.em_lote and batch.paid_by_user_id is None
        assert await trip_payment_status(s, "own") is PaymentStatus.em_lote
        await s.close()

    run(scenario())


@pytest.mark.parametrize("body", [
    {"trip_ids": []},
    {"trip_ids": ["não-é-uuid"]},
    {"trip_ids": [str(uuid4())] * 2},
    {"trip_ids": [str(uuid4()) for _ in range(101)]},
    {"trip_ids": [str(uuid4())], "status": "paga"},
    {},
])
def test_batch_body_is_validated(body):
    async def scenario():
        s = await payments_scenario()
        assert (await s.client.post("/payments/batches", json=body)).status_code == 422
        await s.close()

    run(scenario())


def test_batches_are_listed_and_read_by_financeiro_and_admin_only():
    async def scenario():
        s = await payments_scenario()
        first = (await batch_of(s, "a1")).json()
        second = (await batch_of(s, "a2")).json()
        paid = await s.client.post(f"/payments/batches/{first['id']}/paid", json={"reference": "R-1"})
        assert paid.status_code == 200

        for caller in (FINANCEIRO, ADMIN):
            s.act_as(caller)
            listed = (await s.client.get("/payments/batches")).json()
            assert listed["total"] == 2 and listed["page"] == 1
            assert {item["id"] for item in listed["items"]} == {first["id"], second["id"]}
            only_paid = (await s.client.get("/payments/batches?status=paga")).json()
            assert [item["id"] for item in only_paid["items"]] == [first["id"]]
            only_open = (await s.client.get("/payments/batches?status=em_lote")).json()
            assert [item["id"] for item in only_open["items"]] == [second["id"]]
            detail = await s.client.get(f"/payments/batches/{first['id']}")
            assert detail.status_code == 200 and detail.json()["status"] == "paga"
        page = (await s.client.get("/payments/batches?page_size=1&page=2")).json()
        assert len(page["items"]) == 1 and page["total"] == 2

        assert (await s.client.get("/payments/batches?status=pendente")).status_code == 422
        assert (await s.client.get("/payments/batches?page_size=101")).status_code == 422
        s.act_as(COLAB)
        assert (await s.client.get("/payments/batches")).status_code == 403
        assert (await s.client.get(f"/payments/batches/{first['id']}")).status_code == 403
        await s.close()

    run(scenario())


# ------------------------------------------------------------ 3. liquidação e notificação


def test_marking_the_batch_paid_records_who_when_and_notifies_the_collaborators():
    async def scenario():
        s = await payments_scenario()
        created = (await batch_of(s, "a1", "a2")).json()
        paid = await s.client.post(
            f"/payments/batches/{created['id']}/paid",
            json={"paid_at": "2026-12-09T17:30:00+00:00", "reference": "  PIX-E2E-00042  "},
        )
        assert paid.status_code == 200
        body = paid.json()
        assert body["status"] == "paga"
        assert body["payment_reference"] == "PIX-E2E-00042"
        assert body["paid_by_user_id"] == str(FIN_ID) and body["paid_by_name"] == "Financeiro Fabi"
        assert body["paid_at"].startswith("2026-12-09T17:30:00")
        assert body["failed_at"] is None and body["failure_reason"] is None
        assert {item["payment_status"] for item in body["trips"]} == {"paga"}

        for key in ("a1", "a2"):
            assert await trip_payment_status(s, key) is PaymentStatus.paga
        items = await all_rows(s, PaymentBatchTrip)
        assert items and all(item.active is False for item in items)
        stored = (await all_rows(s, PaymentBatch))[0]
        assert (stored.paid_by_user_id, stored.payment_reference) == (FIN_ID, "PIX-E2E-00042")

        notified = {(n["user_id"], n["kind"]) for n in s.store.items}
        assert notified == {(str(COLAB_ID), "pagamento_realizado"),
                            (str(COLAB2_ID), "pagamento_realizado")}
        first = next(n for n in s.store.items if n["user_id"] == str(COLAB_ID))
        assert "R$ 150,50" in first["body"] and "PIX-E2E-00042" in first["body"]
        assert first["data"]["trip_id"] == str(s.trips["a1"])
        assert first["data"]["batch_id"] == created["id"]
        assert first["data"]["payment_status"] == "paga"
        assert {mail["to"] for mail in s.mail.sent} == {f"{COLAB_ID}@example.com",
                                                          f"{COLAB2_ID}@example.com"}
        assert all("Pagamento realizado" in mail["subject"] for mail in s.mail.sent)

        batch_log = [log for log in s.audit.logs
                     if log["resource_type"] == "payment_batch" and log["action"] == "pagamento"][0]
        assert batch_log["user_id"] == str(FIN_ID)
        assert batch_log["antes"] == {"status": "em_lote"}
        assert batch_log["depois"]["payment_reference"] == "PIX-E2E-00042"
        assert batch_log["depois"]["paid_by_user_id"] == str(FIN_ID)
        trip_log = next(log for log in s.audit.logs if log["resource_type"] == "trip"
                        and log["action"] == "pagamento_realizado"
                        and log["resource_id"] == str(s.trips["a1"]))
        assert trip_log["antes"]["payment_status"] == "em_lote"
        assert trip_log["depois"]["payment_status"] == "paga"
        assert trip_log["depois"]["approved_by_user_id"] == str(ADMIN_ID)  # quem aprovou

        s.act_as(COLAB)
        mine = (await s.client.get(f"/payments/trips/{s.trips['a1']}")).json()
        assert mine["payment_status"] == "paga" and mine["batch_status"] == "paga"
        assert mine["payment_reference"] == "PIX-E2E-00042"
        assert mine["paid_by_user_id"] == str(FIN_ID) and mine["paid_by_name"] == "Financeiro Fabi"
        assert mine["approved_by_user_id"] == str(ADMIN_ID) and mine["total"] == "150.50"
        assert mine["batch_id"] == created["id"]
        assert (await s.client.get(f"/payments/trips/{s.trips['a2']}")).status_code == 404
        await s.close()

    run(scenario())


def test_paid_at_defaults_to_now():
    async def scenario():
        s = await payments_scenario()
        created = (await batch_of(s, "a1")).json()
        before = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1)
        paid = await s.client.post(f"/payments/batches/{created['id']}/paid",
                                   json={"reference": "SEM-DATA"})
        assert paid.status_code == 200
        paid_at = datetime.fromisoformat(paid.json()["paid_at"]).replace(tzinfo=None)
        assert before <= paid_at <= datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=1)
        await s.close()

    run(scenario())


def test_only_financeiro_settles_and_other_tenants_do_not_see_the_batch():
    async def scenario():
        s = await payments_scenario()
        created = (await batch_of(s, "a1")).json()
        paths = [f"/payments/batches/{created['id']}/paid", f"/payments/batches/{created['id']}/failed"]
        bodies = [{"reference": "X"}, {"reason": "Y"}]
        for caller in (COLAB, ADMIN, SUPER_ADMIN):
            s.act_as(caller)
            for path, body in zip(paths, bodies):
                assert (await s.client.post(path, json=body)).status_code == 403, (caller.role, path)
        s.act_as(FINANCEIRO_B)
        for path, body in zip(paths, bodies):
            assert (await s.client.post(path, json=body)).status_code == 404
        assert (await s.client.get(f"/payments/batches/{created['id']}")).status_code == 404
        assert (await s.client.get("/payments/batches")).json()["items"] == []

        stored = (await all_rows(s, PaymentBatch))[0]
        assert stored.status is PaymentStatus.em_lote and stored.paid_by_user_id is None
        assert await trip_payment_status(s, "a1") is PaymentStatus.em_lote
        assert s.store.items == [] and s.mail.sent == []
        await s.close()

    run(scenario())


def test_a_batch_is_settled_only_once():
    async def scenario():
        s = await payments_scenario()
        created = (await batch_of(s, "a1")).json()
        path = f"/payments/batches/{created['id']}"
        assert (await s.client.post(f"{path}/paid", json={"reference": "R1"})).status_code == 200
        assert (await s.client.post(f"{path}/paid", json={"reference": "R2"})).status_code == 409
        assert (await s.client.post(f"{path}/failed", json={"reason": "tarde demais"})).status_code == 409
        stored = (await all_rows(s, PaymentBatch))[0]
        assert stored.payment_reference == "R1"
        assert len(s.store.items) == 1  # só o primeiro pagamento notificou
        # viagem paga não volta para outro lote
        assert (await batch_of(s, "a1")).status_code == 409
        assert (await s.client.post(f"/payments/batches/{uuid4()}/paid",
                                    json={"reference": "R"})).status_code == 404
        await s.close()

    run(scenario())


@pytest.mark.parametrize("body", [
    {"reference": ""},
    {"reference": "   "},
    {},
    {"reference": "x" * 201},
    {"reference": "R", "paid_at": "2026-12-09T10:00:00"},  # sem fuso
    {"reference": "R", "paid_at": "2999-01-01T10:00:00+00:00"},  # futuro
    {"reference": "R", "paid_at": "ontem"},
    {"reference": "R", "paid_by_user_id": str(uuid4())},
])
def test_payment_body_is_validated(body):
    async def scenario():
        s = await payments_scenario()
        created = (await batch_of(s, "a1")).json()
        response = await s.client.post(f"/payments/batches/{created['id']}/paid", json=body)
        assert response.status_code == 422
        assert (await all_rows(s, PaymentBatch))[0].status is PaymentStatus.em_lote
        await s.close()

    run(scenario())


def test_failed_batch_releases_the_trips_notifies_and_can_be_paid_in_a_new_batch():
    async def scenario():
        s = await payments_scenario()
        first = (await batch_of(s, "a1", "a3")).json()
        for body in ({"reason": ""}, {"reason": "r" * 501}, {}):
            assert (await s.client.post(f"/payments/batches/{first['id']}/failed",
                                        json=body)).status_code == 422
        failed = await s.client.post(f"/payments/batches/{first['id']}/failed",
                                     json={"reason": "Banco rejeitou a chave PIX"})
        assert failed.status_code == 200
        body = failed.json()
        assert body["status"] == "falhou" and body["failure_reason"] == "Banco rejeitou a chave PIX"
        assert body["failed_at"] is not None and body["paid_at"] is None
        assert body["paid_by_user_id"] is None and body["payment_reference"] is None
        for key in ("a1", "a3"):
            assert await trip_payment_status(s, key) is PaymentStatus.falhou
        assert {n["kind"] for n in s.store.items} == {"pagamento_falhou"}
        assert all("Banco rejeitou a chave PIX" in n["body"] for n in s.store.items)
        assert all("Falha no pagamento" in mail["subject"] for mail in s.mail.sent)
        log = next(log for log in s.audit.logs if log["action"] == "falha")
        assert log["reason"] == "Banco rejeitou a chave PIX" and log["user_id"] == str(FIN_ID)

        failed_queue = (await s.client.get("/payments/trips?payment_status=falhou")).json()
        assert {item["trip_id"] for item in failed_queue["items"]} == {
            str(s.trips["a1"]), str(s.trips["a3"])}
        assert all(item["failure_reason"] == "Banco rejeitou a chave PIX"
                   for item in failed_queue["items"])

        second = await batch_of(s, "a1")
        assert second.status_code == 201
        assert await trip_payment_status(s, "a1") is PaymentStatus.em_lote
        assert await trip_payment_status(s, "a3") is PaymentStatus.falhou
        again = await s.client.post(f"/payments/batches/{second.json()['id']}/paid",
                                    json={"reference": "PIX-2"})
        assert again.status_code == 200
        assert await trip_payment_status(s, "a1") is PaymentStatus.paga

        old = (await s.client.get(f"/payments/batches/{first['id']}")).json()
        assert old["status"] == "falhou"
        assert {item["payment_status"] for item in old["trips"]} == {"falhou"}
        current = (await s.client.get(f"/payments/trips/{s.trips['a1']}")).json()
        assert current["payment_status"] == "paga" and current["batch_id"] == second.json()["id"]
        await s.close()

    run(scenario())


def test_payment_is_not_applied_when_the_audit_trail_fails():
    async def scenario():
        s = await payments_scenario()
        s.app.dependency_overrides[get_payment_audit_collection] = lambda: BrokenAudit()
        refused = await batch_of(s, "a1")
        assert refused.status_code == 503
        assert await all_rows(s, PaymentBatch) == [] and await all_rows(s, PaymentBatchTrip) == []
        assert await trip_payment_status(s, "a1") is PaymentStatus.pendente

        s.app.dependency_overrides[get_payment_audit_collection] = lambda: s.audit
        created = (await batch_of(s, "a1")).json()
        s.app.dependency_overrides[get_payment_audit_collection] = lambda: BrokenAudit()
        for path, body in ((f"/payments/batches/{created['id']}/paid", {"reference": "R"}),
                           (f"/payments/batches/{created['id']}/failed", {"reason": "x"})):
            assert (await s.client.post(path, json=body)).status_code == 503
        stored = (await all_rows(s, PaymentBatch))[0]
        assert stored.status is PaymentStatus.em_lote and stored.paid_at is None
        assert await trip_payment_status(s, "a1") is PaymentStatus.em_lote
        assert s.store.items == [] and s.mail.sent == []

        s.app.dependency_overrides[get_payment_audit_collection] = lambda: s.audit
        ok = await s.client.post(f"/payments/batches/{created['id']}/paid", json={"reference": "R"})
        assert ok.status_code == 200
        await s.close()

    run(scenario())


def test_audit_entries_already_written_are_compensated_when_a_later_one_fails():
    async def scenario():
        s = await payments_scenario()
        flaky = FlakyAudit(fail_on=2)  # grava o lote e cai na primeira viagem
        s.app.dependency_overrides[get_payment_audit_collection] = lambda: flaky
        response = await batch_of(s, "a1", "a2")
        assert response.status_code == 503
        assert await all_rows(s, PaymentBatch) == []
        assert [log["action"] for log in flaky.logs] == ["criacao", "criacao_revertida"]
        assert await trip_payment_status(s, "a1") is PaymentStatus.pendente
        await s.close()

    run(scenario())


def test_payment_routes_are_isolated_by_tenant():
    async def scenario():
        s = await payments_scenario()
        created = (await batch_of(s, "a1")).json()
        s.act_as(FINANCEIRO_B)
        crossed = await s.client.post("/payments/batches", json={"trip_ids": [str(s.trips["a2"])]})
        assert crossed.status_code == 409
        assert await trip_payment_status(s, "a2") is PaymentStatus.pendente
        assert (await s.client.get(f"/payments/trips/{s.trips['a1']}")).status_code == 404
        assert (await s.client.get(f"/payments/batches/{created['id']}")).status_code == 404
        queue = (await s.client.get("/payments/trips")).json()
        assert {item["trip_id"] for item in queue["items"]} == {str(s.trips["other"])}
        assert len(await all_rows(s, PaymentBatch)) == 1
        await s.close()

    run(scenario())


def test_trip_payment_list_is_scoped_by_role():
    async def scenario():
        s = await payments_scenario(COLAB)
        mine = (await s.client.get("/payments/trips?page_size=100")).json()
        assert {item["trip_id"] for item in mine["items"]} == {str(s.trips["a1"]),
                                                               str(s.trips["a3"]),
                                                               str(s.trips["empty"])}
        assert mine["total"] == 3 and mine["page"] == 1
        for caller in (FINANCEIRO, ADMIN):
            s.act_as(caller)
            everyone = (await s.client.get("/payments/trips?page_size=100")).json()
            assert everyone["total"] == 5  # a1, a2, a3, own, empty
            only = (await s.client.get(f"/payments/trips?payment_status=paga")).json()
            assert only["items"] == []
        first = (await s.client.get("/payments/trips?page_size=1&page=1")).json()
        assert first["total"] == 5 and len(first["items"]) == 1
        assert (await s.client.get("/payments/trips?payment_status=aprovada")).status_code == 422
        s.act_as(SUPER_ADMIN)
        assert (await s.client.get("/payments/trips")).status_code == 403
        await s.close()

    run(scenario())


# ------------------------------------------------------------ 4. exportação contábil


async def prepare_export(s):
    async with s.sessions() as db:
        await db.execute(update(User).where(User.id == COLAB_ID).values(department="Engenharia"))
        await db.execute(update(User).where(User.id == COLAB2_ID).values(department="Comercial"))
        first = (await db.scalars(select(Expense).where(Expense.trip_id == s.trips["a1"])
                                  .order_by(Expense.amount.desc()))).first()
        first.issuer_cnpj = "11222333000181"
        await db.commit()


def export_url(**params):
    query = {"start_date": "2026-11-01", "end_date": "2026-11-30", **params}
    return "/payments/accounting-export?" + "&".join(f"{k}={v}" for k, v in query.items())


def test_accounting_export_csv_defaults_to_pt_br_and_lists_only_approved_expenses():
    async def scenario():
        s = await payments_scenario()
        await prepare_export(s)
        batch = (await batch_of(s, "a1")).json()
        paid = await s.client.post(f"/payments/batches/{batch['id']}/paid", json={"reference": "R-9"})
        assert paid.status_code == 200
        for caller in (FINANCEIRO, ADMIN):
            s.act_as(caller)
            response = await s.client.get(export_url())
            assert response.status_code == 200
            assert response.headers["content-type"] == "text/csv; charset=utf-8"
            assert response.headers["content-disposition"] == (
                'attachment; filename="despesas-aprovadas-2026-11-01-2026-11-30.csv"')
            assert response.headers["cache-control"] == "no-store"
            assert response.content.startswith(b"\xef\xbb\xbf")
            assert response.content.decode("utf-8-sig").splitlines()[0] == ";".join(CSV_HEADER)
            rows = csv_rows(response)
            # só viagem aprovada do tenant: a1 (2), a2, a3 e own; nada de aberta/pendente/outro tenant
            assert sorted(row["amount"] for row in rows) == [
                "100,00", "20,00", "30,00", "50,50", "80,00"]
            big = next(row for row in rows if row["amount"] == "100,00")
            assert big == {
                "cost_center": "Engenharia",
                "category": "Alimentação",
                "employee": "Colaborador Um",
                "issuer_cnpj": "11222333000181",
                "expense_date": "2026-11-02",
                "amount": "100,00",
                "trip_id": str(s.trips["a1"]),
                "trip_origin": "Brasília",
                "batch_id": batch["id"],
                "payment_status": "paga",
            }
            small = next(row for row in rows if row["amount"] == "50,50")
            assert small["issuer_cnpj"] == "" and small["payment_status"] == "paga"
            pending = next(row for row in rows if row["amount"] == "30,00")
            assert pending["payment_status"] == "pendente" and pending["batch_id"] == ""
            assert "999,00" not in response.text
        await s.close()

    run(scenario())


def test_accounting_export_separators_and_bom_are_configurable():
    async def scenario():
        s = await payments_scenario()
        await prepare_export(s)
        response = await s.client.get(export_url(separator="%7C", decimal_separator=".", bom="false"))
        assert response.status_code == 200
        assert not response.content.startswith(b"\xef\xbb\xbf")
        rows = csv_rows(response, delimiter="|")
        assert sorted(row["amount"] for row in rows) == ["100.00", "20.00", "30.00", "50.50", "80.00"]
        assert list(rows[0]) == CSV_HEADER
        comma = csv_rows(await s.client.get(export_url(separator=",", decimal_separator=".")),
                         delimiter=",")
        assert len(comma) == 5 and "100.00" in {row["amount"] for row in comma}
        tab = csv_rows(await s.client.get(export_url(separator="%09")), delimiter="\t")
        assert len(tab) == 5
        await s.close()

    run(scenario())


def test_accounting_export_json_has_the_same_rows():
    async def scenario():
        s = await payments_scenario()
        await prepare_export(s)
        batch = (await batch_of(s, "a1")).json()
        response = await s.client.get(export_url(format="json"))
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/json")
        items = response.json()
        assert len(items) == 5
        assert set(items[0]) == set(CSV_HEADER)
        big = next(item for item in items if item["amount"] == "100.00")
        assert big["cost_center"] == "Engenharia" and big["issuer_cnpj"] == "11222333000181"
        assert big["batch_id"] == batch["id"] and big["payment_status"] == "em_lote"
        assert big["trip_id"] == str(s.trips["a1"]) and big["employee"] == "Colaborador Um"
        await s.close()

    run(scenario())


def test_accounting_export_filters_by_period_and_payment_status():
    async def scenario():
        s = await payments_scenario()
        await prepare_export(s)
        async with s.sessions() as db:
            await db.execute(update(Expense).where(Expense.trip_id == s.trips["a3"])
                             .values(expense_date=date(2026, 12, 15)))
            await db.execute(update(Expense).where(Expense.trip_id == s.trips["a2"])
                             .values(expense_date=date(2026, 11, 30)))
            await db.commit()
        november = csv_rows(await s.client.get(export_url()))
        assert sorted(row["amount"] for row in november) == ["100,00", "20,00", "50,50", "80,00"]
        december = csv_rows(await s.client.get(export_url(start_date="2026-12-01",
                                                            end_date="2026-12-31")))
        assert [row["amount"] for row in december] == ["30,00"]
        edge = csv_rows(await s.client.get(export_url(start_date="2026-11-30", end_date="2026-11-30")))
        assert [row["amount"] for row in edge] == ["80,00"]  # limites inclusivos

        batch = (await batch_of(s, "a1")).json()
        await s.client.post(f"/payments/batches/{batch['id']}/paid", json={"reference": "R-1"})
        paid = csv_rows(await s.client.get(export_url(payment_status="paga")))
        assert sorted(row["amount"] for row in paid) == ["100,00", "50,50"]
        pending = csv_rows(await s.client.get(export_url(payment_status="pendente")))
        assert sorted(row["amount"] for row in pending) == ["20,00", "80,00"]
        await s.close()

    run(scenario())


def test_accounting_export_leaves_out_rejected_expenses():
    async def scenario():
        s = await payments_scenario(trips={"mixed": trip_spec(
            status=TripStatus.aprovada,
            expenses=[("registrada", "conforme", "40.00"), ("rejeitada", "violacao", "15.00")])})
        rows = csv_rows(await s.client.get(export_url()))
        assert [row["amount"] for row in rows] == ["40,00"]
        await s.close()

    run(scenario())


def test_accounting_export_neutralizes_formula_injection_in_csv_only():
    async def scenario():
        s = await payments_scenario()
        async with s.sessions() as db:
            await db.execute(update(User).where(User.id == COLAB_ID).values(
                name='=HYPERLINK("http://evil.example","clique")', department="-2+3"))
            await db.execute(update(User).where(User.id == COLAB2_ID).values(
                name="@SUM(1+1)", department="\t=cmd|' /C calc'!A0"))
            await db.execute(update(ExpenseCategory).where(ExpenseCategory.id == CATEGORY_ID)
                             .values(name="+Alimentação"))
            await db.execute(update(Trip).where(Trip.id == s.trips["a3"]).values(origin_city="Rio-Sul"))
            await db.commit()
        response = await s.client.get(export_url())
        assert response.status_code == 200
        rows = csv_rows(response)
        assert rows
        for row in rows:
            assert row["category"] == "'+Alimentação"
            for column in ("employee", "cost_center", "category", "trip_origin"):
                assert not row[column].startswith(("=", "+", "-", "@", "\t")), (column, row[column])
        by_trip = {row["trip_id"]: row for row in rows}
        one = by_trip[str(s.trips["a1"])]
        assert one["employee"] == '\'=HYPERLINK("http://evil.example","clique")'
        assert one["cost_center"] == "'-2+3"
        two = by_trip[str(s.trips["a2"])]
        assert two["employee"] == "'@SUM(1+1)" and two["cost_center"].startswith("'\t=cmd")
        assert by_trip[str(s.trips["a3"])]["trip_origin"] == "Rio-Sul"  # hífen no meio fica

        raw = (await s.client.get(export_url(format="json"))).json()
        assert any(item["employee"] == '=HYPERLINK("http://evil.example","clique")' for item in raw)
        await s.close()

    run(scenario())


@pytest.mark.parametrize("value,expected", [
    ("=1+1", "'=1+1"), ("+1", "'+1"), ("-1", "'-1"), ("@SUM(A1)", "'@SUM(A1)"),
    ("\t=1", "'\t=1"), ("\r=1", "'\r=1"), ("\n=1", "'\n=1"), (" =1+1", "' =1+1"),
    ("   ", "   "), ("", ""), (None, ""), ("Ana", "Ana"), ("A-B", "A-B"), ("R$ 10,00", "R$ 10,00"),
    ("120,50", "120,50"), (Decimal("1"), "1"),
])
def test_safe_csv_cell(value, expected):
    assert _safe_csv_cell(value) == expected


@pytest.mark.parametrize("query", [
    "start_date=2026-12-01&end_date=2026-11-01",
    "start_date=2026-11-01",
    "end_date=2026-11-30",
    "start_date=ontem&end_date=2026-11-30",
    "start_date=2026-11-01&end_date=2026-11-30&format=xml",
    "start_date=2026-11-01&end_date=2026-11-30&separator=%22",
    "start_date=2026-11-01&end_date=2026-11-30&separator=a",
    "start_date=2026-11-01&end_date=2026-11-30&separator=1",
    "start_date=2026-11-01&end_date=2026-11-30&separator=%0A",
    "start_date=2026-11-01&end_date=2026-11-30&separator=%3B%3B",
    "start_date=2026-11-01&end_date=2026-11-30&separator=%2C&decimal_separator=%2C",
    "start_date=2026-11-01&end_date=2026-11-30&decimal_separator=%3B",
    "start_date=2026-11-01&end_date=2026-11-30&payment_status=aprovada",
])
def test_accounting_export_rejects_invalid_parameters(query):
    async def scenario():
        s = await payments_scenario()
        assert (await s.client.get(f"/payments/accounting-export?{query}")).status_code == 422
        await s.close()

    run(scenario())


def test_accounting_export_is_restricted_and_isolated_by_tenant():
    async def scenario():
        s = await payments_scenario()
        for caller in (COLAB, COLAB2, SUPER_ADMIN):
            s.act_as(caller)
            assert (await s.client.get(export_url())).status_code == 403, caller.role
        s.act_as(FINANCEIRO_B)
        b_rows = csv_rows(await s.client.get(export_url()))
        assert [row["amount"] for row in b_rows] == ["999,00"]  # nada do tenant A aparece
        assert b_rows[0]["category"] == "Alimentação B"
        await s.close()

    run(scenario())


# ------------------------------------------------------------ 5. CNPJ do emitente (OCR)


async def ocr_case():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    ids = SimpleNamespace(tenant=uuid4(), owner=uuid4(), trip=uuid4(), category=uuid4(),
                          expense=uuid4(), receipt=uuid4())
    async with sessions.begin() as db:
        db.add(Tenant(id=ids.tenant, name="T", cnpj="11222333000181", status="ativo"))
        await db.flush()
        db.add_all([
            User(id=ids.owner, tenant_id=ids.tenant, name="Dono", email="dono@example.com",
                 hashed_password="hash", role=UserRole.colaborador),
            ExpenseCategory(id=ids.category, tenant_id=ids.tenant, name="Alimentação", active=True),
        ])
        await db.flush()
        db.add(ReimbursementPolicy(id=uuid4(), tenant_id=ids.tenant, nome="Política", versao=1,
                                   vigente_desde=date(2026, 1, 1), ativa=True))
        db.add(Trip(id=ids.trip, tenant_id=ids.tenant, user_id=ids.owner, origin_city="Brasília",
                    start_date=date(2026, 11, 1), status=TripStatus.aberta))
        await db.flush()
        db.add(Expense(id=ids.expense, tenant_id=ids.tenant, trip_id=ids.trip,
                       category_id=ids.category, amount=Decimal("50.00"),
                       expense_date=date(2026, 11, 2), status="registrada", has_receipt=True))
        await db.flush()
        db.add(Receipt(id=ids.receipt, tenant_id=ids.tenant, expense_id=ids.expense,
                       object_key=f"{ids.tenant}/receipts/nota.jpg"))
    return engine, sessions, ids


class FakeOcrCollection:
    async def record(self, **fields):
        return {
            "_id": "ref-1",
            "extraction": fields["extraction"],
            "minimum_confidence": str(fields["minimum_confidence"]),
            "requires_review": fields["requires_review"],
            "expense_snapshot": fields["expense_snapshot"],
        }


def ocr_result(ids, issuer_cnpj):
    return ReceiptOcrResult(
        tenant_id=ids.tenant, receipt_id=ids.receipt, object_key=f"{ids.tenant}/receipts/nota.jpg",
        ocr_text="texto", llm_response={"ok": True},
        extraction={"amount": "80.99", "category_id": ids.category, "expense_date": "2026-11-02",
                    "confidence": "0.95"},
        issuer_cnpj=issuer_cnpj,
    )


@pytest.mark.parametrize("read,stored", [
    ("11222333000181", "11222333000181"),
    ("11.222.333/0001-81", "11222333000181"),
    ("11222333000182", None),   # dígito verificador errado
    ("1122233300018", None),    # dígitos a menos
    ("112223330001811", None),  # dígitos a mais
    ("00000000000000", None),
    ("", None),
    (None, None),
])
def test_ocr_persists_the_issuer_cnpj_only_when_it_is_a_valid_cnpj(read, stored):
    async def scenario():
        engine, sessions, ids = await ocr_case()
        outcome = await persist_receipt_ocr(
            ocr_result(ids, read), minimum_confidence=Decimal("0.90"), sessions=sessions,
            collection=FakeOcrCollection(),
        )
        assert outcome == "persisted"  # CNPJ malformado nunca derruba a persistência do OCR
        async with sessions() as db:
            assert (await db.get(Expense, ids.expense)).issuer_cnpj == stored
        await engine.dispose()

    run(scenario())


def test_extracted_receipt_ocr_carries_the_issuer_cnpj_to_the_expense():
    async def scenario():
        engine, sessions, ids = await ocr_case()
        confidence = FieldConfidence(amount=0.95, expense_date=0.95, issuer_cnpj=0.95, category=0.95)

        def extraction(cnpj):
            return OcrExtractionResult(
                amount=80.99, expense_date=date(2026, 11, 2), issuer_cnpj=cnpj,
                suggested_category_id=str(ids.category), suggested_category_name="Alimentação",
                ocr_status="validado", overall_confidence=0.95, field_confidence=confidence,
                alerts=[], llm_model="teste", latency_ms=1, sanitized_ocr_text="texto",
                sanitized_raw_json={"ok": True},
            )

        outcome = await persist_extracted_receipt_ocr(
            extraction("11222333000181"), tenant_id=ids.tenant, receipt_id=ids.receipt,
            object_key=f"{ids.tenant}/receipts/nota.jpg", sessions=sessions,
            collection=FakeOcrCollection(),
        )
        assert outcome == "persisted"
        async with sessions() as db:
            assert (await db.get(Expense, ids.expense)).issuer_cnpj == "11222333000181"
        await engine.dispose()

        # leitura com dígitos fora do padrão (a validação do OCR só rebaixa a confiança)
        engine, sessions, ids = await ocr_case()
        outcome = await persist_extracted_receipt_ocr(
            extraction("123"), tenant_id=ids.tenant, receipt_id=ids.receipt,
            object_key=f"{ids.tenant}/receipts/nota.jpg", sessions=sessions,
            collection=FakeOcrCollection(),
        )
        assert outcome == "persisted"
        async with sessions() as db:
            assert (await db.get(Expense, ids.expense)).issuer_cnpj is None
        await engine.dispose()

    run(scenario())


def test_expense_issuer_cnpj_column_requires_14_digits():
    async def scenario():
        engine, sessions, ids = await ocr_case()
        async with sessions() as db:
            with pytest.raises(IntegrityError):
                await db.execute(update(Expense).where(Expense.id == ids.expense)
                                 .values(issuer_cnpj="123"))
        await engine.dispose()

    run(scenario())


# ------------------------------------------------------------ 6. contrato e modelo


def test_payment_batch_constraints_keep_settlement_fields_consistent():
    async def scenario():
        s = await payments_scenario(COLAB, trips={})
        invalid = [
            dict(status=PaymentStatus.paga),  # paga sem data, referência nem quem pagou
            dict(status=PaymentStatus.paga, paid_at=utc(2026, 12, 1), payment_reference="R"),
            dict(status=PaymentStatus.falhou),  # falhou sem motivo
            dict(status=PaymentStatus.em_lote, payment_reference="R"),
            dict(status=PaymentStatus.pendente),  # "pendente" não é situação de lote
        ]
        for values in invalid:
            async with s.sessions() as db:
                db.add(PaymentBatch(id=uuid4(), tenant_id=TENANT_A, created_by_user_id=FIN_ID, **values))
                with pytest.raises(IntegrityError):
                    await db.flush()
        await s.close()

    run(scenario())


def test_payment_routes_are_documented_in_openapi():
    async def scenario():
        s = await payments_scenario(COLAB, trips={})
        schema = (await s.client.get("/openapi.json")).json()
        expected = {
            ("/payments/batches", "post"), ("/payments/batches", "get"),
            ("/payments/batches/{batch_id}", "get"),
            ("/payments/batches/{batch_id}/paid", "post"),
            ("/payments/batches/{batch_id}/failed", "post"),
            ("/payments/trips", "get"), ("/payments/trips/{trip_id}", "get"),
            ("/payments/accounting-export", "get"),
        }
        for path, method in expected:
            operation = schema["paths"][path][method]
            assert operation["tags"] == ["Pagamentos e contabilidade"], (path, method)
            assert operation["summary"], (path, method)
        assert "Pagamentos e contabilidade" in {tag["name"] for tag in schema["tags"]}
        await s.close()

    run(scenario())
