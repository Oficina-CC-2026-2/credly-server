"""Observabilidade (logs JSON, /metrics, Sentry), filtro LGPD ligado e pipeline de CI."""
import asyncio
from contextlib import contextmanager
from io import StringIO
import json
import logging
from pathlib import Path
import sys
from uuid import UUID

from fastapi import Depends, FastAPI
import fakeredis
import httpx
from pydantic import SecretStr
import pytest

from app.domain.auth import AuthUser, AuthenticatedUser
from app.infrastructure import observability
from app.infrastructure.observability import (
    JsonLogFormatter,
    ObservabilityMiddleware,
    bind_identity,
    configure_structured_logging,
    init_sentry,
    record_ocr_result,
    scrub_sentry_value,
    set_metrics_redis,
)
from app.infrastructure.services.lgpd_logging import LGPDLogFilter
from app.infrastructure.settings import Settings
from app.infrastructure.tokens import TokenService
from app.main import create_app
from app.modules.ocr.worker import (
    _configure_celery_logger,
    _task_finished,
    _task_started,
)
from app.presentation.http.dependencies import get_current_user

ROOT = Path(__file__).resolve().parents[1]
TENANT_ID = UUID("bc715849-43e7-4ffd-9a02-f1d886be6567")
USER_ID = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
METRICS_TOKEN = "metricas-test-token-com-tamanho-seguro"
JWT_SECRET = "segredo-sintetico-so-para-testes-de-observabilidade"

CPF = "529.982.247-25"
EMAIL = "ana.silva@example.com"
PHONE = "+55 (11) 99999-8888"
TOKEN = "token-super-secreto-123"


async def _get(application: FastAPI, path: str, headers: dict[str, str] | None = None):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://testserver"
    ) as client:
        return await client.get(path, headers=headers)


@contextmanager
def _json_logger(name: str, component: str = "api"):
    """Captura o logger `name` formatado como JSON, como o handler de produção faz.

    Usa setLevel (e não atribuição direta) porque o logging guarda em cache se cada nível
    está habilitado.
    """
    output = StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(JsonLogFormatter(component))
    logger = logging.getLogger(name)
    original = (logger.handlers, logger.propagate, logger.level)
    logger.handlers, logger.propagate = [handler], False
    logger.setLevel(logging.INFO)
    try:
        yield output
    finally:
        logger.handlers, logger.propagate = original[0], original[1]
        logger.setLevel(original[2])


@pytest.fixture
def json_http_log():
    with _json_logger("credly.http") as output:
        yield output


@contextmanager
def production_like_logging(monkeypatch):
    """Logger raiz vazio e stdout próprio, como num contêiner; restaura tudo ao sair.

    Entra no corpo do teste, depois de o pytest instalar os handlers dele. Devolve o que o
    handler JSON da aplicação escreve no stdout.
    """
    root = logging.getLogger()
    output = StringIO()
    with monkeypatch.context() as patch:
        patch.setattr(root, "handlers", [])
        patch.setattr(root, "level", root.level)
        patch.setattr(sys, "stdout", output)
        patch.setattr(logging.getLogger("uvicorn.access"), "disabled", False)
        yield output


@pytest.fixture
def fake_redis():
    client = fakeredis.FakeRedis()
    set_metrics_redis(client)
    yield client
    set_metrics_redis(None)


def _authenticated_app() -> tuple[FastAPI, str]:
    application = create_app(Settings(jwt_secret=JWT_SECRET, _env_file=None))
    application.state.sessions = None  # ator sintético: sem conferência no banco

    @application.get("/probe/{item_id}")
    async def probe(item_id: str, user: AuthenticatedUser = Depends(get_current_user)):
        logging.getLogger("credly.probe").info("probe_called")
        return {"id": item_id}

    settings = Settings(jwt_secret=JWT_SECRET, _env_file=None)
    token = TokenService(JWT_SECRET, settings.jwt_issuer, settings.jwt_audience).create_access_token(
        AuthUser(id=USER_ID, tenant_id=TENANT_ID, role="admin", is_active=True, password_hash="x")
    )
    return application, token


