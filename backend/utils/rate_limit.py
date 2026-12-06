"""Centralized API rate limiting powered by slowapi."""

import os
from fastapi import Request
from fastapi.responses import JSONResponse
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded


def get_client_ip(request: Request) -> str:
    """Resolve client IP respecting Cloud Run / Load Balancer X-Forwarded-For."""
    forwarded_for = (request.headers.get("x-forwarded-for") or "").strip()
    if forwarded_for:
        first_ip = forwarded_for.split(",")[0].strip()
        if first_ip:
            return first_ip
    if request.client and request.client.host:
        return request.client.host
    return "127.0.0.1"


def _rate_limiting_enabled() -> bool:
    explicit = os.getenv("ENABLE_RATE_LIMITING")
    if explicit is not None and explicit.strip() != "":
        return explicit.strip().lower() in ("1", "true", "yes", "on")
    return os.getenv("TESTING", "").strip().lower() != "true"


limiter = Limiter(
    key_func=get_client_ip,
    default_limits=[],
    enabled=_rate_limiting_enabled(),
)


async def rate_limit_exceeded_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    """Return consistent Spanish 429 payload with Retry-After when available."""
    headers = {}
    retry_after = getattr(exc, "retry_after", None)
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return JSONResponse(
        status_code=429,
        content={"detail": "Demasiadas solicitudes. Por favor espera unos momentos e intenta nuevamente."},
        headers=headers,
    )


def reset_rate_limiter() -> None:
    """Clear in-memory rate-limit counters cleanly (used in test isolation)."""
    try:
        limiter.reset()
    except Exception:
        storage = getattr(limiter, "_storage", None)
        if storage is not None and hasattr(storage, "reset"):
            storage.reset()
