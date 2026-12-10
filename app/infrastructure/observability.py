from __future__ import annotations

from contextvars import ContextVar, Token
from datetime import datetime, timezone
import hmac
import json
import logging
import re
import sys
from time import perf_counter
from typing import Any, Callable
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    REGISTRY,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
)
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from prometheus_client.registry import Collector
from pydantic import SecretStr
from redis import Redis

from app.infrastructure.services.lgpd_logging import (
    LGPDLogFilter,
    apply_lgpd_log_filter,
    sanitize_log_value,
)
from app.infrastructure.settings import get_settings

request_id_context: ContextVar[str | None] = ContextVar("request_id", default=None)
tenant_log_context: ContextVar[str | None] = ContextVar("log_tenant_id", default=None)
user_log_context: ContextVar[str | None] = ContextVar("log_user_id", default=None)

HTTP_REQUESTS = Counter(
    "credly_http_requests_total",
    "Total de requisições HTTP concluídas.",
    ("method", "route", "status"),
)
HTTP_REQUEST_DURATION = Histogram(
    "credly_http_request_duration_seconds",
    "Duração das requisições HTTP.",
    ("method", "route"),
)
OCR_JOBS_ENQUEUED = Counter(
    "credly_ocr_jobs_enqueued_total",
    "Total de trabalhos de OCR enviados para a fila por este processo da API.",
)

# A fila e os resultados do OCR vivem fora do processo da API: quem processa é o worker
# (outro contêiner). Por isso saem do Redis na hora da coleta, e não de contadores locais.
OCR_RESULTS_REDIS_KEY = "credly:metrics:ocr_results"
OCR_QUEUE_REDIS_KEY = "celery"  # fila padrão do Celery no broker Redis

_SAFE_EXTRA_FIELDS = {
    "attempt",
    "attempts",
    "duration_ms",
    "error_type",
    "method",
    "ocr_status",
    "receipt_id",
    "route",
    "source",
    "status_code",
    "task_id",
    "task_name",
}


class JsonLogFormatter(logging.Formatter):
    def __init__(self, component: str) -> None:
        super().__init__()
        self.component = component

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "component": self.component,
            "message": sanitize_log_value(record.getMessage()),
            "request_id": request_id_context.get(),
            "tenant_id": tenant_log_context.get(),
            "user_id": user_log_context.get(),
        }
        for field in _SAFE_EXTRA_FIELDS:
            if field in record.__dict__:
                payload[field] = sanitize_log_value(record.__dict__[field])
        if record.exc_info:
            payload["exception"] = sanitize_log_value(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


def configure_structured_logging(component: str, level: str = "INFO") -> None:
    """Logs em JSON com o filtro de dados pessoais ligado, na API e no worker.

    Como o ``logging.basicConfig``, não mexe num logger raiz que alguém já configurou: o
    pytest e o Celery instalam os handlers deles (o worker cobre os do Celery pelos sinais
    de logging). Em produção o raiz chega vazio, e o handler JSON abaixo passa a ser o único.
    Os handlers do Uvicorn e do Celery recebem sempre o JSON e o filtro.
    """
    root = logging.getLogger()
    managed: list[logging.Handler] = []
    if not root.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonLogFormatter(component))
        root.addHandler(handler)
        root.setLevel(level)
        managed.append(handler)
        # Avisos do Python (DeprecationWarning etc.) saem pelo logger `py.warnings`, em JSON, e não
        # como texto solto no stderr.
        logging.captureWarnings(True)

    for logger_name in ("uvicorn", "uvicorn.error", "celery"):
        for handler in logging.getLogger(logger_name).handlers:
            handler.setFormatter(JsonLogFormatter(component))

    apply_lgpd_log_filter(managed)

    if component == "api":
        # O access log do Uvicorn grava o IP do cliente e o path com query string. O log
        # "request_completed" cobre a mesma informação com a rota, sem dado pessoal.
        logging.getLogger("uvicorn.access").disabled = True


def route_celery_console_output_to_logging() -> None:
    """Passa para o log JSON o que o Celery imprime direto no console.

    O banner some com `celery --quiet` (opção do comando, está nos compose). Já as mensagens de
    parada ("worker: Warm shutdown (MainProcess)", "Hitting Ctrl+C again...") saem por
    `celery.apps.worker.safe_say`, que escreve em `sys.__stderr__` e ignora o logging: sem isto,
    todo `docker stop` deixa uma linha de texto no meio do JSON.
    """
    try:
        from celery.apps import worker as celery_worker
    except ImportError:  # pragma: no cover - o celery é dependência do projeto
        return
    console_logger = logging.getLogger("celery.worker")

    def say(msg: object, *_: Any, **__: Any) -> None:
        console_logger.info("%s", sanitize_log_value(str(msg).strip()))

    celery_worker.safe_say = say