# --- logs estruturados -------------------------------------------------------------


def test_api_logs_json_with_request_id_tenant_and_user_without_personal_data(json_http_log):
    application, token = _authenticated_app()
    supplied_request_id = "a13e80b2-1390-4a9f-aad4-c76b017836e7"

    response = asyncio.run(
        _get(
            application,
            "/probe/valor-secreto-no-path",
            {"Authorization": f"Bearer {token}", "X-Request-ID": supplied_request_id},
        )
    )

    payload = json.loads(json_http_log.getvalue().strip().splitlines()[-1])
    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == supplied_request_id
    assert payload["message"] == "request_completed"
    assert payload["component"] == "api"
    assert payload["request_id"] == supplied_request_id
    # O log final sai no middleware de fora; usuário e tenant chegam pelo scope da requisição.
    assert payload["tenant_id"] == str(TENANT_ID)
    assert payload["user_id"] == str(USER_ID)
    assert payload["route"] == "/probe/{item_id}"
    assert payload["status_code"] == 200
    assert "valor-secreto-no-path" not in json_http_log.getvalue()
    assert token not in json_http_log.getvalue()


def test_log_lines_inside_the_endpoint_carry_request_id_tenant_and_user() -> None:
    application, token = _authenticated_app()

    with _json_logger("credly.probe") as output:
        asyncio.run(_get(application, "/probe/1", {"Authorization": f"Bearer {token}"}))

    payload = json.loads(output.getvalue())
    assert payload["message"] == "probe_called"
    assert payload["tenant_id"] == str(TENANT_ID)
    assert payload["user_id"] == str(USER_ID)
    UUID(payload["request_id"])


def test_unauthenticated_request_logs_without_tenant_or_user(json_http_log):
    application, _ = _authenticated_app()

    response = asyncio.run(_get(application, "/probe/1"))

    payload = json.loads(json_http_log.getvalue().strip().splitlines()[-1])
    assert response.status_code == 401
    assert payload["status_code"] == 401
    assert payload["tenant_id"] is None
    assert payload["user_id"] is None


def test_invalid_request_id_is_replaced() -> None:
    application = FastAPI()

    @application.get("/ok")
    async def ok():
        return {"ok": True}

    application.add_middleware(ObservabilityMiddleware)
    response = asyncio.run(_get(application, "/ok", {"X-Request-ID": "email@example.com"}))

    assert response.headers["X-Request-ID"] != "email@example.com"
    UUID(response.headers["X-Request-ID"])


def test_json_formatter_masks_personal_data_in_message_extras_and_exception() -> None:
    formatter = JsonLogFormatter("api")
    try:
        raise ValueError(f"falhou para {EMAIL} com CPF {CPF}")
    except ValueError:
        record = logging.LogRecord(
            "credly.test", logging.ERROR, __file__, 1,
            "contato %s telefone %s", (EMAIL, PHONE), sys.exc_info(),
        )
    record.receipt_id = "r-1"
    record.cpf = CPF  # fora da lista de campos permitidos: nem aparece

    line = formatter.format(record)

    for private in (EMAIL, PHONE, CPF):
        assert private not in line
    assert json.loads(line)["receipt_id"] == "r-1"
    assert "cpf" not in json.loads(line)


# --- filtro LGPD ligado --------------------------------------------------------------


def test_api_initialization_enables_lgpd_filter_for_cpf_email_phone_and_token(monkeypatch) -> None:
    with production_like_logging(monkeypatch) as stdout:
        create_app(Settings(_env_file=None))
        logger = logging.getLogger("credly.lgpd.active")

        logger.warning(
            "cpf=%s email=%s telefone=%s Authorization: Bearer %s", CPF, EMAIL, PHONE, TOKEN
        )
        logger.warning("conta de %s, token=%s", EMAIL, TOKEN, extra={"token": TOKEN, "cpf": CPF})

    written = stdout.getvalue()
    lines = [json.loads(line) for line in written.splitlines()]
    assert len(lines) == 2  # as duas linhas saíram, em JSON; só os valores foram mascarados
    assert lines[0]["message"].startswith("cpf=[CPF_OCULTO] email=[EMAIL_OCULTO]")
    for private in (CPF, EMAIL, PHONE, TOKEN):
        assert private not in written


