"""Jobs de OCR não se perdem em silêncio: falha registrada, varredura periódica e estado final."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import logging
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db.postgres.models import (
    Base,
    Expense,
    ExpenseCategory,
    Receipt,
    ReceiptOcrStatus,
    Tenant,
    Trip,
    TripStatus,
)
from app.infrastructure.settings import Settings
from app.modules.ocr import worker
from app.modules.ocr.worker import (
    celery_app,
    configure_ocr_beat_schedule,
    configure_ocr_worker,
    enqueue_receipt_ocr,
    get_enqueued_jobs,
    process_receipt_ocr,
    requeue_stalled_receipts,
    reset_ocr_worker_state,
)

TENANT_A = UUID("bc715849-43e7-4ffd-9a02-f1d886be6567")
TENANT_B = UUID("cc715849-43e7-4ffd-9a02-f1d886be6568")
USER_ID = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
SETTINGS = Settings(ocr_requeue_after_minutes=10, ocr_requeue_max_attempts=3, ocr_requeue_batch_size=50)


@pytest.fixture(autouse=True)
def _clean_worker_state(monkeypatch):
    reset_ocr_worker_state()
    monkeypatch.setattr(worker, "get_settings", lambda: SETTINGS)
    yield
    reset_ocr_worker_state()


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Db:
    def __init__(self, engine, session_factory):
        self.engine = engine
        self.session_factory = session_factory

    async def add_receipt(
        self,
        *,
        tenant_id: UUID = TENANT_A,
        status: ReceiptOcrStatus = ReceiptOcrStatus.pendente,
        age_minutes: float = 30,
        requeues: int = 0,
        ocr_updated_minutes_ago: float | None = None,
    ) -> UUID:
        created = NOW - timedelta(minutes=age_minutes)
        async with self.session_factory() as db:
            expense = Expense(
                id=uuid4(), tenant_id=tenant_id, trip_id=self.trips[tenant_id],
                category_id=self.categories[tenant_id], amount=Decimal("50.00"),
                expense_date=date(2026, 12, 1), status="registrada", has_receipt=True,
                policy_status="conforme", policy_reasons=[],
            )
            db.add(expense)
            await db.flush()
            receipt = Receipt(
                id=uuid4(), tenant_id=tenant_id, expense_id=expense.id,
                object_key=f"{tenant_id}/receipts/{uuid4()}.jpg", ocr_status=status,
                created_at=created,
            )
            db.add(receipt)
            await db.commit()
            receipt_id = receipt.id
        # Atribuições do ORM ao status zeram o controle; grava os campos de controle direto.
        async with self.session_factory() as db:
            await db.execute(
                update(Receipt).where(Receipt.id == receipt_id).values(
                    ocr_requeue_count=requeues,
                    ocr_updated_at=(
                        None if ocr_updated_minutes_ago is None else NOW - timedelta(minutes=ocr_updated_minutes_ago)
                    ),
                )
            )
            await db.commit()
        return receipt_id

    async def get(self, receipt_id: UUID) -> Receipt:
        async with self.session_factory() as db:
            return await db.scalar(select(Receipt).where(Receipt.id == receipt_id))


async def _db(tmp_path: Path) -> Db:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'requeue.db'}", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    db = Db(engine, session_factory)
    db.trips, db.categories = {}, {}
    async with session_factory() as session:
        for index, tenant_id in enumerate((TENANT_A, TENANT_B)):
            category_id = uuid4()
            trip = Trip(
                id=uuid4(), tenant_id=tenant_id, user_id=USER_ID, origin_city="São Paulo",
                start_date=date(2026, 12, 1), status=TripStatus.aberta,
            )
            session.add_all([
                Tenant(id=tenant_id, name=f"Empresa {index}", cnpj=f"1122233300018{index}", plan="pro", status="ativo"),
                ExpenseCategory(id=category_id, tenant_id=tenant_id, name="Alimentação", active=True),
                trip,
            ])
            db.trips[tenant_id], db.categories[tenant_id] = trip.id, category_id
        await session.commit()
    configure_ocr_worker(session_factory=session_factory)
    return db


def _sweep(db: Db, now: datetime = NOW) -> dict:
    return worker._run_async(worker._requeue_stalled(db.session_factory, SETTINGS, now))


# --- a varredura -------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_stalled_pendente_receipt_is_enqueued_again_and_the_attempt_is_counted(tmp_path):
    db = await _db(tmp_path)
    receipt_id = await db.add_receipt(status=ReceiptOcrStatus.pendente, age_minutes=30)

    with patch.object(process_receipt_ocr, "delay") as delay:
        summary = _sweep(db)

    delay.assert_called_once_with(str(receipt_id), str(TENANT_A))
    assert summary == {"found": 1, "requeued": 1, "failed": 0, "dispatch_failed": 0, "skipped": 0}
    receipt = await db.get(receipt_id)
    assert receipt.ocr_requeue_count == 1
    assert receipt.ocr_status == ReceiptOcrStatus.pendente
    assert receipt.ocr_updated_at is not None
    await db.engine.dispose()


@pytest.mark.anyio
async def test_receipt_stuck_in_processando_is_requeued_too(tmp_path):
    db = await _db(tmp_path)
    receipt_id = await db.add_receipt(status=ReceiptOcrStatus.processando, age_minutes=45, ocr_updated_minutes_ago=20)

    with patch.object(process_receipt_ocr, "delay") as delay:
        summary = _sweep(db)

    delay.assert_called_once_with(str(receipt_id), str(TENANT_A))
    assert summary["requeued"] == 1
    await db.engine.dispose()


@pytest.mark.anyio
async def test_receipts_that_are_recent_or_already_finished_are_left_alone(tmp_path):
    db = await _db(tmp_path)
    recent = await db.add_receipt(age_minutes=3)
    recently_touched = await db.add_receipt(age_minutes=60, ocr_updated_minutes_ago=2)
    done = await db.add_receipt(status=ReceiptOcrStatus.concluido, age_minutes=600)
    failed = await db.add_receipt(status=ReceiptOcrStatus.falhou, age_minutes=600)

    with patch.object(process_receipt_ocr, "delay") as delay:
        summary = _sweep(db)

    delay.assert_not_called()
    assert summary["found"] == 0
    assert (await db.get(recent)).ocr_requeue_count == 0
    assert (await db.get(recently_touched)).ocr_requeue_count == 0
    assert (await db.get(done)).ocr_status == ReceiptOcrStatus.concluido
    assert (await db.get(failed)).ocr_status == ReceiptOcrStatus.falhou
    await db.engine.dispose()


@pytest.mark.anyio
async def test_a_second_sweep_right_after_does_not_enqueue_the_same_receipt_again(tmp_path):
    db = await _db(tmp_path)
    receipt_id = await db.add_receipt(age_minutes=30)

    with patch.object(process_receipt_ocr, "delay") as delay:
        _sweep(db)
        _sweep(db, now=NOW + timedelta(minutes=2))

    assert delay.call_count == 1
    assert (await db.get(receipt_id)).ocr_requeue_count == 1
    await db.engine.dispose()


@pytest.mark.anyio
async def test_receipt_is_requeued_again_once_it_stays_stalled_for_another_interval(tmp_path):
    db = await _db(tmp_path)
    receipt_id = await db.add_receipt(age_minutes=30)

    with patch.object(process_receipt_ocr, "delay") as delay:
        _sweep(db)
        _sweep(db, now=NOW + timedelta(minutes=11))

    assert delay.call_count == 2
    assert (await db.get(receipt_id)).ocr_requeue_count == 2
    await db.engine.dispose()


@pytest.mark.anyio
async def test_after_the_attempt_limit_the_receipt_becomes_falhou_and_is_never_enqueued_again(tmp_path, caplog):
    db = await _db(tmp_path)
    receipt_id = await db.add_receipt(age_minutes=300, requeues=3, ocr_updated_minutes_ago=15)

    with caplog.at_level(logging.ERROR, logger=worker.logger.name), patch.object(process_receipt_ocr, "delay") as delay:
        summary = _sweep(db)
        again = _sweep(db, now=NOW + timedelta(hours=1))

    delay.assert_not_called()
    assert summary["failed"] == 1 and summary["requeued"] == 0
    assert again["found"] == 0
    assert (await db.get(receipt_id)).ocr_status == ReceiptOcrStatus.falhou
    assert str(receipt_id) in caplog.text
    await db.engine.dispose()


@pytest.mark.anyio
async def test_full_lifecycle_requeues_up_to_the_limit_then_fails(tmp_path):
    db = await _db(tmp_path)
    receipt_id = await db.add_receipt(age_minutes=30)

    with patch.object(process_receipt_ocr, "delay") as delay:
        for round_ in range(5):
            _sweep(db, now=NOW + timedelta(minutes=11 * round_))

    assert delay.call_count == SETTINGS.ocr_requeue_max_attempts
    assert (await db.get(receipt_id)).ocr_status == ReceiptOcrStatus.falhou
    await db.engine.dispose()


@pytest.mark.anyio
async def test_sweep_covers_every_tenant_and_respects_the_batch_size(tmp_path):
    db = await _db(tmp_path)
    a = await db.add_receipt(tenant_id=TENANT_A, age_minutes=100)
    b = await db.add_receipt(tenant_id=TENANT_B, age_minutes=90)
    await db.add_receipt(tenant_id=TENANT_A, age_minutes=80)

    small_batch = Settings(ocr_requeue_after_minutes=10, ocr_requeue_max_attempts=3, ocr_requeue_batch_size=2)
    with patch.object(process_receipt_ocr, "delay") as delay:
        summary = worker._run_async(worker._requeue_stalled(db.session_factory, small_batch, NOW))

    assert summary["found"] == 2  # as duas mais antigas, de tenants diferentes
    assert {call.args for call in delay.call_args_list} == {(str(a), str(TENANT_A)), (str(b), str(TENANT_B))}
    await db.engine.dispose()


@pytest.mark.anyio
async def test_broker_down_during_the_sweep_is_logged_and_the_attempt_still_counts(tmp_path, caplog):
    db = await _db(tmp_path)
    receipt_id = await db.add_receipt(age_minutes=30)

    with caplog.at_level(logging.ERROR, logger=worker.logger.name), patch.object(
        process_receipt_ocr, "delay", side_effect=ConnectionError("broker down")
    ):
        summary = _sweep(db)

    assert summary["dispatch_failed"] == 1 and summary["requeued"] == 0
    assert (await db.get(receipt_id)).ocr_requeue_count == 1
    assert "NOT enqueued" in caplog.text and str(receipt_id) in caplog.text
    await db.engine.dispose()


@pytest.mark.anyio
async def test_celery_task_runs_the_sweep_with_the_configured_session_factory(tmp_path):
    db = await _db(tmp_path)
    receipt_id = await db.add_receipt(age_minutes=60)

    with patch.object(worker, "datetime") as fake_datetime, patch.object(process_receipt_ocr, "delay") as delay:
        fake_datetime.now.return_value = NOW
        summary = requeue_stalled_receipts()

    assert summary["requeued"] == 1
    delay.assert_called_once_with(str(receipt_id), str(TENANT_A))
    await db.engine.dispose()


# --- falha ao enfileirar -----------------------------------------------------------------------


def test_enqueue_failure_is_logged_not_swallowed_and_the_receipt_stays_retryable(caplog):
    receipt_id = uuid4()

    with caplog.at_level(logging.ERROR, logger=worker.logger.name), patch.object(
        process_receipt_ocr, "delay", side_effect=ConnectionError("redis down")
    ) as delay:
        payload = enqueue_receipt_ocr(receipt_id, tenant_id=TENANT_A)
        enqueue_receipt_ocr(receipt_id, tenant_id=TENANT_A)  # não é descartado como duplicado

    assert payload["receipt_id"] == str(receipt_id)
    assert delay.call_count == 2
    assert "OCR job NOT enqueued" in caplog.text
    assert "ConnectionError" in caplog.text
    assert str(receipt_id) in caplog.text
    assert "redis down" not in caplog.text  # só o tipo do erro, sem a mensagem


def test_enqueue_success_still_dedupes_the_same_receipt():
    receipt_id = uuid4()

    with patch.object(process_receipt_ocr, "delay") as delay:
        enqueue_receipt_ocr(receipt_id, tenant_id=TENANT_A)
        enqueue_receipt_ocr(receipt_id, tenant_id=TENANT_A)

    assert delay.call_count == 1
    assert len(get_enqueued_jobs()) == 1


def test_redis_mirror_failure_is_logged(caplog):
    class BrokenRedis:
        def rpush(self, *args):
            raise ConnectionError("down")

    with caplog.at_level(logging.WARNING, logger=worker.logger.name), patch.object(process_receipt_ocr, "delay"):
        enqueue_receipt_ocr(uuid4(), tenant_id=TENANT_A, redis_client=BrokenRedis())

    assert "not mirrored" in caplog.text


# --- estado e agenda ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_receipt_back_to_pendente_starts_a_new_requeue_cycle(tmp_path):
    """Comprovante trocado volta a `pendente`: a contagem do job antigo não pode contaminar o novo."""
    db = await _db(tmp_path)
    receipt_id = await db.add_receipt(
        status=ReceiptOcrStatus.falhou, age_minutes=500, requeues=3, ocr_updated_minutes_ago=400
    )

    async with db.session_factory() as session:
        receipt = await session.scalar(select(Receipt).where(Receipt.id == receipt_id))
        receipt.ocr_status = ReceiptOcrStatus.pendente
        await session.commit()

    refreshed = await db.get(receipt_id)
    assert refreshed.ocr_requeue_count == 0
    assert refreshed.ocr_updated_at is None
    await db.engine.dispose()


@pytest.mark.anyio
async def test_processing_state_change_stamps_ocr_updated_at(tmp_path):
    db = await _db(tmp_path)
    receipt_id = await db.add_receipt(age_minutes=1)

    worker._run_async(worker._update_receipt_status(db.session_factory, receipt_id, ReceiptOcrStatus.processando))

    receipt = await db.get(receipt_id)
    assert receipt.ocr_status == ReceiptOcrStatus.processando
    assert receipt.ocr_updated_at is not None
    await db.engine.dispose()


def test_beat_runs_the_sweep_on_the_configured_interval():
    entry = celery_app.conf.beat_schedule["requeue-stalled-ocr-receipts"]

    assert entry["task"] == "ocr.requeue_stalled_receipts"
    assert entry["schedule"] == float(Settings().ocr_requeue_interval_seconds)
    assert entry["options"]["expires"] == entry["schedule"]
    assert "ocr.requeue_stalled_receipts" in celery_app.tasks


def test_beat_schedule_keeps_the_other_modules_entries():
    from app.modules.analytics import worker as analytics_worker  # noqa: F401  (registra a previsão diária)

    configure_ocr_beat_schedule(Settings(ocr_requeue_interval_seconds=60))

    schedule = celery_app.conf.beat_schedule
    assert schedule["requeue-stalled-ocr-receipts"]["schedule"] == 60.0
    assert "calculate-category-spend-forecasts-daily" in schedule
    configure_ocr_beat_schedule(Settings())


def test_sweep_settings_are_bounded():
    assert Settings().ocr_requeue_after_minutes >= 1
    with pytest.raises(ValueError):
        Settings(ocr_requeue_interval_seconds=5)
    with pytest.raises(ValueError):
        Settings(ocr_requeue_max_attempts=0)
