"""Tarefa periódica (Celery Beat) do expurgo por prazo.

Roda todo dia às 03:30 UTC. Com ``CREDLY_RETENTION_ENABLED`` falso (o padrão) a tarefa
termina na hora e nada é lido nem apagado. Com ``CREDLY_RETENTION_DRY_RUN`` verdadeiro
(também o padrão) só relata o que venceu, no log do worker.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable

from celery.schedules import crontab
from sqlalchemy.orm import Session, sessionmaker

from app.core.object_storage import S3ReceiptStorage
from app.db.session import create_rls_sync_engine
from app.infrastructure.settings import Settings, get_settings
from app.modules.ocr.worker import celery_app
from app.modules.retention.policy import RetentionPolicy
from app.modules.retention.service import RetentionReport, RetentionRunner
from app.modules.retention.stores import RetentionMongo, retention_mongo_for

TASK_NAME = "retention.purge_expired_data"


def configure_retention_beat_schedule() -> dict[str, Any]:
    """Registra o agendamento diário no Celery Beat (sem apagar o que outros módulos registraram)."""
    entry = {
        "purge-expired-personal-data-daily": {
            "task": TASK_NAME,
            "schedule": crontab(hour=3, minute=30),
            "options": {"expires": 3600},
        }
    }
    existing = dict(getattr(celery_app.conf, "beat_schedule", {}) or {})
    existing.update(entry)
    celery_app.conf.beat_schedule = existing
    return celery_app.conf.beat_schedule


def _storage(settings: Settings) -> S3ReceiptStorage:
    return S3ReceiptStorage(
        endpoint=settings.object_storage_endpoint,
        internal_endpoint=settings.object_storage_internal_endpoint,
        access_key=settings.object_storage_access_key,
        secret_key=settings.object_storage_secret_key.get_secret_value(),
        bucket=settings.object_storage_bucket,
        region=settings.object_storage_region,
        expires_in=settings.receipt_url_ttl_seconds,
        max_size_bytes=settings.receipt_max_size_bytes,
    )


@celery_app.task(name=TASK_NAME)
def purge_expired_data(
    dry_run: bool | None = None,
    settings: Settings | None = None,
    session_factory: Callable[[], Session] | None = None,
    storage: Any = None,
    mongo: RetentionMongo | None = None,
) -> dict[str, Any]:
    """Aplica a política de retenção. ``dry_run`` força o modo (None usa a configuração).

    Só ``dry_run`` é argumento de uso real; os demais existem para os testes.
    Devolve o relatório (contagens e ids, sem dado pessoal).
    """
    app_settings = settings or get_settings()
    policy = RetentionPolicy.from_settings(app_settings).with_dry_run(dry_run)
    if not policy.enabled:  # trava mestra: nada é lido, apagado ou anonimizado
        return RetentionReport(
            "desabilitada", policy.dry_run, datetime.now(timezone.utc).isoformat()
        ).as_dict()

    engine = None
    if session_factory is None:
        # Credencial restrita (api_user) com os hooks de RLS, como a API e o worker de OCR: o
        # expurgo roda tenant por tenant (app.current_tenant), nunca como dono do schema.
        engine = create_rls_sync_engine(app_settings, hide_parameters=True)
        session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        runner = RetentionRunner(
            policy,
            session_factory,
            storage or _storage(app_settings),
            mongo or retention_mongo_for(app_settings),
        )
        return runner.run().as_dict()
    finally:
        if engine is not None:
            engine.dispose()


configure_retention_beat_schedule()
