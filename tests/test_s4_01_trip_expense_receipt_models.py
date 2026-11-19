from pathlib import Path

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, Index, UniqueConstraint
from sqlalchemy.orm import configure_mappers

from app.db.postgres.models import (
    Expense,
    Receipt,
    ReceiptOcrStatus,
    Trip,
    TripStatus,
)


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "alembic/versions/k2a07f41c8d5_s4_01_trip_expense_receipt.py"
INTEGRITY_MIGRATION = (
    ROOT / "alembic/versions/l3b18c52d9e6_s4_01_enforce_tenant_relationships.py"
)


def _names(items: set[object], kind: type[object]) -> set[str | None]:
    return {item.name for item in items if isinstance(item, kind)}


def test_s4_01_models_have_required_columns_and_relationships() -> None:
    configure_mappers()

    assert {column.name for column in Trip.__table__.columns} >= {
        "id", "tenant_id", "user_id", "origin_city", "start_date", "end_date", "status"
    }
    assert {column.name for column in Expense.__table__.columns} >= {
        "id", "tenant_id", "trip_id", "category_id", "amount", "expense_date",
        "status", "policy_status", "policy_reasons",
    }
    assert {column.name for column in Receipt.__table__.columns} >= {
        "id", "tenant_id", "expense_id", "object_key", "ocr_status", "mongo_ref_id"
    }
    assert TripStatus.aberta.value == "aberta"
    assert TripStatus.encerrada.value == "encerrada"
    assert ReceiptOcrStatus.pendente.value == "pendente"
    assert "image_url" not in Receipt.__table__.c
    assert Receipt.__table__.c.object_key.nullable is False
    assert Expense.__table__.c.trip_id.references(Trip.__table__.c.id)
    assert Receipt.__table__.c.expense_id.references(Expense.__table__.c.id)


def test_s4_01_business_tables_have_tenant_first_indexes() -> None:
    for table in (Trip.__table__, Expense.__table__, Receipt.__table__):
        tenant_indexes = [
            item for item in table.indexes
            if isinstance(item, Index) and list(item.columns)[0].name == "tenant_id"
        ]
        assert tenant_indexes, f"{table.name} requires an index beginning with tenant_id"


def test_s4_01_constraints_preserve_dates_values_and_single_receipt() -> None:
    assert "chk_trip_end_not_before_start" in _names(Trip.__table__.constraints, CheckConstraint)
    assert "chk_trip_status_end_date" in _names(Trip.__table__.constraints, CheckConstraint)
    assert "chk_expense_amount_positive" in _names(Expense.__table__.constraints, CheckConstraint)
    assert "uq_receipt_tenant_expense" in _names(Receipt.__table__.constraints, UniqueConstraint)
    assert "uq_receipt_tenant_object_key" in _names(
        Receipt.__table__.constraints, UniqueConstraint
    )
    assert "chk_receipt_object_key_tenant_prefix" in _names(
        Receipt.__table__.constraints, CheckConstraint
    )
    assert len(
        [c for c in Expense.__table__.constraints if isinstance(c, ForeignKeyConstraint)]
    ) == 3


def test_s4_01_relations_are_tenant_aware_at_database_level() -> None:
    expected = {
        "fk_trip_tenant_user",
        "fk_expense_tenant_trip",
        "fk_expense_tenant_category",
        "fk_receipt_tenant_expense",
    }
    actual = set()
    for table in (Trip.__table__, Expense.__table__, Receipt.__table__):
        actual.update(_names(table.constraints, ForeignKeyConstraint))
    assert expected <= actual

    source = INTEGRITY_MIGRATION.read_text(encoding="utf-8")
    assert "IS DISTINCT FROM" in source
    assert "fk_trip_tenant_user" in source
    assert "fk_expense_tenant_trip" in source
    assert "fk_expense_tenant_category" in source
    assert "fk_receipt_tenant_expense" in source


def test_s4_01_migration_enables_and_forces_rls_on_all_three_tables() -> None:
    source = MIGRATION.read_text(encoding="utf-8")

    assert '"trip"' in source and '"receipt"' in source
    assert '"expense"' in source
    assert 'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY' in source
    assert 'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY' in source
    assert 'CREATE POLICY {table}_tenant_isolation' in source
    assert 'for table in ("trip", "expense", "receipt")' in source
    # Expense RLS already exists since the S3-12 migration and is intentionally retained.
    assert 'op.add_column(\n        "expense"' in source


def test_s4_01_seed_contains_one_trip_for_each_fictitious_tenant() -> None:
    source = (ROOT / "app/db/seed.py").read_text(encoding="utf-8")

    assert '40000000-0000-0000-0000-000000000001' in source
    assert '40000000-0000-0000-0000-000000000002' in source
    assert "TripStatus.aberta" in source
    # As viagens decididas ou enviadas usam o fluxo real; `encerrada` é só o formato legado.
    assert "TripStatus.aprovada" in source
    assert "TripStatus.aguardando_aprovacao" in source
    assert "TripStatus.encerrada" not in source
