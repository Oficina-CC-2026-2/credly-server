"""Caminhos de serviço de ``trips.py`` que não exigem um servidor HTTP.

Os testes de contrato cobrem as rotas pelo ASGI. Estes exercitam as unidades de
orquestração com um banco roteirizado, inclusive commit, auditoria, notificação e
os estados intermediários que são difíceis de montar por uma única chamada HTTP.
"""

from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import BackgroundTasks, HTTPException, Response

from app.db.postgres.models import (
    Expense,
    ExpenseCategory,
    PolicyRule,
    PolicyRuleType,
    Receipt,
    ReceiptOcrStatus,
    ReimbursementPolicy,
    Trip,
    TripStatus,
    User,
    UserRole,
)
from app.domain.auth import AuthenticatedUser
from app.presentation.http import trips
from app.presentation.http.trip_schemas import (
    BatchApprovalRequest,
    ExpenseCreate,
    ExpenseOcrCorrectionInput,
    ExpenseUpdate,
    TripClose,
)

TENANT_ID = UUID("10000000-0000-0000-0000-000000000001")
OWNER_ID = UUID("20000000-0000-0000-0000-000000000001")
ADMIN_ID = UUID("20000000-0000-0000-0000-000000000002")
CATEGORY_ID = UUID("30000000-0000-0000-0000-000000000001")
NOW = datetime(2026, 12, 9, 15, tzinfo=timezone.utc)


class Rows:
    def __init__(self, values):
        self.values = values

    def all(self):
        return self.values


class OneRow:
    def __init__(self, value):
        self.value = value

    def one_or_none(self):
        return self.value

    def all(self):
        return self.value


class ScriptedDb:
    def __init__(self, *, scalars=(), scalar_rows=(), execute_rows=()):
        self.scalar_values = list(scalars)
        self.scalar_rows = list(scalar_rows)
        self.execute_rows = list(execute_rows)
        self.added = []
        self.deleted = []
        self.commits = 0
        self.rollbacks = 0

    async def scalar(self, _query):
        return self.scalar_values.pop(0)

    async def scalars(self, _query):
        return Rows(self.scalar_rows.pop(0))

    async def execute(self, _query):
        return OneRow(self.execute_rows.pop(0))

    def add(self, value):
        self.added.append(value)

    async def delete(self, value):
        self.deleted.append(value)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1

    async def flush(self):
        return None

    async def refresh(self, _value):
        return None

    async def get(self, _model, _key):
        return self.scalar_values.pop(0) if self.scalar_values else None


class Audit:
    def __init__(self):
        self.records = []

    async def record(self, **fields):
        self.records.append(fields)


class Notifier:
    async def trip_submitted(self, *_args, **_kwargs):
        return None

    async def trip_decided(self, *_args, **_kwargs):
        return None

    async def expense_decided(self, *_args, **_kwargs):
        return None


def user(*, admin=False):
    return AuthenticatedUser(
        id=ADMIN_ID if admin else OWNER_ID,
        tenant_id=TENANT_ID,
        role="admin" if admin else "colaborador",
    )


def trip(*, owner=OWNER_ID, status=TripStatus.aberta):
    return Trip(
        id=uuid4(),
        tenant_id=TENANT_ID,
        user_id=owner,
        origin_city="Brasília",
        start_date=date(2026, 12, 1),
        end_date=None,
        status=status,
        approval_status="pendente",
        created_at=NOW,
    )


def category():
    return ExpenseCategory(
        id=CATEGORY_ID, tenant_id=TENANT_ID, name="Alimentação", active=True
    )


def expense(parent: Trip, *, status="registrada", policy_status="conforme"):
    value = Expense(
        id=uuid4(),
        tenant_id=TENANT_ID,
        trip_id=parent.id,
        category_id=CATEGORY_ID,
        amount=Decimal("42.00"),
        expense_date=date(2026, 12, 2),
        status=status,
        has_receipt=False,
        policy_status=policy_status,
        policy_reasons=[],
        idempotency_key=uuid4(),
    )
    value.trip = parent
    value.receipt = None
    value.ocr_corrections = []
    return value


@pytest.mark.anyio
async def test_create_update_and_delete_expense_service_paths(monkeypatch):
    parent = trip()
    cat = category()
    operation_key = uuid4()
    create_db = ScriptedDb(scalars=[parent, None, cat])

    async def policy(**_kwargs):
        return "conforme", []

    async def no_view(*_args):
        return None

    monkeypatch.setattr(trips, "_evaluate_policy", policy)
    monkeypatch.setattr(trips, "_antifraud_view", no_view)
    response = Response()
    created = await trips.create_expense(
        parent.id,
        ExpenseCreate(
            category_id=CATEGORY_ID,
            amount="42.00",
            expense_date=date(2026, 12, 2),
            idempotency_key=operation_key,
        ),
        SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace())),
        response,
        user(),
        create_db,
    )
    assert created.idempotency_key == operation_key
    assert create_db.commits == 1

    current = create_db.added[0]
    current.trip = parent
    current.receipt = None
    current.ocr_corrections = []
    update_db = ScriptedDb(scalars=[current, cat])

    async def reload(_db, value):
        return value

    monkeypatch.setattr(trips, "_reload_expense", reload)
    updated = await trips.update_expense(
        current.id,
        ExpenseUpdate(amount="55.00", issuer_cnpj="11222333000181"),
        SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace())),
        user(),
        update_db,
    )
    assert updated.amount == Decimal("55.00")
    assert updated.issuer_cnpj == "11222333000181"
    assert update_db.commits == 1

    delete_db = ScriptedDb(scalars=[current])
    deleted = await trips.delete_expense(
        current.id,
        SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(receipt_storage=None))),
        user(),
        delete_db,
    )
    assert deleted.status_code == 204
    assert delete_db.deleted == [current]


