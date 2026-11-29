"""
Structured JSON logging, request/task correlation ContextVars, and optional Sentry setup.
"""
import contextvars
from datetime import datetime, timezone
import json
import logging
import re
import sys
from typing import Any, Optional
import uuid

from app.config import settings

request_id_var: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "request_id", default=None
)
task_id_var: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "task_id", default=None
)
task_name_var: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "task_name", default=None
)

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_URL_CREDENTIALS_RE = re.compile(
    r"(https?|rediss?|postgresql(?:\+\w+)?|socks5h?):\/\/[^/\s:@]*:[^/\s@]+@",
    re.IGNORECASE,
)
_COOKIE_TOKEN_RE = re.compile(r"\b(li_at|authorization|bearer)\s*[=:]\s*([^\s,;]+)", re.IGNORECASE)

_sentry_initialized = False


def sanitize_request_id(raw: Optional[str]) -> Optional[str]:
    """Return a clean correlation ID (alphanumeric/._- up to 64 chars) or None."""
    if not raw:
        return None
    cleaned = raw.strip()
    if _REQUEST_ID_RE.fullmatch(cleaned):
        return cleaned
    return None


def get_or_create_request_id(raw: Optional[str] = None) -> str:
    """Validate an incoming request ID or generate a fresh hex UUID."""
    return sanitize_request_id(raw) or uuid.uuid4().hex


def redact_secrets(text: str) -> str:
    """Scrub embedded URL passwords and auth cookies from error strings."""
    if not text:
        return ""
    scrubbed = _URL_CREDENTIALS_RE.sub(r"\1://***:***@", text)
    return _COOKIE_TOKEN_RE.sub(r"\1=***", scrubbed)


class JsonLogFormatter(logging.Formatter):
    """Single-line JSON log formatter enriched with correlation ContextVars."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "service": settings.SERVICE_ROLE,
            "message": record.getMessage(),
        }

        req_id = getattr(record, "request_id", None) or request_id_var.get()
        if req_id:
            payload["request_id"] = req_id

        tid = getattr(record, "task_id", None) or task_id_var.get()
        if tid:
            payload["task_id"] = tid

        tname = getattr(record, "task_name", None) or task_name_var.get()
        if tname:
            payload["task_name"] = tname

        fields = getattr(record, "fields", None)
        if isinstance(fields, dict) and fields:
            payload.update(fields)

        if record.exc_info:
            payload["exception"] = redact_secrets(self.formatException(record.exc_info))
        if record.stack_info:
            payload["stack_info"] = self.formatStack(record.stack_info)

        return json.dumps(payload, default=str, ensure_ascii=False)


def _build_handler(log_format: str) -> logging.Handler:
    handler = logging.StreamHandler(sys.stdout)
    handler._jobprep_managed = True  # type: ignore[attr-defined]
    if log_format == "text":
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
        )
    else:
        handler.setFormatter(JsonLogFormatter())
    return handler


def configure_logging(
    *,
    log_format: Optional[str] = None,
    log_level: Optional[str] = None,
) -> None:
    """
    Configure root and framework loggers idempotently without removing test capture handlers.
    """
    fmt = (log_format or settings.LOG_FORMAT or "json").strip().lower()
    lvl_name = (log_level or settings.LOG_LEVEL or "INFO").strip().upper()
    level = getattr(logging, lvl_name, logging.INFO)

    root = logging.getLogger()
    root.setLevel(level)

    # Preserve non-stream handlers (such as pytest's LogCaptureHandler).
    preserved = [
        h
        for h in root.handlers
        if not getattr(h, "_jobprep_managed", False) and type(h) is not logging.StreamHandler
    ]
    root.handlers = [*preserved, _build_handler(fmt)]

    for logger_name in ("uvicorn", "uvicorn.error", "celery", "celery.task"):
        fw_logger = logging.getLogger(logger_name)
        fw_logger.handlers = []
        fw_logger.propagate = True

    # ASGI ObservabilityMiddleware emits structured access logs with request_id.
    access_logger = logging.getLogger("uvicorn.access")
    access_logger.handlers = []
    access_logger.propagate = True
    access_logger.setLevel(logging.WARNING)


def init_sentry() -> bool:
    """Initialize Sentry SDK when SENTRY_DSN is set and sentry-sdk is installed."""
    global _sentry_initialized
    if _sentry_initialized or not settings.SENTRY_DSN:
        return _sentry_initialized
    try:
        import sentry_sdk  # type: ignore[import-not-found]
    except ImportError:
        logging.getLogger(__name__).warning(
            "SENTRY_DSN is configured, but sentry-sdk is not installed; skipping Sentry setup."
        )
        return False

    sentry_sdk.init(
        dsn=settings.SENTRY_DSN,
        environment=settings.APP_ENV,
        traces_sample_rate=settings.SENTRY_TRACES_SAMPLE_RATE,
        send_default_pii=False,
    )
    _sentry_initialized = True
    return True