def test_api_initialization_does_not_touch_handlers_configured_by_someone_else(monkeypatch) -> None:
    """Handlers de teste (caplog) continuam vendo o registro original; só o JSON da app mascara."""
    root = logging.getLogger()
    foreign = logging.StreamHandler(StringIO())
    monkeypatch.setattr(root, "handlers", [foreign])
    monkeypatch.setattr(root, "level", root.level)

    configure_structured_logging("api")

    assert foreign.filters == []
    assert root.handlers == [foreign]


def test_lgpd_filter_leaves_the_original_record_untouched() -> None:
    """O mesmo LogRecord passa por todos os handlers: o filtro devolve uma cópia."""
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "CPF %s", (CPF,), None)

    returned = LGPDLogFilter().filter(record)

    assert CPF in record.getMessage()
    assert CPF not in returned.getMessage()


def test_lgpd_filter_masks_exception_traceback() -> None:
    try:
        raise ValueError(f"cliente {EMAIL} CPF {CPF}")
    except ValueError:
        record = logging.LogRecord("t", logging.ERROR, __file__, 1, "erro", (), sys.exc_info())

    sanitized = LGPDLogFilter().filter(record)
    rendered = logging.Formatter().format(sanitized)

    assert EMAIL not in rendered
    assert CPF not in rendered
    assert "ValueError" in rendered


def test_api_configuration_turns_off_uvicorn_access_log(monkeypatch) -> None:
    with production_like_logging(monkeypatch):
        configure_structured_logging("api")

        assert logging.getLogger("uvicorn.access").disabled is True


def test_worker_logger_is_json_and_applies_lgpd_filter() -> None:
    output = StringIO()
    handler = logging.StreamHandler(output)
    logger = logging.Logger("celery.worker.test")
    logger.addHandler(handler)
    _configure_celery_logger(logger)

    logger.warning(
        "CPF %s; email %s; telefone %s; token=abc123", CPF, "worker@example.com", PHONE
    )

    payload = json.loads(output.getvalue())
    assert payload["component"] == "worker"
    for private in (CPF, "worker@example.com", PHONE, "abc123"):
        assert private not in payload["message"]


def test_worker_task_logs_carry_task_id_and_tenant_then_reset() -> None:
    class Request:
        pass

    class Task:
        name = "ocr.process_receipt"
        request = Request()

    task = Task()
    formatter = JsonLogFormatter("worker")

    def line(message: str) -> dict:
        return json.loads(
            formatter.format(logging.LogRecord("t", logging.INFO, __file__, 1, message, (), None))
        )

    _task_started(sender=task, task_id="task-123", task=task, args=("receipt-1", str(TENANT_ID)))
    inside = line("processando")
    _task_finished(task=task)
    outside = line("fim")

    assert inside["request_id"] == "task-123"
    assert inside["tenant_id"] == str(TENANT_ID)
    assert inside["user_id"] is None
    assert outside["request_id"] is None
    assert outside["tenant_id"] is None


# --- métricas -------------------------------------------------------------------------


def test_metrics_are_disabled_without_token_and_protected_when_enabled(fake_redis) -> None:
    disabled = create_app(Settings(_env_file=None))
    assert asyncio.run(_get(disabled, "/metrics")).status_code == 404

    application = create_app(Settings(metrics_token=METRICS_TOKEN, _env_file=None))
    unauthorized = asyncio.run(_get(application, "/metrics"))
    wrong = asyncio.run(_get(application, "/metrics", {"Authorization": "Bearer errado"}))
    authorized = asyncio.run(
        _get(application, "/metrics", {"Authorization": f"Bearer {METRICS_TOKEN}"})
    )

    assert unauthorized.status_code == 401
    assert wrong.status_code == 401
    assert authorized.status_code == 200
    for family in (
        "credly_http_requests_total",
        "credly_http_request_duration_seconds",
        "credly_ocr_jobs_enqueued_total",
        "credly_ocr_queue_depth",
        "credly_ocr_results_total",
    ):
        assert family in authorized.text
    assert "/metrics" not in application.openapi()["paths"]