@pytest.mark.anyio
async def test_close_and_reopen_trip_service_paths(monkeypatch):
    parent = trip()
    item = expense(parent)
    cat = category()
    close_db = ScriptedDb(scalars=[parent], scalar_rows=[[item], [cat]])

    async def no_snapshot(*_args):
        return None

    monkeypatch.setattr(trips, "_trip_snapshot", no_snapshot)
    closed = await trips.close_trip(
        parent.id,
        TripClose(end_date=date(2026, 12, 4)),
        user(),
        close_db,
        Notifier(),
        BackgroundTasks(),
    )
    assert closed.status == TripStatus.aguardando_aprovacao
    assert closed.summary.total == Decimal("42.00")

    parent.status = TripStatus.rejeitada
    approved_item = expense(parent, status="aprovada")
    rejected_item = expense(parent, status="rejeitada")
    reopen_db = ScriptedDb(scalars=[parent], scalar_rows=[[approved_item, rejected_item]])
    audit = Audit()

    async def response_for(_db, value):
        return value

    monkeypatch.setattr(trips, "_trip_response", response_for)
    reopened = await trips.reopen_trip(parent.id, user(), reopen_db, audit)
    assert reopened.status == TripStatus.aberta
    assert approved_item.status == "registrada"
    assert rejected_item.status == "rejeitada"
    assert audit.records[-1]["action"] == "reabertura"


@pytest.mark.anyio
async def test_ocr_correction_and_expense_decision_service_paths(monkeypatch):
    parent = trip(status=TripStatus.aberta)
    item = expense(parent, status="revisar")
    correction_db = ScriptedDb(scalars=[CATEGORY_ID], execute_rows=[(item, parent)])

    async def revalidate(_db, value):
        value.policy_status = "conforme"
        value.policy_reasons = []

    async def no_view(*_args):
        return None

    monkeypatch.setattr(trips, "revalidate_expense", revalidate)
    monkeypatch.setattr(trips, "_antifraud_view", no_view)
    corrected = await trips.correct_expense_ocr(
        item.id,
        ExpenseOcrCorrectionInput(
            amount="48.90",
            category_id=CATEGORY_ID,
            expense_date=date(2026, 12, 3),
            issuer_cnpj="11222333000181",
        ),
        user(),
        correction_db,
    )
    assert corrected.status.value == "revisao_aprovador"
    assert corrected.amount == Decimal("48.90")
    assert len(item.ocr_corrections) == 1

    parent.status = TripStatus.aguardando_aprovacao
    owner = User(
        id=OWNER_ID,
        tenant_id=TENANT_ID,
        name="Titular",
        email="titular@example.com",
        hashed_password="hash",
        role=UserRole.colaborador,
    )
    cat = category()
    decision_db = ScriptedDb(scalars=[owner, cat])
    audit = Audit()

    async def selected(*_args):
        return item

    async def reload(_db, value):
        return value

    monkeypatch.setattr(trips, "_expense_for_decision", selected)
    monkeypatch.setattr(trips, "_reload_expense", reload)
    decided = await trips._decide_expense(
        item.id,
        "aprovada",
        None,
        user(admin=True),
        decision_db,
        audit,
        Notifier(),
        BackgroundTasks(),
    )
    assert decided.status.value == "aprovada"
    assert audit.records[-1]["action"] == "aprovacao"


