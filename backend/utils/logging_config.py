"""Centralized structured logging, sensitive data redaction, request-ID tracking, and optional Sentry setup."""

from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
import os
import re
import sys
from typing import Any, Dict, Optional
from urllib.parse import urlsplit, urlunsplit
import uuid

request_id_ctx: ContextVar[Optional[str]] = ContextVar("request_id", default=None)

_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
_BEARER_TOKEN_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE)
_URL_CREDENTIALS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:/@\s]+:)([^@\s]+)(@)")
_KV_SECRET_RE = re.compile(
    r"(?i)((?:password|passwd|pwd|secret|token|api[_-]?key|authorization)['\"]?\s*[=:]\s*['\"]?)([^'\",\s;&\}]+)"
)

_STANDARD_RECORD_ATTRS = frozenset(
    {
        "args",
        "asctime",
        "color_message",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "thread",
        "threadName",
        "taskName",
        "httpRequest",
        "request_id",
    }
)

_MANAGED_HANDLER_ATTR = "_tei_managed_handler"


def sanitize_request_id(raw_value: Optional[str]) -> str:
    """Return validated incoming request ID or generate a fresh UUID hex token."""
    if raw_value:
        candidate = raw_value.strip()
        if _SAFE_REQUEST_ID_RE.match(candidate):
            return candidate
    return uuid.uuid4().hex


def mask_database_url(url: Optional[str]) -> str:
    """Mask password in database URLs (including Cloud SQL Unix socket URLs)."""
    if not url:
        return ""
    raw = str(url).strip()
    if raw.lower().startswith("sqlite"):
        return raw

    try:
        parts = urlsplit(raw)
        if "@" in parts.netloc:
            userinfo, hostinfo = parts.netloc.rsplit("@", 1)
            if ":" in userinfo:
                username, _password = userinfo.split(":", 1)
                masked_netloc = f"{username}:******@{hostinfo}"
                return urlunsplit((parts.scheme, masked_netloc, parts.path, parts.query, parts.fragment))
    except Exception:
        pass

    return _URL_CREDENTIALS_RE.sub(r"\1******\3", raw)


def mask_email(email: Optional[str]) -> str:
    """Mask an email address for safe operational logs."""
    if not email:
        return "***"
    cleaned = str(email).strip()
    if "@" not in cleaned:
        return "***"
    local, domain = cleaned.split("@", 1)
    if not local or not domain:
        return "***"
    return f"{local[0]}***@{domain}"


def redact_sensitive_text(text: str) -> str:
    """Redact credentials, Bearer tokens, and secret key-value patterns from text."""
    if not text:
        return text
    redacted = _URL_CREDENTIALS_RE.sub(r"\1******\3", text)
    redacted = _BEARER_TOKEN_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _KV_SECRET_RE.sub(r"\1[REDACTED]", redacted)
    return redacted


def _sanitize_value(value: Any) -> Any:
    """Convert arbitrary log extra values into JSON-safe redacted primitives."""
    if isinstance(value, str):
        return redact_sensitive_text(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(k): _sanitize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item) for item in value]
    return redact_sensitive_text(str(value))


class CloudJsonFormatter(logging.Formatter):
    """Single-line JSON formatter compatible with Google Cloud Logging."""

    def format(self, record: logging.LogRecord) -> str:
        req_id = getattr(record, "request_id", None) or request_id_ctx.get()
        payload: Dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "severity": record.levelname,
            "logger": record.name,
            "message": redact_sensitive_text(record.getMessage()),
            "service": os.getenv("K_SERVICE", "mlm-backend"),
        }
        if req_id:
            payload["request_id"] = req_id

        http_request = getattr(record, "httpRequest", None)
        if isinstance(http_request, dict):
            payload["httpRequest"] = _sanitize_value(http_request)

        for key, value in record.__dict__.items():
            if key in _STANDARD_RECORD_ATTRS or key.startswith("_"):
                continue
            payload[key] = _sanitize_value(value)

        if record.exc_info:
            payload["exception"] = redact_sensitive_text(self.formatException(record.exc_info))
        elif record.stack_info:
            payload["stack"] = redact_sensitive_text(self.formatStack(record.stack_info))

        return json.dumps(payload, ensure_ascii=False, default=str)


class ReadableFormatter(logging.Formatter):
    """Concise local/test formatter preserving request ID and redacting secrets."""

    def format(self, record: logging.LogRecord) -> str:
        req_id = getattr(record, "request_id", None) or request_id_ctx.get()
        req_tag = f" [req={req_id}]" if req_id else ""
        ts = datetime.fromtimestamp(record.created, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        msg = redact_sensitive_text(record.getMessage())
        line = f"{ts} {record.levelname} {record.name}{req_tag}: {msg}"
        if record.exc_info:
            line = f"{line}\n{redact_sensitive_text(self.formatException(record.exc_info))}"
        return line


def _resolve_log_format(force_format: Optional[str] = None) -> str:
    if force_format and force_format.strip().lower() in ("json", "text"):
        return force_format.strip().lower()
    env_fmt = (os.getenv("LOG_FORMAT") or "").strip().lower()
    if env_fmt in ("json", "text"):
        return env_fmt
    if os.getenv("TESTING", "").strip().lower() == "true":
        return "text"
    if os.getenv("K_SERVICE") or os.getenv("GOOGLE_CLOUD_PROJECT"):
        return "json"
    return "text"


def configure_logging(force_format: Optional[str] = None) -> logging.Logger:
    """Configure root logger idempotently for Cloud Run JSON or readable text output."""
    fmt_name = _resolve_log_format(force_format)
    level_name = (os.getenv("LOG_LEVEL") or "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)

    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    formatter: logging.Formatter = (
        CloudJsonFormatter() if fmt_name == "json" else ReadableFormatter()
    )

    # Remove previously managed stdout handler so repeated calls remain idempotent
    # while leaving pytest's caplog / external handlers intact.
    for existing in list(root_logger.handlers):
        if getattr(existing, _MANAGED_HANDLER_ATTR, False):
            root_logger.removeHandler(existing)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    handler.setLevel(level)
    setattr(handler, _MANAGED_HANDLER_ATTR, True)
    root_logger.addHandler(handler)

    for noisy_name in ("urllib3", "httpx", "httpcore", "google.auth"):
        logging.getLogger(noisy_name).setLevel(logging.WARNING)

    return root_logger


def init_sentry() -> bool:
    """Initialize Sentry SDK strictly when SENTRY_DSN is configured outside tests."""
    dsn = (os.getenv("SENTRY_DSN") or "").strip()
    if not dsn or os.getenv("TESTING", "").strip().lower() == "true":
        return False

    try:
        import sentry_sdk
        from sentry_sdk.integrations.fastapi import FastApiIntegration
        from sentry_sdk.integrations.sqlalchemy import SqlalchemyIntegration
    except ImportError:
        logging.getLogger(__name__).warning(
            "SENTRY_DSN is set but sentry_sdk is not installed; skipping Sentry initialization."
        )
        return False

    try:
        traces_rate = float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0.1"))
    except ValueError:
        traces_rate = 0.1

    sentry_sdk.init(
        dsn=dsn,
        integrations=[FastApiIntegration(), SqlalchemyIntegration()],
        traces_sample_rate=traces_rate,
        send_default_pii=False,
        environment=os.getenv("APP_ENV", "production"),
        release=os.getenv("K_REVISION", "local"),
    )
    logging.getLogger(__name__).info("Sentry error monitoring initialized.")
    return True