def test_blank_metrics_token_from_the_environment_keeps_metrics_disabled(monkeypatch) -> None:
    # docker-compose.homolog.yml repassa CREDLY_METRICS_TOKEN vazio quando ele não está no .env.
    monkeypatch.setenv("CREDLY_METRICS_TOKEN", "")
    monkeypatch.setenv("CREDLY_SENTRY_DSN", "")
    settings = Settings(_env_file=None)
    assert settings.metrics_token is None and settings.sentry_dsn is None

    application = create_app(settings)
    for headers in (None, {"Authorization": "Bearer "}, {"Authorization": "Bearer"}):
        assert asyncio.run(_get(application, "/metrics", headers)).status_code == 404


def test_weak_metrics_token_is_refused_at_startup() -> None:
    with pytest.raises(ValueError, match="CREDLY_METRICS_TOKEN"):
        Settings(metrics_token="curto", _env_file=None)


def test_metrics_rejects_non_ascii_authorization_without_error(fake_redis) -> None:
    application = create_app(Settings(metrics_token=METRICS_TOKEN, _env_file=None))

    response = asyncio.run(
        _get(application, "/metrics", {"Authorization": "Bearer métricas".encode("latin-1")})
    )

    assert response.status_code == 401


def test_http_metrics_use_the_route_template_not_the_raw_path(fake_redis) -> None:
    application = create_app(Settings(metrics_token=METRICS_TOKEN, _env_file=None))

    @application.get("/itens-obs/{item_id}")
    async def item(item_id: str):
        return {"id": item_id}

    asyncio.run(_get(application, "/itens-obs/identificador-unico-123"))
    asyncio.run(_get(application, "/rota-que-nao-existe-obs/abc"))
    body = asyncio.run(
        _get(application, "/metrics", {"Authorization": f"Bearer {METRICS_TOKEN}"})
    ).text

    assert 'route="/itens-obs/{item_id}"' in body
    assert 'route="unmatched"' in body
    assert "identificador-unico-123" not in body
    assert "rota-que-nao-existe-obs" not in body
    assert 'status="200"' in body and 'status="404"' in body


def test_ocr_queue_and_results_come_from_redis_shared_with_the_worker(fake_redis) -> None:
    application = create_app(Settings(metrics_token=METRICS_TOKEN, _env_file=None))
    fake_redis.rpush(observability.OCR_QUEUE_REDIS_KEY, "job-1", "job-2", "job-3")

    # O worker roda em outro processo e grava no Redis; a API só lê na coleta.
    record_ocr_result("concluido", "qr_code")
    record_ocr_result("concluido", "qr_code")
    record_ocr_result("falhou")

    body = asyncio.run(
        _get(application, "/metrics", {"Authorization": f"Bearer {METRICS_TOKEN}"})
    ).text

    assert "credly_ocr_queue_depth 3.0" in body
    assert 'credly_ocr_results_total{source="qr_code",status="concluido"} 2.0' in body
    assert 'credly_ocr_results_total{source="unknown",status="falhou"} 1.0' in body
    assert "credly_metrics_redis_up 1.0" in body


def test_metrics_keep_working_when_redis_is_down() -> None:
    class DownRedis:
        def __getattr__(self, name):
            def fail(*args, **kwargs):
                raise ConnectionError("redis fora do ar")

            return fail

    set_metrics_redis(DownRedis())
    try:
        application = create_app(Settings(metrics_token=METRICS_TOKEN, _env_file=None))
        record_ocr_result("concluido", "qr_code")  # não pode levantar nem travar o worker
        response = asyncio.run(
            _get(application, "/metrics", {"Authorization": f"Bearer {METRICS_TOKEN}"})
        )
    finally:
        set_metrics_redis(None)

    assert response.status_code == 200
    assert "credly_metrics_redis_up 0.0" in response.text
    assert "credly_http_requests_total" in response.text


