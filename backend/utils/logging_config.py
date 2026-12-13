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

_sentry_initialized: bool = False

_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
_BEARER_TOKEN_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE)
_URL_CREDENTIALS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:/@\s]+:)([^@\s]+)(@)")
_KV_SECRET_RE = re.compile(
    r"(?i)((?:password|passwd|pwd|secret|token|api[_-]?key|authorization)['\"]?\s*[=:]\s*['\"]?)([^'\",\s;&\}]+)"
)
_SENSITIVE_FIELD_RE = re.compile(
    r"^(?:authorization|cookie|set-cookie|password|passwd|pwd|pin|transaction_pin|"
    r"second_password|secret|token|access_token|refresh_token|reset_token|api[_-]?key|"
    r"x-cron-secret|x-tasks-secret|x-admin-debug-key|signature|dsn)$",
    re.IGNORECASE,
)
_SENTRY_IGNORED_TRACE_PATHS = frozenset({"/", "/healthz", "/favicon.ico"})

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


def _parse_sample_rate(env_var: str, default: float) -> float:
    """Parse a float sample rate from environment, clamping within [0.0, 1.0]."""
    raw = (os.getenv(env_var) or "").strip()
    if not raw:
        return default
    try:
        parsed = float(raw)
    except ValueError:
        return default
    return max(0.0, min(1.0, parsed))


def _scrub_sentry_value(value: Any, depth: int = 0) -> Any:
    """Recursively scrub secrets and PII from Sentry payloads before transmission."""
    if depth > 6:
        return "[TRUNCATED]"
    if isinstance(value, str):
        return redact_sensitive_text(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        cleaned: Dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _SENSITIVE_FIELD_RE.match(key_str):
                cleaned[key_str] = "[REDACTED]"
            elif key_str.lower() == "email" and isinstance(v, str):
                cleaned[key_str] = mask_email(v)
            else:
                cleaned[key_str] = _scrub_sentry_value(v, depth + 1)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_scrub_sentry_value(item, depth + 1) for item in value]
    return redact_sensitive_text(str(value))


def sentry_before_breadcrumb(
    crumb: Dict[str, Any], hint: Optional[Dict[str, Any]] = None
) -> Optional[Dict[str, Any]]:
    """Redact sensitive text and nested fields in Sentry breadcrumbs."""
    if not isinstance(crumb, dict):
        return crumb
    if isinstance(crumb.get("message"), str):
        crumb["message"] = redact_sensitive_text(crumb["message"])
    if isinstance(crumb.get("data"), dict):
        crumb["data"] = _scrub_sentry_value(crumb["data"])
    return crumb


def sentry_before_send(
    event: Dict[str, Any], hint: Optional[Dict[str, Any]] = None
) -> Optional[Dict[str, Any]]:
    """Scrub request credentials, PII, and attach request_id before sending to Sentry."""
    if not isinstance(event, dict):
        return event

    req = event.get("request")
    if isinstance(req, dict):
        req.pop("cookies", None)
        for field in ("headers", "query_string", "data", "url"):
            if field in req:
                req[field] = _scrub_sentry_value(req[field])

    for section in ("extra", "contexts", "tags"):
        if section in event and event[section] is not None:
            event[section] = _scrub_sentry_value(event[section])

    if isinstance(event.get("message"), str):
        event["message"] = redact_sensitive_text(event["message"])

    user = event.get("user")
    if isinstance(user, dict):
        user_id = user.get("id")
        if user_id is not None:
            event["user"] = {"id": str(user_id)}
        else:
            event.pop("user", None)

    exc_block = event.get("exception")
    if isinstance(exc_block, dict) and isinstance(exc_block.get("values"), list):
        for exc_val in exc_block["values"]:
            if isinstance(exc_val, dict) and isinstance(exc_val.get("value"), str):
                exc_val["value"] = redact_sensitive_text(exc_val["value"])

    breadcrumbs = event.get("breadcrumbs")
    if isinstance(breadcrumbs, list):
        event["breadcrumbs"] = [sentry_before_breadcrumb(b) for b in breadcrumbs]
    elif isinstance(breadcrumbs, dict) and isinstance(breadcrumbs.get("values"), list):
        breadcrumbs["values"] = [sentry_before_breadcrumb(b) for b in breadcrumbs["values"]]

    req_id = request_id_ctx.get()
    if req_id:
        tags = event.setdefault("tags", {})
        if isinstance(tags, dict):
            tags["request_id"] = req_id

    return event


