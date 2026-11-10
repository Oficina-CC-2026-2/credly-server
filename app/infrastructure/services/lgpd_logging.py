import logging

from app.domain.privacy import mask_personal_data, sanitize_json

_STANDARD_RECORD_ATTRS = {
    "name", "msg", "args", "levelname", "levelno", "pathname", "filename",
    "module", "exc_info", "exc_text", "stack_info", "lineno", "funcName",
    "created", "msecs", "relativeCreated", "thread", "threadName",
    "processName", "process", "taskName",
}


class LGPDLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = mask_personal_data(record.msg)

        if isinstance(record.args, tuple):
            record.args = tuple(
                sanitize_json(arg) if isinstance(arg, (str, dict, list)) else arg
                for arg in record.args
            )
        elif isinstance(record.args, dict):
            record.args = sanitize_json(record.args)

        if record.exc_text:
            record.exc_text = mask_personal_data(record.exc_text)

        for attr, value in list(record.__dict__.items()):
            if attr not in _STANDARD_RECORD_ATTRS:
                if attr.lower() in {"cpf", "chave_pix", "pix_key", "authorization"}:
                    record.__dict__[attr] = "[OCULTO]"
                elif isinstance(value, (str, dict, list)):
                    record.__dict__[attr] = sanitize_json(value)

        return True


def apply_lgpd_log_filter() -> None:
    """Anexa o filtro de forma idempotente aos handlers ativos da aplicação e do Uvicorn."""
    lgpd_filter = LGPDLogFilter()
    for logger_name in ("", "uvicorn", "uvicorn.error", "uvicorn.access", "celery"):
        logger = logging.getLogger(logger_name)
        for handler in logger.handlers:
            if not any(isinstance(f, LGPDLogFilter) for f in handler.filters):
                handler.addFilter(lgpd_filter)