# --- Sentry ---------------------------------------------------------------------------


def test_sentry_is_off_without_dsn_and_scrubs_personal_data(monkeypatch) -> None:
    import sentry_sdk

    captured: dict = {}
    monkeypatch.setattr(sentry_sdk, "init", lambda **kwargs: captured.update(kwargs))
    assert init_sentry(
        dsn=None, environment="test", release="test", traces_sample_rate=0
    ) is False
    assert init_sentry(
        dsn=SecretStr(""), environment="test", release="test", traces_sample_rate=0
    ) is False
    assert captured == {}

    assert init_sentry(
        dsn=SecretStr("https://public@example.invalid/1"),
        environment="test",
        release="test",
        traces_sample_rate=0,
    ) is True
    assert captured["send_default_pii"] is False
    assert captured["max_request_body_size"] == "never"
    assert captured["include_local_variables"] is False

    event = captured["before_send"](
        {
            "request": {
                "headers": {"authorization": "Bearer segredo", "cookie": "sid=abc"},
                "query_string": f"token={TOKEN}&email={EMAIL}",
            },
            "extra": {"email": EMAIL, "note": f"CPF {CPF}", "telefone": PHONE},
            "exception": {"values": [{"value": f"falha para {EMAIL}"}]},
        },
        {},
    )
    transaction = captured["before_send_transaction"](
        {"request": {"url": f"http://x/convite?token={TOKEN}"}}, {}
    )
    breadcrumb = captured["before_breadcrumb"]({"message": f"login de {EMAIL}"}, {})

    serialized = json.dumps([event, transaction, breadcrumb])
    for private in ("segredo", "sid=abc", TOKEN, EMAIL, CPF, PHONE):
        assert private not in serialized
    assert scrub_sentry_value({"telefone": PHONE}) == {"telefone": "[OCULTO]"}


# DSNs que o `sentry_sdk` recusa (BadDsn) ou que quebram o parse (porta inválida). O primeiro traz
# um "segredo" reconhecível para provar que o valor nunca chega ao log.
MALFORMED_SENTRY_DSNS = [
    "nao-e-um-dsn-SEGREDO123",
    "https://SEGREDO123@/1",
    "ftp://SEGREDO123@example.invalid/1",
    "https://SEGREDO123@example.invalid/abc",
    "https://SEGREDO123@example.invalid:99999999/1",
    "https://example.invalid/1",
]


@pytest.fixture
def sentry_spy(monkeypatch):
    """Registra se o SDK chegou a ser inicializado."""
    import sentry_sdk

    started: list[dict] = []
    monkeypatch.setattr(sentry_sdk, "init", lambda **kwargs: started.append(kwargs))
    return started


@pytest.fixture
def malformed_dsn_environment(monkeypatch):
    """CREDLY_SENTRY_DSN malformado no ambiente, como num .env errado; `get_settings` é cacheado."""
    from app.infrastructure.settings import get_settings

    get_settings.cache_clear()
    monkeypatch.setenv("CREDLY_SENTRY_DSN", MALFORMED_SENTRY_DSNS[0])
    yield MALFORMED_SENTRY_DSNS[0]
    get_settings.cache_clear()


@pytest.mark.parametrize("dsn", MALFORMED_SENTRY_DSNS)
def test_malformed_sentry_dsn_warns_without_the_value_and_leaves_sentry_off(
    dsn, sentry_spy, caplog
) -> None:
    import sentry_sdk

    with caplog.at_level(logging.WARNING, logger="credly.observability"):
        assert init_sentry(
            dsn=SecretStr(dsn), environment="test", release="test", traces_sample_rate=0
        ) is False

    assert sentry_spy == []
    assert not sentry_sdk.get_client().is_active()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "CREDLY_SENTRY_DSN" in warnings[0].getMessage()
    assert "SEGREDO123" not in caplog.text and dsn not in caplog.text
    assert warnings[0].exc_info is None  # a exceção do SDK pode repetir o DSN


