"""Migration s1d06fa3b7e5: converte viagens legadas (encerrada + approval_status) para o fluxo real.

Roda no PostgreSQL migrado (RLS forçado em `trip`), dentro de uma transação que é desfeita no
fim. A conversão roda como `api_user`, que não tem BYPASSRLS: prova que ela passa pela política
de tenant em vez de depender de um papel privilegiado.
"""
import importlib.util
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.postgres.models import Tenant, Trip, TripStatus, User, UserRole
from app.infrastructure.settings import get_settings
from credly_test_support.rls_pin import pin_scope

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "alembic/versions/s1d06fa3b7e5_s7_convert_legacy_trip_approval.py"
)
CLOSED = datetime(2026, 10, 3, 18, tzinfo=timezone.utc)
DECIDED = datetime(2026, 10, 4, 9, tzinfo=timezone.utc)
REAL_SUBMITTED = datetime(2026, 10, 5, 8, tzinfo=timezone.utc)
REAL_DECIDED = datetime(2026, 10, 5, 20, tzinfo=timezone.utc)


def _load_migration():
    spec = importlib.util.spec_from_file_location("s1d06fa3b7e5_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _use_tenant(session: Session, tenant_id: UUID) -> None:
    session.execute(
        text("SELECT set_config('app.current_tenant', :tenant, true)"), {"tenant": str(tenant_id)}
    )


def _legacy_trip(tenant_id, user_id, **fields) -> Trip:
    defaults = dict(
        id=uuid4(), tenant_id=tenant_id, user_id=user_id, origin_city="Recife",
        start_date=date(2026, 10, 1), end_date=date(2026, 10, 3),
    )
    return Trip(**{**defaults, **fields})


def _connect():
    engine = create_engine(get_settings().sync_database_url)
    try:
        session = Session(engine)
        session.connection()
    except SQLAlchemyError:
        engine.dispose()
        pytest.skip("PostgreSQL indisponível")
    columns = session.execute(text(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = 'trip' AND column_name = 'decided_by_user_id'"
    )).all()
    if not columns:
        session.close()
        engine.dispose()
        pytest.skip("Banco sem as migrations aplicadas")
    return engine, session


def test_legacy_trips_are_converted_idempotently_under_rls():
    engine, session = _connect()
    try:
        tenants = [(uuid4(), f"{n}0000000000000") for n in (7, 8)]
        trips: dict[str, Trip] = {}
        for index, (tenant_id, cnpj) in enumerate(tenants):
            session.add(Tenant(id=tenant_id, name=f"Legado {index}", cnpj=cnpj, status="ativo"))
            session.flush()
            _use_tenant(session, tenant_id)
            user_id = uuid4()
            session.add(User(
                id=user_id, tenant_id=tenant_id, name="Colaborador", role=UserRole.colaborador,
                email=f"legado{index}@example.com", hashed_password="hash",
            ))
            session.flush()
            legacy = dict(status=TripStatus.encerrada, closed_at=CLOSED)
            for name, fields in {
                "pendente": dict(approval_status="pendente"),
                "aguardando": dict(approval_status="aguardando_aprovacao"),
                "aprovada": dict(approval_status="aprovada", approved_at=DECIDED),
                "rejeitada": dict(approval_status="rejeitada", approved_at=DECIDED),
                "sem_datas": dict(approval_status="aprovada", closed_at=None),
            }.items():
                trips[f"{name}-{index}"] = _legacy_trip(tenant_id, user_id, **{**legacy, **fields})
            trips[f"aberta-{index}"] = _legacy_trip(
                tenant_id, user_id, status=TripStatus.aberta, end_date=None,
            )
            trips[f"real-{index}"] = _legacy_trip(
                tenant_id, user_id, status=TripStatus.aprovada, approval_status="aprovada",
                closed_at=CLOSED, approved_at=DECIDED,
                submitted_at=REAL_SUBMITTED, decided_at=REAL_DECIDED,
            )
            session.add_all(trips[key] for key in trips if key.endswith(f"-{index}"))
            session.flush()

        migration = _load_migration()
        context = MigrationContext.configure(connection=session.connection())

        def run_migration() -> None:
            session.execute(text("SET LOCAL ROLE api_user"))
            pin_scope(session)  # escopo system, como o hook de checkout do Celery (v3c7e1a9d5b2)
            try:
                with Operations.context(context):
                    migration.upgrade()
            finally:
                session.execute(text("RESET ROLE"))

        def read() -> dict[str, tuple]:
            rows = {}
            for index, (tenant_id, _) in enumerate(tenants):
                _use_tenant(session, tenant_id)
                for key, trip in trips.items():
                    if key.endswith(f"-{index}"):
                        session.refresh(trip)
                        rows[key] = (
                            trip.status.value, trip.approval_status, trip.submitted_at,
                            trip.decided_at, trip.decided_by_user_id, trip.rejection_reason,
                        )
            return rows

        run_migration()
        after = read()
        run_migration()  # idempotente: a segunda passada não muda nada
        assert read() == after

        for index in range(len(tenants)):
            assert after[f"pendente-{index}"][:4] == ("aguardando_aprovacao", "aguardando_aprovacao", CLOSED, None)
            assert after[f"aguardando-{index}"][:4] == ("aguardando_aprovacao", "aguardando_aprovacao", CLOSED, None)
            assert after[f"aprovada-{index}"][:4] == ("aprovada", "aprovada", CLOSED, DECIDED)
            assert after[f"rejeitada-{index}"][:4] == ("rejeitada", "rejeitada", CLOSED, DECIDED)
            assert after[f"sem_datas-{index}"][:4] == ("aprovada", "aprovada", None, None)
            assert after[f"aberta-{index}"][0] == "aberta"
            assert after[f"real-{index}"][:4] == ("aprovada", "aprovada", REAL_SUBMITTED, REAL_DECIDED)
            assert all(after[key][4:] == (None, None) for key in after)  # sem autor nem motivo
    finally:
        session.rollback()
        session.close()
        engine.dispose()
