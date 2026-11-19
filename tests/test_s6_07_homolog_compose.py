from pathlib import Path

COMPOSE = Path(__file__).resolve().parents[1] / "docker-compose.homolog.yml"


def test_homolog_compose_runs_ocr_worker_and_forecast_beat() -> None:
    compose = COMPOSE.read_text(encoding="utf-8")

    assert "\n  worker:\n" in compose
    assert "app.modules.ocr.worker:celery_app" in compose
    assert "\n  beat:\n" in compose
    assert "app.modules.analytics.worker:celery_app" in compose
    # O worker baixa o comprovante pela rede interna, sem passar pelo domínio público.
    assert "CREDLY_OBJECT_STORAGE_INTERNAL_ENDPOINT: http://minio:9000" in compose


def test_homolog_migrate_step_runs_alembic_upgrade_head() -> None:
    compose = COMPOSE.read_text(encoding="utf-8")

    assert 'command: ["alembic", "upgrade", "head"]' in compose