def test_blank_sentry_dsn_stays_off_without_a_warning(sentry_spy, caplog) -> None:
    with caplog.at_level(logging.WARNING, logger="credly.observability"):
        for blank in (None, SecretStr(""), SecretStr("   ")):
            assert init_sentry(
                dsn=blank, environment="test", release="test", traces_sample_rate=0
            ) is False
    assert sentry_spy == [] and caplog.records == []


def test_api_starts_with_a_malformed_sentry_dsn(sentry_spy, caplog) -> None:
    with caplog.at_level(logging.WARNING, logger="credly.observability"):
        application = create_app(
            Settings(jwt_secret=JWT_SECRET, sentry_dsn=SecretStr(MALFORMED_SENTRY_DSNS[0]),
                     _env_file=None)
        )

    assert asyncio.run(_get(application, "/health")).status_code == 200
    assert sentry_spy == []
    assert "CREDLY_SENTRY_DSN" in caplog.text and "SEGREDO123" not in caplog.text


def test_worker_and_beat_start_with_a_malformed_sentry_dsn(
    malformed_dsn_environment, sentry_spy, caplog
) -> None:
    from celery.signals import beat_init, worker_process_init

    with caplog.at_level(logging.WARNING, logger="credly.observability"):
        worker_process_init.send(sender=None)  # cada processo filho do worker
        beat_init.send(sender=None)

    assert sentry_spy == []
    messages = [r.getMessage() for r in caplog.records if r.name == "credly.observability"]
    assert len(messages) == 2 and all("CREDLY_SENTRY_DSN" in message for message in messages)
    assert "SEGREDO123" not in caplog.text


def test_processes_boot_with_a_malformed_sentry_dsn_in_the_environment() -> None:
    """Processo de verdade, com a variável no ambiente: API, worker e beat sobem; sem Sentry."""
    import os
    import subprocess

    script = """
import sentry_sdk
from celery.signals import beat_init, worker_process_init
import app.main  # noqa: F401  (o que o uvicorn carrega: `app = create_app()` no import)
import app.modules.analytics.worker  # noqa: F401  (agenda do beat)
import app.modules.ocr.worker  # noqa: F401  (app Celery do worker e do beat)
worker_process_init.send(sender=None)
beat_init.send(sender=None)
assert not sentry_sdk.get_client().is_active()
print("SUBIU_SEM_SENTRY")
"""
    env = {**os.environ, "CREDLY_SENTRY_DSN": MALFORMED_SENTRY_DSNS[0], "CREDLY_ENVIRONMENT": "development"}
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
    )

    assert result.returncode == 0, result.stderr[-2000:]
    assert "SUBIU_SEM_SENTRY" in result.stdout
    assert result.stdout.count("CREDLY_SENTRY_DSN") == 3  # API, worker e beat
    assert "SEGREDO123" not in result.stdout + result.stderr


# --- pipeline de CI -------------------------------------------------------------------


def test_homolog_deploy_requires_tests_and_uses_immutable_images() -> None:
    workflow = (ROOT / ".github/workflows/homolog.yml").read_text(encoding="utf-8")

    assert "images:\n    needs: tests" in workflow
    assert "deploy:\n    needs: images" in workflow
    assert "uv run --no-sync pytest -q" in workflow
    assert "uv run --no-sync ruff check ." in workflow
    assert ":homolog" not in workflow
    assert "credly-server:sha-${{ github.sha }}" in workflow
    assert "credly-minio:sha-${{ github.sha }}" in workflow


def test_security_ci_runs_on_main_and_scans_dependencies_and_secrets() -> None:
    workflow = (ROOT / ".github/workflows/security_tests.yml").read_text(encoding="utf-8")

    assert "push:\n    branches:\n      - main" in workflow
    assert "pip-audit" in workflow
    assert "gitleaks" in workflow
    assert "S503_REAL_DATABASES" in workflow