def sentry_traces_sampler(sampling_context: Dict[str, Any]) -> float:
    """Drop healthcheck and CORS preflight spans while sampling API traces."""
    ctx = sampling_context or {}
    scope = ctx.get("asgi_scope") or ctx.get("wsgi_environ") or {}
    method = str(scope.get("method") or scope.get("REQUEST_METHOD") or "").upper()
    path = str(scope.get("path") or scope.get("PATH_INFO") or "")
    if method == "OPTIONS" or path in _SENTRY_IGNORED_TRACE_PATHS:
        return 0.0
    return _parse_sample_rate("SENTRY_TRACES_SAMPLE_RATE", 0.1)


def init_sentry() -> bool:
    """Initialize Sentry SDK strictly when SENTRY_DSN is configured outside tests."""
    global _sentry_initialized
    dsn = (os.getenv("SENTRY_DSN") or "").strip()
    if not dsn or os.getenv("TESTING", "").strip().lower() == "true":
        _sentry_initialized = False
        return False

    try:
        import sentry_sdk
        from sentry_sdk.integrations.fastapi import FastApiIntegration
        from sentry_sdk.integrations.sqlalchemy import SqlalchemyIntegration
    except ImportError:
        logging.getLogger(__name__).warning(
            "SENTRY_DSN is set but sentry_sdk is not installed; skipping Sentry initialization."
        )
        _sentry_initialized = False
        return False

    integrations = [FastApiIntegration(), SqlalchemyIntegration()]
    try:
        from sentry_sdk.integrations.logging import LoggingIntegration

        integrations.append(LoggingIntegration(level=logging.INFO, event_level=logging.ERROR))
    except ImportError:
        pass

    traces_rate = _parse_sample_rate("SENTRY_TRACES_SAMPLE_RATE", 0.1)
    profiles_rate = _parse_sample_rate("SENTRY_PROFILES_SAMPLE_RATE", 0.0)
    environment = (os.getenv("SENTRY_ENVIRONMENT") or os.getenv("APP_ENV") or "production").strip()
    release = (os.getenv("SENTRY_RELEASE") or os.getenv("K_REVISION") or "local").strip()

    sentry_sdk.init(
        dsn=dsn,
        integrations=integrations,
        traces_sample_rate=traces_rate,
        traces_sampler=sentry_traces_sampler,
        profiles_sample_rate=profiles_rate,
        send_default_pii=False,
        before_send=sentry_before_send,
        before_breadcrumb=sentry_before_breadcrumb,
        max_breadcrumbs=50,
        attach_stacktrace=True,
        environment=environment,
        release=release,
    )
    _sentry_initialized = True
    logging.getLogger(__name__).info("Sentry error monitoring initialized.")
    return True


def get_sentry_status() -> Dict[str, Any]:
    """Return non-sensitive Sentry configuration status for diagnostics."""
    try:
        import sentry_sdk  # noqa: F401

        sdk_installed = True
    except Exception:
        sdk_installed = False

    return {
        "enabled": _sentry_initialized,
        "dsn_configured": bool((os.getenv("SENTRY_DSN") or "").strip()),
        "sdk_installed": sdk_installed,
        "environment": (os.getenv("SENTRY_ENVIRONMENT") or os.getenv("APP_ENV") or "production").strip(),
        "release": (os.getenv("SENTRY_RELEASE") or os.getenv("K_REVISION") or "local").strip(),
        "traces_sample_rate": _parse_sample_rate("SENTRY_TRACES_SAMPLE_RATE", 0.1),
    }