_STATE_USER_KEY = "observability_user_id"
_STATE_TENANT_KEY = "observability_tenant_id"


def bind_identity(
    user_id: object | None, tenant_id: object | None, scope: dict[str, Any] | None = None,
) -> None:
    """Associa usuário e tenant (só ids, sem dado pessoal) aos logs da requisição.

    O ``SecurityHeadersMiddleware`` roda o endpoint numa task filha, e o que ela grava
    nas ``ContextVar`` não chega ao middleware de fora. Por isso os ids também vão para o
    ``scope["state"]``, que é o mesmo dicionário em toda a requisição, e o log final de
    ``request_completed`` lê de lá.
    """
    user = str(user_id) if user_id is not None else None
    tenant = str(tenant_id) if tenant_id is not None else None
    user_log_context.set(user)
    tenant_log_context.set(tenant)
    if scope is not None:
        state = scope.setdefault("state", {})
        state[_STATE_USER_KEY] = user
        state[_STATE_TENANT_KEY] = tenant


def bind_task_context(
    *, task_id: str | None, tenant_id: object | None,
) -> tuple[Token[str | None], Token[str | None], Token[str | None]]:
    return (
        request_id_context.set(task_id or f"worker-{uuid4()}"),
        tenant_log_context.set(str(tenant_id) if tenant_id is not None else None),
        user_log_context.set(None),
    )


def reset_context(tokens: tuple[Token[str | None], Token[str | None], Token[str | None]]) -> None:
    request_id_context.reset(tokens[0])
    tenant_log_context.reset(tokens[1])
    user_log_context.reset(tokens[2])


def record_ocr_enqueued() -> None:
    OCR_JOBS_ENQUEUED.inc()


_redis_clients: dict[str, Redis] = {}
_redis_override: Any = None


def set_metrics_redis(client: Any) -> None:
    """Troca o Redis das métricas de fila e OCR (testes); ``None`` volta ao Redis das settings."""
    global _redis_override
    _redis_override = client


def _metrics_redis(url: SecretStr | None = None) -> Any:
    if _redis_override is not None:
        return _redis_override
    raw_url = (url or get_settings().redis_url).get_secret_value()
    if raw_url not in _redis_clients:
        _redis_clients[raw_url] = Redis.from_url(
            raw_url, socket_connect_timeout=0.5, socket_timeout=0.5,
        )
    return _redis_clients[raw_url]


def record_ocr_result(status: str, source: str = "unknown") -> None:
    """Soma um resultado final do OCR no Redis, onde a API o lê na coleta de ``/metrics``."""
    try:
        _metrics_redis().hincrby(OCR_RESULTS_REDIS_KEY, f"{status}|{source}", 1)
    except Exception:  # métrica nunca derruba o processamento do comprovante
        logging.getLogger("credly.metrics").debug("ocr_result_not_recorded", exc_info=True)


class RedisBackedCollector(Collector):
    """Profundidade da fila e resultados do OCR, somando todos os workers."""

    def __init__(self, redis_url: SecretStr | None) -> None:
        self.redis_url = redis_url

    def collect(self):
        depth = GaugeMetricFamily(
            "credly_ocr_queue_depth", "Trabalhos de OCR aguardando na fila do Celery.",
        )
        results = CounterMetricFamily(
            "credly_ocr_results_total",
            "Resultados finais do pipeline de OCR, somados por todos os workers.",
            labels=("status", "source"),
        )
        redis_up = GaugeMetricFamily(
            "credly_metrics_redis_up", "1 quando o Redis respondeu à coleta de fila e OCR.",
        )
        try:
            client = _metrics_redis(self.redis_url)
            depth.add_metric([], client.llen(OCR_QUEUE_REDIS_KEY))
            for field, count in client.hgetall(OCR_RESULTS_REDIS_KEY).items():
                status, _, source = (
                    field.decode() if isinstance(field, bytes) else str(field)
                ).partition("|")
                results.add_metric([status, source or "unknown"], int(count))
            redis_up.add_metric([], 1)
        except Exception:
            redis_up.add_metric([], 0)
        yield depth
        yield results
        yield redis_up


_KNOWN_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})


def _request_id(value: str | None) -> str:
    if value:
        try:
            return str(UUID(value))
        except ValueError:
            pass
    return str(uuid4())