@pytest.mark.anyio
async def test_batch_approval_covers_every_skip_reason(monkeypatch):
    approvable = trip(status=TripStatus.aguardando_aprovacao)
    own = trip(owner=ADMIN_ID, status=TripStatus.aguardando_aprovacao)
    outside = trip(status=TripStatus.aberta)
    noncompliant = trip(status=TripStatus.aguardando_aprovacao)
    missing_id = uuid4()
    bad_expense = expense(noncompliant, policy_status="alerta")
    locked = [approvable, own, outside, noncompliant]
    database = ScriptedDb(scalar_rows=[locked])
    audit = Audit()

    async def grouped(_db, _tenant_id, trip_ids):
        return {value: ([bad_expense] if value == noncompliant.id else []) for value in trip_ids}

    async def no_snapshot(*_args):
        return None

    async def approver_name(*_args):
        return "Gestor"

    async def responses(_db, values):
        return [] if not values else [await trips._trip_response(_db, value) for value in values]

    async def simple_response(_db, value):
        return trips.TripResponse.model_validate(value)

    monkeypatch.setattr(trips, "_expenses_by_trip", grouped)
    monkeypatch.setattr(trips, "_trip_snapshot", no_snapshot)
    monkeypatch.setattr(trips, "_approver_name", approver_name)
    monkeypatch.setattr(trips, "_trip_response", simple_response)
    monkeypatch.setattr(trips, "_trip_responses", responses)
    result = await trips.approve_trips_batch(
        BatchApprovalRequest(
            trip_ids=[missing_id, own.id, outside.id, noncompliant.id, approvable.id]
        ),
        user(admin=True),
        database,
        audit,
        Notifier(),
        BackgroundTasks(),
    )
    assert approvable.status == TripStatus.aprovada
    assert {item.code for item in result.skipped} == {
        "nao_encontrada",
        "propria_viagem",
        "fora_da_fila",
        "nao_conforme",
    }
    assert audit.records[-1]["batch_id"]


@pytest.mark.anyio
async def test_listing_detail_ocr_and_notification_queries(monkeypatch):
    parent = trip()
    item = expense(parent)
    cat = category()

    async def responses(_db, values):
        return [trips.TripResponse.model_validate(value) for value in values]

    monkeypatch.setattr(trips, "_trip_responses", responses)
    listing_db = ScriptedDb(scalars=[1], scalar_rows=[[parent]])
    listing = await trips.list_trips(
        user(), listing_db, page=1, page_size=20, status_filter=None,
        from_date=None, to_date=None, user_id=None, limit=10, offset=0,
    )
    assert listing.total == 1 and listing.items[0].id == parent.id

    detail_db = ScriptedDb(scalars=[parent], scalar_rows=[[item], [cat]])
    detail = await trips.get_trip(parent.id, user(), detail_db)
    assert detail.total == Decimal("42.00")
    assert detail.totals_by_category[0].category_name == "Alimentação"

    ocr_db = ScriptedDb(scalars=[item])
    ocr = await trips.get_expense_ocr(
        item.id, user(), ocr_db, SimpleNamespace()
    )
    assert ocr.expense_id == item.id and ocr.ocr_status is None

    owner = User(
        id=OWNER_ID,
        tenant_id=TENANT_ID,
        name="Titular",
        email="titular@example.com",
        hashed_password="hash",
        role=UserRole.colaborador,
    )
    admin = User(
        id=ADMIN_ID,
        tenant_id=TENANT_ID,
        name="Gestor",
        email="gestor@example.com",
        hashed_password="hash",
        role=UserRole.admin,
    )
    snapshot_db = ScriptedDb(scalars=[owner], scalar_rows=[[item], [cat]])
    snapshot = await trips._trip_snapshot(snapshot_db, parent)
    assert snapshot is not None and snapshot.total == Decimal("42.00")
    approvers = await trips._tenant_approvers(
        ScriptedDb(scalar_rows=[[admin]]), TENANT_ID
    )
    assert approvers[0].name == "Gestor"
    assert await trips._approver_name(ScriptedDb(scalars=[admin]), user(admin=True)) == "Gestor"

    parent.decided_by_user_id = ADMIN_ID
    decider_db = ScriptedDb(execute_rows=[[(ADMIN_ID, "Gestor")]])
    deciders = await trips._deciders(decider_db, [parent])
    assert deciders[ADMIN_ID].name == "Gestor"


@pytest.mark.anyio
async def test_policy_evaluation_builds_all_inputs():
    policy = ReimbursementPolicy(
        id=uuid4(),
        tenant_id=TENANT_ID,
        nome="Política",
        versao=1,
        vigente_desde=date(2026, 1, 1),
        ativa=True,
    )
    rule = PolicyRule(
        id=uuid4(),
        policy_id=policy.id,
        category_id=CATEGORY_ID,
        tipo=PolicyRuleType.limite_por_despesa,
        valor=Decimal("100.00"),
        unidade="BRL",
    )
    policy.rules = [rule]
    parent = trip()
    other = expense(parent)
    other.category = category()
    database = ScriptedDb(scalars=[policy], scalar_rows=[[other]])
    status_value, reasons = await trips._evaluate_policy(
        tenant_id=TENANT_ID,
        trip_id=parent.id,
        category_id=CATEGORY_ID,
        category_name="Alimentação",
        amount=Decimal("120.00"),
        expense_date=date(2026, 12, 3),
        has_receipt=False,
        db=database,
        exclude_expense_id=other.id,
    )
    assert status_value == "alerta"
    assert any("limite" in reason.lower() for reason in reasons)


@pytest.mark.anyio
async def test_missing_trip_and_missing_snapshot_owner_are_handled(caplog):
    with pytest.raises(HTTPException) as error:
        await trips.get_trip(uuid4(), user(), ScriptedDb(scalars=[None]))
    assert error.value.status_code == 404

    assert await trips._trip_snapshot(ScriptedDb(scalars=[None]), trip()) is None
    assert "sem usuário dono" in caplog.text
