"""Backfill do SHA-256 dos comprovantes sob o RLS endurecido, contra o PostgreSQL real.

Os testes de ``test_receipt_hash_backfill.py`` rodam em SQLite (sem RLS). Aqui a rotina usa o engine
que o comando usa em produção (``create_rls_sync_engine``: papel ``api_user``, escopo ``system`` dos
jobs) e o dono do schema só semeia e confere. Prova três coisas: a lista de empresas continua
saindo da tabela ``tenant`` (agora sob RLS), cada lote só enxerga o tenant da vez e o resultado é o
mesmo do SQLite (o mais antigo guarda o hash, o repetido fica com alerta nas duas despesas).

Só roda com ``S503_REAL_DATABASES=1`` e o banco migrado (``CREDLY_APP_DATABASE_URL`` = ``api_user``).
"""
import os
import random
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import sessionmaker

from app.core.object_storage import ReceiptNotInStorage
from app.db.postgres.models import Expense, ExpenseCategory, Receipt, Tenant, Trip, TripStatus, User, UserRole
from app.db.session import create_rls_sync_engine
from app.domain.cnpj import is_valid_cnpj
from app.infrastructure.settings import get_settings
from app.modules.expenses import antifraud
from app.modules.expenses.receipt_hash_backfill import backfill_receipt_hashes
from test_receipt_hash_backfill import FakeStorage, digest

pytestmark = pytest.mark.skipif(
    os.getenv("S503_REAL_DATABASES") != "1", reason="Exige PostgreSQL real (S503_REAL_DATABASES=1)",
)

SAME_FILE = b"%PDF-1.4 mesmo arquivo nas duas empresas"
OTHER_FILE = b"%PDF-1.4 arquivo so da empresa A"
T0 = datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)


def random_cnpj() -> str:
    """CNPJ válido e único o bastante para o teste (a tabela ``tenant`` tem CNPJ único)."""
    while True:
        base = [random.randint(0, 9) for _ in range(12)]

        def digit(numbers, weights):
            remainder = sum(n * w for n, w in zip(numbers, weights)) % 11
            return 0 if remainder < 2 else 11 - remainder

        base.append(digit(base, (5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)))
        base.append(digit(base, (6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)))
        cnpj = "".join(map(str, base))
        if is_valid_cnpj(cnpj):
            return cnpj


class MissingKeysStorage(FakeStorage):
    """Outros tenants que já estejam no banco de teste aparecem como "objeto ausente", sem quebrar."""

    def inspect_receipt(self, tenant_id, object_key, timeout=30.0):
        if object_key not in self.contents:
            raise ReceiptNotInStorage("Nota não encontrada no armazenamento")
        return super().inspect_receipt(tenant_id, object_key, timeout)


@pytest.fixture
def owner():
    engine = create_engine(get_settings().sync_database_url)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


@pytest.fixture
def world(owner):
    """Empresa A: dois comprovantes com o mesmo arquivo e um diferente. Empresa B: o mesmo arquivo."""
    tenant_a, tenant_b = uuid4(), uuid4()
    storage = MissingKeysStorage()
    users, categories = {}, {}
    with owner() as session:
        for tenant, tag in ((tenant_a, "a"), (tenant_b, "b")):
            session.add(Tenant(id=tenant, name=f"Backfill {tag} {tenant}", cnpj=random_cnpj(),
                               plan="pro", status="ativo"))
        session.flush()
        for tenant, tag in ((tenant_a, "a"), (tenant_b, "b")):
            user = User(tenant_id=tenant, name=f"Pessoa {tag}", email=f"{uuid4()}@backfill.test",
                        hashed_password="hash", role=UserRole.colaborador)
            category = ExpenseCategory(tenant_id=tenant, name="Alimentação")
            session.add_all([user, category])
            session.flush()
            users[tenant], categories[tenant] = user.id, category.id
        session.commit()

    def add(tenant, data, age_days):
        with owner() as session:
            trip = Trip(tenant_id=tenant, user_id=users[tenant], origin_city="Cidade",
                        start_date=date(2026, 1, 5), status=TripStatus.aberta)
            session.add(trip)
            session.flush()
            expense = Expense(tenant_id=tenant, trip_id=trip.id, category_id=categories[tenant],
                              amount=Decimal("50.00"), expense_date=date(2026, 1, 5), has_receipt=True,
                              status="registrada", policy_status="conforme", policy_reasons=[])
            session.add(expense)
            session.flush()
            key = f"{tenant}/receipts/{uuid4()}.pdf"
            receipt = Receipt(tenant_id=tenant, expense_id=expense.id, object_key=key,
                              created_at=T0 - timedelta(days=age_days))
            session.add(receipt)
            session.commit()
            storage.contents[key] = data
            return SimpleNamespace(expense=expense.id, receipt=receipt.id)

    world = SimpleNamespace(
        a=tenant_a, b=tenant_b, storage=storage,
        old_a=add(tenant_a, SAME_FILE, age_days=10),
        new_a=add(tenant_a, SAME_FILE, age_days=2),
        other_a=add(tenant_a, OTHER_FILE, age_days=5),
        same_b=add(tenant_b, SAME_FILE, age_days=3),
    )
    yield world
    with owner() as session:
        for tenant in (tenant_a, tenant_b):
            for model in (Receipt, Expense, Trip, ExpenseCategory, User):
                session.execute(delete(model).where(model.tenant_id == tenant))
            session.execute(delete(Tenant).where(Tenant.id == tenant))
        session.commit()