class ObservabilityMiddleware:
    def __init__(self, app: Callable[..., Any]) -> None:
        self.app = app
        self.logger = logging.getLogger("credly.http")

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        incoming_id = headers.get(b"x-request-id", b"").decode("ascii", errors="ignore")
        request_id = _request_id(incoming_id)
        context_tokens = (
            request_id_context.set(request_id),
            tenant_log_context.set(None),
            user_log_context.set(None),
        )
        status_code = 500
        started = perf_counter()

        async def send_with_request_id(message: dict[str, Any]) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                message.setdefault("headers", []).append((b"x-request-id", request_id.encode("ascii")))
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        except Exception:
            self.logger.exception("request_failed")
            raise
        finally:
            duration = perf_counter() - started
            state = scope.get("state") or {}
            if state.get(_STATE_USER_KEY):
                user_log_context.set(state[_STATE_USER_KEY])
            if state.get(_STATE_TENANT_KEY):
                tenant_log_context.set(state[_STATE_TENANT_KEY])
            route = getattr(scope.get("route"), "path", "unmatched")
            method = str(scope.get("method", "")).upper()
            method = method if method in _KNOWN_METHODS else "OTHER"
            if route != "/metrics":
                HTTP_REQUESTS.labels(method=method, route=route, status=str(status_code)).inc()
                HTTP_REQUEST_DURATION.labels(method=method, route=route).observe(duration)
            self.logger.info(
                "request_completed",
                extra={
                    "method": method,
                    "route": route,
                    "status_code": status_code,
                    "duration_ms": round(duration * 1000, 3),
                },
            )
            reset_context(context_tokens)


def install_metrics_endpoint(
    application: FastAPI, token: SecretStr | None, redis_url: SecretStr | None = None,
) -> None:
    """Expõe ``GET /metrics`` só com ``Authorization: Bearer <token>``; sem token, some (404).

    É uma função síncrona de propósito: a coleta consulta o Redis, e o FastAPI a roda
    fora do loop de eventos.
    """

    @application.get("/metrics", include_in_schema=False)
    def metrics(request: Request) -> Response:
        if token is None:
            raise HTTPException(status_code=404, detail="Not Found")
        expected = f"Bearer {token.get_secret_value()}".encode()
        supplied = request.headers.get("authorization", "").encode("utf-8", errors="replace")
        if not hmac.compare_digest(supplied, expected):
            raise HTTPException(
                status_code=401,
                detail="Não autenticado",
                headers={"WWW-Authenticate": "Bearer"},
            )
        redis_registry = CollectorRegistry()
        redis_registry.register(RedisBackedCollector(redis_url))
        return Response(
            content=generate_latest(REGISTRY) + generate_latest(redis_registry),
            media_type=CONTENT_TYPE_LATEST,
        )


_SENSITIVE_SENTRY_KEYS = re.compile(
    r"cpf|email|e-mail|phone|telefone|celular|token|authorization|cookie|password|senha|body",
    re.IGNORECASE,
)


def scrub_sentry_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: "[OCULTO]" if _SENSITIVE_SENTRY_KEYS.search(str(key)) else scrub_sentry_value(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [scrub_sentry_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(scrub_sentry_value(item) for item in value)
    return sanitize_log_value(value)


def init_sentry(
    *, dsn: SecretStr | None, environment: str, release: str, traces_sample_rate: float,
) -> bool:
    """Liga o Sentry só com DSN válido; sem ele (ou malformado) nada é enviado.

    Dados pessoais saem antes do envio. DSN vazio é "desligado", sem aviso. DSN malformado
    (`BadDsn` do SDK) não pode derrubar a API, o worker nem o beat: o serviço sobe sem Sentry e
    registra um aviso que cita só o nome da variável, nunca o valor (o DSN carrega a chave do
    projeto) nem a mensagem da exceção do SDK (que pode repeti-lo).
    """
    value = dsn.get_secret_value().strip() if dsn is not None else ""
    if not value:
        return False

    import sentry_sdk
    from sentry_sdk.utils import BadDsn, Dsn

    try:
        Dsn(value)  # valida antes de tocar no SDK: um DSN inválido não deixa cliente pela metade
    except (BadDsn, ValueError):  # ValueError: porta fora da faixa ou não numérica
        logging.getLogger("credly.observability").warning(
            "CREDLY_SENTRY_DSN é inválido (esperado https://<chave>@<host>/<projeto>): "
            "o Sentry fica desligado e o serviço segue sem ele."
        )
        return False

    sentry_sdk.init(
        dsn=value,
        environment=environment,
        release=release,
        traces_sample_rate=traces_sample_rate,
        send_default_pii=False,
        max_request_body_size="never",  # corpo de requisição carrega CPF, e-mail e senha
        include_local_variables=False,  # variáveis locais das frames também
        before_send=lambda event, hint: scrub_sentry_value(event),
        before_send_transaction=lambda event, hint: scrub_sentry_value(event),
        before_breadcrumb=lambda breadcrumb, hint: scrub_sentry_value(breadcrumb),
    )
    return True
