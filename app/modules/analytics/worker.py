"""Job do Celery Beat para cálculo preditivo de gastos por categoria (Sprint 6)."""
from __future__ import annotations

from datetime import date
from typing import Any, Callable
from uuid import UUID

from celery.schedules import crontab
from sqlalchemy.orm import Session, sessionmaker

from app.db.session import create_rls_sync_engine
from app.infrastructure.settings import get_settings
from app.modules.analytics.service import compute_and_save_forecasts_sync
from app.modules.ocr.worker import celery_app

_custom_session_factory: Callable[[], Session] | None = None


def set_forecast_session_factory(factory: Callable[[], Session] | None) -> None:
    """Permite injetar uma session factory customizada em testes."""
    global _custom_session_factory
    _custom_session_factory = factory


def _get_sync_session_factory() -> Callable[[], Session]:
    if _custom_session_factory is not None:
        return _custom_session_factory
    # Credencial restrita (CREDLY_APP_DATABASE_URL) e hooks de RLS; o service troca o tenant a cada empresa.
    engine = create_rls_sync_engine(get_settings(), hide_parameters=True)
    return sessionmaker(bind=engine, expire_on_commit=False)


def configure_analytics_beat_schedule() -> dict[str, Any]:
    """Registra o agendamento periódico no Celery Beat."""
    schedule_entry = {
        "calculate-category-spend-forecasts-daily": {
            "task": "analytics.calculate_category_forecasts",
            "schedule": crontab(hour=2, minute=0),
            "options": {"expires": 3600},
        }
    }
    existing = dict(getattr(celery_app.conf, "beat_schedule", {}) or {})
    existing.update(schedule_entry)
    celery_app.conf.beat_schedule = existing
    return celery_app.conf.beat_schedule


@celery_app.task(name="analytics.calculate_category_forecasts")
def calculate_category_forecasts(
    tenant_id: str | UUID | None = None,
    reference_month: str | date | None = None,
    window_months: int = 6,
    horizon_months: int = 3,
    session_factory: Callable[[], Session] | None = None,
) -> dict[str, Any]:
    """Job do Celery Beat que calcula a previsão por categoria (média móvel ponderada) e salva no Postgres."""
    parsed_tenant_id = (
        UUID(str(tenant_id)) if tenant_id is not None else None
    )
    if isinstance(reference_month, str):
        parsed_ref_month = date.fromisoformat(reference_month)
    else:
        parsed_ref_month = reference_month

    factory = session_factory or _get_sync_session_factory()
    with factory() as session:
        saved = compute_and_save_forecasts_sync(
            session,
            tenant_id=parsed_tenant_id,
            reference_month=parsed_ref_month,
            window_months=window_months,
            horizon_months=horizon_months,
        )
        session.commit()
        return {
            "status": "completed",
            "method": "weighted_moving_average",
            "window_months": window_months,
            "horizon_months": horizon_months,
            "forecasts_saved": len(saved),
        }


configure_analytics_beat_schedule()