def set_sentry_request_context(
    *,
    request_id: Optional[str] = None,
    path: Optional[str] = None,
    method: Optional[str] = None,
) -> None:
    """Attach safe HTTP request correlation tags to the active Sentry scope."""
    if not _sentry_initialized:
        return
    try:
        import sentry_sdk

        if request_id and hasattr(sentry_sdk, "set_tag"):
            sentry_sdk.set_tag("request_id", str(request_id))
        if method and hasattr(sentry_sdk, "set_tag"):
            sentry_sdk.set_tag("http_method", str(method).upper())
        if path and hasattr(sentry_sdk, "set_tag"):
            sentry_sdk.set_tag("http_path", redact_sensitive_text(str(path)))
    except Exception:
        pass


def set_sentry_user_context(user: Any) -> None:
    """Attach anonymous numeric user ID and non-PII role/country tags to Sentry scope."""
    if not _sentry_initialized or user is None:
        return
    user_id = getattr(user, "id", None)
    if user_id is None:
        return
    try:
        import sentry_sdk

        if hasattr(sentry_sdk, "set_user"):
            sentry_sdk.set_user({"id": str(user_id)})
        if hasattr(sentry_sdk, "set_tag"):
            role = (
                (getattr(user, "admin_role", None) or "admin")
                if getattr(user, "is_admin", False)
                else "user"
            )
            sentry_sdk.set_tag("user_role", str(role))
            country = getattr(user, "country", None)
            if country:
                sentry_sdk.set_tag("user_country", str(country))
    except Exception:
        pass


def _capture_with_sentry_scope(
    capture_fn_name: str,
    target: Any,
    *,
    tags: Optional[Dict[str, Any]] = None,
    extras: Optional[Dict[str, Any]] = None,
    level: str = "error",
) -> Optional[str]:
    """Run a Sentry capture function inside an isolated, scrubbed scope."""
    if not _sentry_initialized:
        return None
    try:
        import sentry_sdk

        capture_fn = getattr(sentry_sdk, capture_fn_name, None)
        if not callable(capture_fn):
            return None

        scope_cm = getattr(sentry_sdk, "new_scope", None) or getattr(sentry_sdk, "push_scope", None)
        if callable(scope_cm):
            with scope_cm() as scope:
                if level and hasattr(scope, "level"):
                    scope.level = level
                if isinstance(tags, dict) and hasattr(scope, "set_tag"):
                    for k, v in tags.items():
                        scope.set_tag(str(k), _scrub_sentry_value(v))
                if isinstance(extras, dict) and hasattr(scope, "set_extra"):
                    for k, v in extras.items():
                        scope.set_extra(str(k), _scrub_sentry_value(v))
                if capture_fn_name == "capture_message":
                    return capture_fn(target, level=level)
                return capture_fn(target)

        if capture_fn_name == "capture_message":
            return capture_fn(target, level=level)
        return capture_fn(target)
    except Exception:
        return None


def capture_sentry_exception(
    exc: BaseException,
    *,
    tags: Optional[Dict[str, Any]] = None,
    extras: Optional[Dict[str, Any]] = None,
    level: str = "error",
) -> Optional[str]:
    """Capture an exception to Sentry when initialized, failing safely otherwise."""
    return _capture_with_sentry_scope(
        "capture_exception",
        exc,
        tags=tags,
        extras=extras,
        level=level,
    )


def capture_sentry_message(
    message: str,
    *,
    level: str = "error",
    tags: Optional[Dict[str, Any]] = None,
    extras: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Capture a redacted message in Sentry when initialized, failing safely otherwise."""
    return _capture_with_sentry_scope(
        "capture_message",
        redact_sensitive_text(message),
        tags=tags,
        extras=extras,
        level=level,
    )
