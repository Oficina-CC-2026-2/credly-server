import copy
from collections.abc import Iterable
import logging
import re
from typing import Any

from app.domain.privacy import mask_personal_data

_STANDARD_RECORD_ATTRS = {
    "name", "msg", "args", "levelname", "levelno", "pathname", "filename",
    "module", "exc_info", "exc_text", "stack_info", "lineno", "funcName",
    "created", "msecs", "relativeCreated", "thread", "threadName",
    "processName", "process", "taskName",
}

_SERVER_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access", "celery")

_EMAIL_PATTERN = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_PHONE_PATTERN = re.compile(
    r"(?<!\d)(?:\+?55[\s.-]?)?(?:\(?\d{2}\)?[\s.-]?)9?\d{4}[\s.-]?\d{4}(?!\d)"
)
# Um UUID nunca é telefone: trechos como "79-7164-4171" dentro dele casariam com o padrão acima e o
# id de viagem/despesa sairia truncado do log (justamente o dado que quem opera precisa para agir).
_UUID_PATTERN = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_UUID_OR_PHONE_PATTERN = re.compile(rf"(?P<uuid>{_UUID_PATTERN})|(?P<phone>{_PHONE_PATTERN.pattern})")


def _mask_phone_outside_uuid(match: re.Match[str]) -> str:
    return match.group("uuid") or "[TELEFONE_OCULTO]"
_BEARER_PATTERN = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_JWT_PATTERN = re.compile(r"\b[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_NAMED_SECRET_PATTERN = re.compile(
    r"(?i)(\b(?:access[_-]?token|refresh[_-]?token|token|authorization|password|senha)\b\s*[:=]\s*)"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;}]+)"
)
_SENSITIVE_ATTRS = {
    "authorization", "chave_pix", "cpf", "email", "e-mail", "password", "phone",
    "pix_key", "refresh_token", "senha", "telefone", "token", "access_token",
}


def sanitize_log_text(value: str) -> str:
    sanitized = mask_personal_data(value)
    sanitized = _EMAIL_PATTERN.sub("[EMAIL_OCULTO]", sanitized)
    sanitized = _UUID_OR_PHONE_PATTERN.sub(_mask_phone_outside_uuid, sanitized)
    sanitized = _BEARER_PATTERN.sub("Bearer [TOKEN_OCULTO]", sanitized)
    sanitized = _JWT_PATTERN.sub("[TOKEN_OCULTO]", sanitized)
    return _NAMED_SECRET_PATTERN.sub(r"\1[TOKEN_OCULTO]", sanitized)


def sanitize_log_value(value: Any) -> Any:
    if isinstance(value, str):
        return sanitize_log_text(value)
    if isinstance(value, list):
        return [sanitize_log_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(sanitize_log_value(item) for item in value)
    if isinstance(value, dict):
        return {
            key: "[OCULTO]" if str(key).lower() in _SENSITIVE_ATTRS else sanitize_log_value(item)
            for key, item in value.items()
        }
    return value


class LGPDLogFilter(logging.Filter):
    """Devolve uma cópia sanitizada do registro (Python 3.12+), sem alterar o original.

    O mesmo ``LogRecord`` passa por todos os handlers; sanitizar no lugar vazaria a
    versão mascarada para handlers que não têm o filtro (por exemplo o ``caplog`` do
    pytest) e esconderia valores de propósito legíveis em desenvolvimento.
    """

    def filter(self, record: logging.LogRecord) -> logging.LogRecord:  # type: ignore[override]
        sanitized = copy.copy(record)

        if isinstance(sanitized.msg, str):
            try:
                sanitized.msg = sanitize_log_text(sanitized.getMessage())
                sanitized.args = ()
            except (KeyError, TypeError, ValueError):
                sanitized.msg = sanitize_log_text(sanitized.msg)
        elif isinstance(sanitized.args, tuple):
            sanitized.args = tuple(
                sanitize_log_value(arg) if isinstance(arg, (str, dict, list)) else arg
                for arg in sanitized.args
            )
        elif isinstance(sanitized.args, dict):
            sanitized.args = sanitize_log_value(sanitized.args)

        if sanitized.exc_info and not sanitized.exc_text:
            # O traceback é formatado pelo handler depois do filtro; sem isso a mensagem
            # da exceção (que pode carregar CPF ou e-mail) sairia sem máscara.
            sanitized.exc_text = logging.Formatter().formatException(sanitized.exc_info)
        if sanitized.exc_text:
            sanitized.exc_text = sanitize_log_text(sanitized.exc_text)

        for attr, value in list(sanitized.__dict__.items()):
            if attr not in _STANDARD_RECORD_ATTRS:
                if attr.lower() in _SENSITIVE_ATTRS:
                    sanitized.__dict__[attr] = "[OCULTO]"
                elif isinstance(value, (str, dict, list)):
                    sanitized.__dict__[attr] = sanitize_log_value(value)

        return sanitized


def apply_lgpd_log_filter(handlers: Iterable[logging.Handler] = ()) -> None:
    """Anexa o filtro, de forma idempotente, aos handlers informados e aos do Uvicorn e do Celery.

    Os handlers do logger raiz que a aplicação não criou (os do pytest, os do Celery) ficam
    de fora de propósito: quem configurou o raiz decide o que ele grava.
    """
    lgpd_filter = LGPDLogFilter()
    server_handlers = (
        handler
        for logger_name in _SERVER_LOGGERS
        for handler in logging.getLogger(logger_name).handlers
    )
    for handler in (*handlers, *server_handlers):
        if not any(isinstance(f, LGPDLogFilter) for f in handler.filters):
            handler.addFilter(lgpd_filter)