def receipt_row(owner, receipt_id):
    with owner() as session:
        return session.get(Receipt, receipt_id)


def mine(report, world):
    wanted = {str(world.a), str(world.b)}
    return {item["tenant_id"]: item for item in report["empresas"] if item["tenant_id"] in wanted}


def test_the_job_engine_lists_the_tenants_even_though_tenant_is_under_rls(world):
    """Retenção, previsão e este backfill listam as empresas com ``select(Tenant.id)`` no engine dos jobs."""
    engine = create_rls_sync_engine(get_settings(), hide_parameters=True)
    try:
        with sessionmaker(bind=engine)() as session:
            seen = set(session.scalars(select(Tenant.id)))
    finally:
        engine.dispose()
    assert {world.a, world.b} <= seen


def test_dry_run_under_rls_lists_both_tenants_and_writes_nothing(world, owner):
    report = backfill_receipt_hashes(dry_run=True, storage=world.storage)

    found = mine(report, world)
    assert set(found) == {str(world.a), str(world.b)}
    assert (found[str(world.a)]["candidatos"], found[str(world.b)]["candidatos"]) == (3, 1)
    assert found[str(world.a)]["duplicados"] == 1
    for item in (world.old_a, world.new_a, world.other_a, world.same_b):
        assert receipt_row(owner, item.receipt).content_sha256 is None


def test_execute_under_rls_hashes_each_tenant_alone_and_flags_the_repeat_in_the_same_tenant(world, owner):
    report = backfill_receipt_hashes(dry_run=False, storage=world.storage)

    found = mine(report, world)
    assert found[str(world.a)]["gravados"] == 2 and found[str(world.a)]["duplicados"] == 1
    assert found[str(world.b)]["gravados"] == 1 and found[str(world.b)]["duplicados"] == 0

    assert receipt_row(owner, world.old_a.receipt).content_sha256 == digest(SAME_FILE)   # o mais antigo guarda o hash
    assert receipt_row(owner, world.new_a.receipt).content_sha256 is None                # o repetido não perde nada
    assert receipt_row(owner, world.other_a.receipt).content_sha256 == digest(OTHER_FILE)
    # O mesmo arquivo em OUTRA empresa não é repetição: cada tenant tem o seu índice único.
    assert receipt_row(owner, world.same_b.receipt).content_sha256 == digest(SAME_FILE)

    for item in (world.old_a, world.new_a):
        codes = [alert["code"] for alert in receipt_row(owner, item.receipt).risk_alerts]
        assert codes == [antifraud.ALERT_DUPLICATE_FILE]
    assert receipt_row(owner, world.same_b.receipt).risk_alerts in (None, [])
    assert receipt_row(owner, world.other_a.receipt).risk_alerts in (None, [])
    with owner() as session:  # nada foi apagado nem teve o status mexido
        assert session.scalar(select(Expense.status).where(Expense.id == world.new_a.expense)) == "registrada"


def test_second_execution_has_nothing_left_to_write(world, owner):
    backfill_receipt_hashes(dry_run=False, storage=world.storage)
    again = mine(backfill_receipt_hashes(dry_run=False, storage=world.storage), world)

    assert again[str(world.a)]["gravados"] == 0  # só o repetido segue pendente (sem hash, com alerta)
    assert again[str(world.a)]["candidatos"] == 1 and again[str(world.a)]["duplicados"] == 1
    assert str(world.b) not in again  # nada a fazer na B: sem candidatos
    alerts = receipt_row(owner, world.new_a.receipt).risk_alerts
    assert [alert["code"] for alert in alerts] == [antifraud.ALERT_DUPLICATE_FILE]


def test_the_tenant_filter_still_works_under_rls(world, owner):
    report = backfill_receipt_hashes(dry_run=False, storage=world.storage, tenant_id=world.b)

    assert set(mine(report, world)) == {str(world.b)}
    assert receipt_row(owner, world.same_b.receipt).content_sha256 == digest(SAME_FILE)
    assert receipt_row(owner, world.old_a.receipt).content_sha256 is None
