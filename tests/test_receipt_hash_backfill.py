"""Backfill do SHA-256 dos comprovantes antigos (pós-migração).

A coluna `receipt.content_sha256` nasceu nula: um arquivo novo com os mesmos bytes de um comprovante
antigo passava (201 em vez de 409). A rotina preenche o hash lendo o armazenamento, sem apagar nada, e
marca com alerta as despesas que já tinham o mesmo arquivo.
"""
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.core import object_storage
from app.core.object_storage import ReceiptContent
from app.db.postgres.models import (
    Base, Expense, ExpenseCategory, Receipt, Tenant, Trip, TripStatus, User, UserRole,
)
from app.modules.expenses import antifraud
from app.modules.expenses import receipt_hash_backfill as backfill
from app.modules.expenses.receipt_hash_backfill import (
    MAX_CONSECUTIVE_STORAGE_FAILURES,
    ReceiptHashBackfill,
)
from app.presentation.http.trips import _reject_duplicate_file

TENANT_A = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
TENANT_B = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
T0 = datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)

PDF_A = b"%PDF-1.4 comprovante A"
PDF_B = b"%PDF-1.4 comprovante B"
PDF_C = b"%PDF-1.4 comprovante C"


def digest(data: bytes) -> str:
    return sha256(data).hexdigest()


class FakeStorage:
    """Só lê (``inspect_receipt``): qualquer chamada de escrita ou remoção quebra o teste."""

    def __init__(self, contents: dict[str, bytes] | None = None) -> None:
        self.contents = contents or {}
        self.missing: set[str] = set()
        self.invalid: set[str] = set()
        self.down: set[str] = set()
        self.reads: list[str] = []
        self.before_return = None

    def inspect_receipt(self, tenant_id: UUID, object_key: str, timeout: float = 30.0) -> ReceiptContent:
        assert object_key.startswith(f"{tenant_id}/receipts/"), "leitura fora do prefixo do tenant"
        self.reads.append(object_key)
        if self.before_return is not None:
            self.before_return(object_key)
        if object_key in self.down:
            raise object_storage.ReceiptStorageError("Armazenamento indisponível (URLError) em GET")
        if object_key in self.missing:
            raise object_storage.ReceiptNotInStorage("Nota não encontrada no armazenamento")
        if object_key in self.invalid:
            raise object_storage.InvalidReceiptUpload("Conteúdo não bate com a extensão")
        data = self.contents[object_key]
        return ReceiptContent(data=data, mime_type="application/pdf", sha256=digest(data), size_bytes=len(data))

    def delete_receipt(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("o backfill nunca apaga objetos")

    def upload_receipt(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("o backfill nunca grava objetos")


@pytest.fixture
def db(tmp_path):
    url = f"sqlite:///{tmp_path / 'backfill.db'}"
    engine = create_engine(url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    yield factory, url
    engine.dispose()


class World:
    """Dois tenants; `add` cria viagem, despesa e comprovante antigo (sem hash)."""

    def __init__(self, factory, storage: FakeStorage) -> None:
        self.factory = factory
        self.storage = storage
        self.counter = 0
        with factory() as s:
            s.add_all([Tenant(id=TENANT_A, name="A", cnpj="11222333000181"),
                       Tenant(id=TENANT_B, name="B", cnpj="11444777000161")])
            s.flush()
            self.users, self.categories = {}, {}
            for tenant, tag in ((TENANT_A, "a"), (TENANT_B, "b")):
                user = User(tenant_id=tenant, name=f"Pessoa {tag}", email=f"{tag}@x.com",
                            hashed_password="hash", role=UserRole.colaborador)
                category = ExpenseCategory(tenant_id=tenant, name="Alimentação")
                s.add_all([user, category])
                s.flush()
                self.users[tenant], self.categories[tenant] = user.id, category.id
            s.commit()

    def add(self, tenant: UUID, data: bytes | None, *, age_days: int = 0, suffix: str = "pdf",
            status: str = "registrada", content_sha256: str | None = None, name: str | None = None):
        self.counter += 1
        with self.factory() as s:
            trip = Trip(tenant_id=tenant, user_id=self.users[tenant], origin_city=f"Cidade {self.counter}",
                        start_date=date(2026, 1, 5), end_date=date(2026, 1, 6), status=TripStatus.aprovada)
            s.add(trip)
            s.flush()
            expense = Expense(tenant_id=tenant, trip_id=trip.id, category_id=self.categories[tenant],
                              amount=Decimal("50.00"), expense_date=date(2026, 1, 5), has_receipt=True,
                              status=status, policy_status="conforme", policy_reasons=[])
            s.add(expense)
            s.flush()
            key = f"{tenant}/receipts/{name or uuid4()}.{suffix}"
            receipt = Receipt(tenant_id=tenant, expense_id=expense.id, object_key=key,
                              created_at=T0 - timedelta(days=age_days), content_sha256=content_sha256)
            s.add(receipt)
            s.commit()
            if data is not None:
                self.storage.contents[key] = data
            return expense.id, receipt.id, key

    def receipt(self, receipt_id):
        with self.factory() as s:
            return s.get(Receipt, receipt_id)

    def hashes(self, tenant: UUID) -> dict[UUID, str | None]:
        with self.factory() as s:
            return {r.id: r.content_sha256 for r in s.scalars(select(Receipt).where(Receipt.tenant_id == tenant))}


def runner(world, **kwargs):
    kwargs.setdefault("dry_run", False)
    return ReceiptHashBackfill(world.factory, world.storage, **kwargs)


@pytest.fixture
def world(db):
    return World(db[0], FakeStorage())


# ---------------------------------------------------------------------- preenchimento


def test_fills_the_hash_of_old_receipts_and_reports_only_counts_and_ids(world):
    _, a, _ = world.add(TENANT_A, PDF_A)
    _, b, _ = world.add(TENANT_A, PDF_B)
    _, other, _ = world.add(TENANT_B, PDF_C)

    report = runner(world).run().as_dict()

    assert world.receipt(a).content_sha256 == digest(PDF_A)
    assert world.receipt(b).content_sha256 == digest(PDF_B)
    assert world.receipt(other).content_sha256 == digest(PDF_C)
    assert (report["status"], report["candidatos"], report["gravados"], report["duplicados"]) == (
        "executada", 3, 3, 0)
    dumped = json.dumps(report)
    assert "Pessoa" not in dumped and "@x.com" not in dumped and PDF_A.decode() not in dumped


def test_dry_run_reads_and_reports_but_writes_nothing(world):
    _, a, _ = world.add(TENANT_A, PDF_A)
    _, b, _ = world.add(TENANT_A, PDF_A, age_days=1)  # mesmo arquivo: seria repetido
    _, c, _ = world.add(TENANT_A, PDF_B)

    report = runner(world, dry_run=True).run().as_dict()

    assert report["status"] == "simulacao" and report["dry_run"] is True
    assert (report["candidatos"], report["gravados"], report["duplicados"]) == (3, 2, 1)
    assert set(world.hashes(TENANT_A).values()) == {None}
    with world.factory() as s:
        assert all(r.risk_alerts == [] for r in s.scalars(select(Receipt)))


def test_is_idempotent_and_leaves_already_hashed_receipts_alone(world):
    world.add(TENANT_A, PDF_A)
    world.add(TENANT_A, PDF_B, content_sha256=digest(PDF_B))  # já preenchido pela API nova

    first = runner(world).run().as_dict()
    reads_after_first = len(world.storage.reads)
    second = runner(world).run().as_dict()

    assert first["candidatos"] == 1 and first["gravados"] == 1
    assert second["candidatos"] == 0 and second["gravados"] == 0
    assert len(world.storage.reads) == reads_after_first  # a segunda passada não lê nada


def test_is_resumable_in_slices_with_limit_and_batches(world):
    ids = [world.add(TENANT_A, f"%PDF-1.4 nota {n}".encode(), age_days=n)[1] for n in range(7)]

    first = runner(world, limit=3, batch_size=2).run()
    assert first.status == "interrompida" and "limite" in first.motivo_da_parada
    assert first.total("gravados") == 3
    assert sum(1 for value in world.hashes(TENANT_A).values() if value) == 3

    second = runner(world, limit=3, batch_size=2).run()
    assert second.status == "interrompida" and second.total("gravados") == 3

    third = runner(world, limit=3, batch_size=2).run()
    assert third.status == "executada" and third.total("gravados") == 1  # sobrou 1: acabou
    assert all(world.receipt(receipt_id).content_sha256 for receipt_id in ids)

    # exatamente no limite e sem sobra: termina sem pedir nova execução
    assert runner(world, limit=1).run().status == "executada"


def test_limit_that_exactly_covers_everything_is_not_reported_as_interrupted(world):
    world.add(TENANT_A, PDF_A)
    world.add(TENANT_A, PDF_B)
    report = runner(world, limit=2).run()
    assert report.status == "executada" and report.total("gravados") == 2


def test_only_the_requested_tenant_is_touched(world):
    _, a, _ = world.add(TENANT_A, PDF_A)
    _, b, _ = world.add(TENANT_B, PDF_B)

    runner(world, tenant_id=TENANT_B).run()

    assert world.receipt(a).content_sha256 is None
    assert world.receipt(b).content_sha256 == digest(PDF_B)


def test_tenants_are_processed_one_at_a_time_under_their_own_rls_context(world, monkeypatch):
    world.add(TENANT_A, PDF_A)
    world.add(TENANT_B, PDF_B)
    used: list[UUID] = []
    monkeypatch.setattr(backfill, "_use_tenant", lambda session, tenant: used.append(tenant))

    runner(world).run()

    assert TENANT_A in used and TENANT_B in used
    # a leitura de cada lote só traz comprovantes do tenant da vez
    assert all(key.startswith(f"{TENANT_A}/") or key.startswith(f"{TENANT_B}/") for key in world.storage.reads)


# ---------------------------------------------------------------------- duplicados


def test_old_duplicates_do_not_break_the_unique_constraint_and_flag_both_expenses(world):
    old_expense, old_receipt, _ = world.add(TENANT_A, PDF_A, age_days=10)
    new_expense, new_receipt, _ = world.add(TENANT_A, PDF_A, age_days=1)
    third_expense, third_receipt, _ = world.add(TENANT_A, PDF_A, age_days=0)
    other_tenant_expense, other_tenant_receipt, _ = world.add(TENANT_B, PDF_A)

    report = runner(world).run()  # não pode falhar no meio por causa da restrição única

    assert report.status == "executada"
    assert (report.total("gravados"), report.total("duplicados")) == (2, 2)
    owner = world.receipt(old_receipt)
    assert owner.content_sha256 == digest(PDF_A)  # o mais antigo guarda o hash
    for receipt_id in (new_receipt, third_receipt):
        assert world.receipt(receipt_id).content_sha256 is None  # os repetidos não podem guardar
    # o mesmo arquivo em OUTRA empresa não é duplicado
    assert world.receipt(other_tenant_receipt).content_sha256 == digest(PDF_A)
    assert world.receipt(other_tenant_receipt).risk_alerts == []

    def alert_of(receipt_id):
        alerts = [a for a in world.receipt(receipt_id).risk_alerts if a["code"] == antifraud.ALERT_DUPLICATE_FILE]
        return alerts[0] if alerts else None

    for receipt_id, matches in ((new_receipt, {old_expense}), (third_receipt, {old_expense})):
        alert = alert_of(receipt_id)
        assert alert["message"] == antifraud.DUPLICATE_FILE_MESSAGE
        assert {UUID(m["expense_id"]) for m in alert["details"]["matches"]} == matches
    owner_alert = alert_of(old_receipt)
    assert {UUID(m["expense_id"]) for m in owner_alert["details"]["matches"]} == {new_expense, third_expense}
    assert alert_of(other_tenant_receipt) is None
    assert set(report.as_dict()["empresas"][0]["ids_duplicados"]) == {str(new_receipt), str(third_receipt)}


def test_duplicate_nothing_is_deleted_or_refused_and_expense_status_is_untouched(world):
    old_expense, _, old_key = world.add(TENANT_A, PDF_A, age_days=5, status="aprovada")
    new_expense, _, new_key = world.add(TENANT_A, PDF_A, age_days=1, status="registrada")

    runner(world).run()  # FakeStorage levanta se alguém apagar ou gravar objeto

    with world.factory() as s:
        assert s.get(Expense, old_expense).status == "aprovada"
        assert s.get(Expense, new_expense).status == "registrada"
        assert s.scalar(select(Receipt).where(Receipt.object_key == new_key)) is not None
    assert {old_key, new_key} <= set(world.storage.reads)


def test_after_the_backfill_a_new_upload_of_the_same_bytes_is_refused(world):
    """A brecha original: sem hash nos antigos, o arquivo repetido passava com 201."""
    world.add(TENANT_A, PDF_A)
    world.add(TENANT_A, PDF_A, age_days=3)  # duplicado antigo: fica sem hash, mas o dono tem

    import asyncio

    async def attempt(sha):
        engine = create_async_engine(str(world.factory.kw["bind"].url).replace("sqlite:", "sqlite+aiosqlite:"))
        async with async_sessionmaker(engine)() as session:
            try:
                await _reject_duplicate_file(session, TENANT_A, sha)
            except HTTPException as error:
                return error.status_code, error.detail
            finally:
                await engine.dispose()
        return None

    assert asyncio.run(attempt(digest(PDF_A))) is None  # antes do backfill: passava (a brecha)
    runner(world).run()
    assert asyncio.run(attempt(digest(PDF_A))) == (409, "Comprovante duplicado")
    assert asyncio.run(attempt(digest(PDF_B))) is None  # outro arquivo continua livre


def test_a_second_pass_does_not_duplicate_the_alert(world):
    world.add(TENANT_A, PDF_A, age_days=5)
    _, repeated, _ = world.add(TENANT_A, PDF_A, age_days=1)

    runner(world).run()
    runner(world).run()  # o repetido segue sem hash e é relido; o alerta não dobra

    alerts = [a for a in world.receipt(repeated).risk_alerts if a["code"] == antifraud.ALERT_DUPLICATE_FILE]
    assert len(alerts) == 1 and len(alerts[0]["details"]["matches"]) == 1


def test_when_the_owner_expense_leaves_the_alert_goes_away_and_the_next_run_hashes_the_rest(db):
    import asyncio

    factory, url = db
    world = World(factory, FakeStorage())
    old_expense, old_receipt, _ = world.add(TENANT_A, PDF_A, age_days=5)
    _, repeated, _ = world.add(TENANT_A, PDF_A, age_days=1)
    runner(world).run()
    assert world.receipt(repeated).risk_alerts and world.receipt(repeated).content_sha256 is None

    async def drop_owner():
        engine = create_async_engine(url.replace("sqlite:", "sqlite+aiosqlite:"))
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            await antifraud.unflag_duplicates_of(session, TENANT_A, old_expense)
            await session.commit()
        await engine.dispose()

    asyncio.run(drop_owner())
    assert world.receipt(repeated).risk_alerts == []
    with factory() as s:  # a despesa dona saiu (excluída): o comprovante vai junto
        s.delete(s.get(Receipt, old_receipt))
        s.commit()

    report = runner(world).run()
    assert report.total("gravados") == 1
    assert world.receipt(repeated).content_sha256 == digest(PDF_A)


def test_duplicate_file_alert_is_a_duplicate_code_so_the_existing_cleanup_handles_it():
    assert antifraud.ALERT_DUPLICATE_FILE in antifraud.DUPLICATE_CODES
    assert antifraud.ALERT_DUPLICATE_FILE == "duplicidade_arquivo"


# ---------------------------------------------------------------------- o que não dá para hashear


def test_missing_invalid_and_oversize_objects_are_reported_and_left_untouched(world):
    _, missing, missing_key = world.add(TENANT_A, None)
    _, invalid, invalid_key = world.add(TENANT_A, PDF_A)
    _, fine, _ = world.add(TENANT_A, PDF_B)
    world.storage.missing.add(missing_key)
    world.storage.invalid.add(invalid_key)

    report = runner(world).run().as_dict()

    assert (report["gravados"], report["objeto_ausente"], report["conteudo_invalido"]) == (1, 1, 1)
    assert report["empresas"][0]["ids_objeto_ausente"] == [str(missing)]
    assert report["empresas"][0]["ids_conteudo_invalido"] == [str(invalid)]
    assert world.receipt(missing).content_sha256 is None and world.receipt(invalid).content_sha256 is None
    assert world.receipt(fine).content_sha256 == digest(PDF_B)
    assert world.receipt(missing) is not None and world.receipt(invalid) is not None  # nada foi apagado


def test_storage_outage_stops_the_run_and_a_later_run_resumes(world):
    keys = [world.add(TENANT_A, f"%PDF-1.4 n{n}".encode(), age_days=20 - n)[2] for n in range(8)]
    world.storage.down.update(keys[:MAX_CONSECUTIVE_STORAGE_FAILURES])

    first = runner(world, batch_size=3).run()

    assert first.status == "interrompida" and "indisponível" in first.motivo_da_parada
    assert first.total("falhas_armazenamento") == MAX_CONSECUTIVE_STORAGE_FAILURES
    assert not any(world.hashes(TENANT_A).values())

    world.storage.down.clear()
    second = runner(world, batch_size=3).run()
    assert second.status == "executada" and second.total("gravados") == 8


def test_isolated_storage_failures_do_not_stop_the_run(world):
    keys = [world.add(TENANT_A, f"%PDF-1.4 n{n}".encode(), age_days=10 - n)[2] for n in range(6)]
    world.storage.down.update({keys[1], keys[3]})

    report = runner(world).run()

    assert report.status == "executada"
    assert (report.total("gravados"), report.total("falhas_armazenamento")) == (4, 2)


# ---------------------------------------------------------------------- concorrência com a API


def test_receipt_replaced_during_the_run_is_not_overwritten(world):
    _, receipt_id, key = world.add(TENANT_A, PDF_A)

    def replace_note(object_key):
        with world.factory() as s:
            s.get(Receipt, receipt_id).object_key = f"{TENANT_A}/receipts/{uuid4()}.pdf"
            s.commit()

    world.storage.before_return = replace_note
    report = runner(world).run()

    assert report.total("gravados") == 0 and report.total("alterados_durante_a_execucao") == 1
    assert world.receipt(receipt_id).content_sha256 is None


def test_hash_taken_by_a_new_registration_in_the_meantime_becomes_a_duplicate_not_an_error(world):
    old_expense, old_receipt, _ = world.add(TENANT_A, PDF_A, age_days=9)
    new_expense, new_receipt, _ = world.add(TENANT_A, PDF_A, age_days=0, content_sha256=None)

    def api_registers_first(object_key):
        # a API gravou o hash no comprovante mais novo antes de o backfill chegar nele
        with world.factory() as s:
            receipt = s.get(Receipt, new_receipt)
            if receipt.content_sha256 is None:
                receipt.content_sha256 = digest(PDF_A)
                s.commit()

    world.storage.before_return = api_registers_first
    report = runner(world).run()  # a restrição única não pode derrubar a rotina

    assert report.status == "executada"
    assert world.receipt(new_receipt).content_sha256 == digest(PDF_A)
    assert world.receipt(old_receipt).content_sha256 is None  # o antigo ficou como repetido
    assert report.total("duplicados") == 1
    assert world.receipt(old_receipt).risk_alerts and world.receipt(new_receipt).risk_alerts


def test_unique_violation_on_write_falls_back_to_the_duplicate_path(world, monkeypatch):
    _, first, _ = world.add(TENANT_A, PDF_A, age_days=3)
    _, second, _ = world.add(TENANT_A, PDF_A, age_days=1)
    original = ReceiptHashBackfill._owner_of
    calls = {"n": 0}

    def blind_once(session, tenant_id, sha, exclude_id):
        calls["n"] += 1
        # na 2ª comparação o "dono" ainda não é visto (corrida): o INSERT bate na restrição única
        return None if calls["n"] == 2 else original(session, tenant_id, sha, exclude_id)

    monkeypatch.setattr(ReceiptHashBackfill, "_owner_of", staticmethod(blind_once))
    report = runner(world).run()

    assert report.status == "executada"
    assert world.receipt(first).content_sha256 == digest(PDF_A)
    assert world.receipt(second).content_sha256 is None
    assert report.total("duplicados") == 1


# ---------------------------------------------------------------------- armazenamento real e CLI


def test_s3_storage_inspect_reads_without_ever_deleting(monkeypatch):
    storage = object_storage.S3ReceiptStorage(
        endpoint="http://localhost:9000", internal_endpoint="http://minio:9000", access_key="k",
        secret_key="s" * 8, bucket="credly-receipts", region="us-east-1", expires_in=60, max_size_bytes=1024,
    )
    deletions: list[str] = []
    monkeypatch.setattr(storage, "delete_receipt", lambda *a, **k: deletions.append("x"))
    tenant = uuid4()
    key = f"{tenant}/receipts/{uuid4()}.pdf"

    monkeypatch.setattr(storage, "_internal_read", lambda object_key, timeout: PDF_A)
    content = storage.inspect_receipt(tenant, key)
    assert content.sha256 == digest(PDF_A) and content.mime_type == "application/pdf"

    monkeypatch.setattr(storage, "_internal_read", lambda object_key, timeout: b"nao e um pdf")
    with pytest.raises(object_storage.InvalidReceiptUpload):
        storage.inspect_receipt(tenant, key)

    monkeypatch.setattr(storage, "_internal_read", lambda object_key, timeout: PDF_A + b"x" * 2048)
    with pytest.raises(object_storage.InvalidReceiptUpload):
        storage.inspect_receipt(tenant, key)

    with pytest.raises(object_storage.InvalidReceiptUpload):  # chave de outro tenant
        storage.inspect_receipt(uuid4(), key)
    assert deletions == []  # `fetch_verified_receipt` apagaria nos três casos acima


def test_cli_defaults_to_dry_run_and_execute_writes(monkeypatch, capsys):
    calls = []

    def fake(**kwargs):
        calls.append(kwargs)
        return {"status": "simulacao" if kwargs["dry_run"] else "executada", "candidatos": 0}

    monkeypatch.setattr(backfill, "backfill_receipt_hashes", fake)

    assert backfill.main([]) == 0
    assert backfill.main(["--execute", "--batch-size", "10", "--limit", "5", "--tenant", str(TENANT_A)]) == 0
    assert backfill.main(["--dry-run"]) == 0

    assert [c["dry_run"] for c in calls] == [True, False, True]
    assert calls[1]["batch_size"] == 10 and calls[1]["limit"] == 5 and calls[1]["tenant_id"] == TENANT_A
    assert json.loads(capsys.readouterr().out.split("}\n", 1)[0] + "}")["status"] == "simulacao"


def test_cli_exit_code_tells_the_operator_when_the_run_was_interrupted(monkeypatch, capsys):
    monkeypatch.setattr(backfill, "backfill_receipt_hashes", lambda **kw: {"status": "interrompida"})
    assert backfill.main(["--execute"]) == 3
    with pytest.raises(SystemExit):
        backfill.main(["--limit", "0"])


def test_entry_point_function_runs_with_injected_factory_and_storage(world):
    _, receipt_id, _ = world.add(TENANT_A, PDF_A)

    report = backfill.backfill_receipt_hashes(
        dry_run=False, session_factory=world.factory, storage=world.storage,
    )

    assert report["gravados"] == 1 and world.receipt(receipt_id).content_sha256 == digest(PDF_A)


def test_celery_task_is_registered_without_a_schedule_and_defaults_to_dry_run(monkeypatch):
    from app.modules.expenses import receipt_hash_backfill_worker as worker
    from app.modules.ocr.worker import celery_app

    assert worker.TASK_NAME in celery_app.tasks  # carregada pelo `include` do worker
    assert not any(
        entry["task"] == worker.TASK_NAME for entry in (celery_app.conf.beat_schedule or {}).values()
    )
    seen = {}

    def fake(**kwargs):
        seen.update(kwargs)
        return {"status": "simulacao", "gravados": 0, "duplicados": 0, "objeto_ausente": 0,
                "conteudo_invalido": 0}

    monkeypatch.setattr(worker, "backfill_receipt_hashes", fake)
    worker.backfill_content_sha256()
    assert seen["dry_run"] is True and seen["limit"] is None and seen["tenant_id"] is None
    worker.backfill_content_sha256(dry_run=False, limit=10, tenant_id=str(TENANT_A))
    assert seen["dry_run"] is False and seen["limit"] == 10 and seen["tenant_id"] == TENANT_A
