from contextlib import asynccontextmanager
import logging
import os
import time
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from slowapi.errors import RateLimitExceeded

from backend.utils.logging_config import (
    configure_logging,
    init_sentry,
    request_id_ctx,
    sanitize_request_id,
    set_sentry_request_context,
)

configure_logging()
init_sentry()
logger = logging.getLogger(__name__)

from backend.database.connection import Base, engine
from backend.database.schema_patches import run_startup_db_bootstrap
from backend.services.background_tasks import start_background_tasks, stop_background_tasks
from backend.utils.rate_limit import get_client_ip, limiter, rate_limit_exceeded_handler
from backend.routers.payments import router as payments_router
from backend.routers import wallet
from backend.routers import admin
from backend.routers import categories as categories_router
from backend.routers import auth
from backend.routers import binary

# ========================================================
# INITIALIZE FASTAPI APPLICATION (BLINDAJE ANTI-INGENIERÍA INVERSA / REA)
# ========================================================
ENABLE_API_DOCS = os.getenv("ENABLE_API_DOCS", "false").lower() == "true"


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("FastAPI lifespan startup fired - SAFE MODE")
    run_startup_db_bootstrap(engine)
    tasks = [] if os.getenv("TESTING") == "true" else start_background_tasks()
    try:
        yield
    finally:
        await stop_background_tasks(tasks)


app = FastAPI(
    title="TEI Backend API",
    description="TEI Shopping Center - Multi-Level Marketing System with Virtual Store",
    version="1.0.0",
    docs_url="/docs" if ENABLE_API_DOCS else None,
    redoc_url="/redoc" if ENABLE_API_DOCS else None,
    openapi_url="/openapi.json" if ENABLE_API_DOCS else None,
    lifespan=lifespan,
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)


# Startup DB bootstrap and background workers moved to:
# - backend/database/schema_patches.py
# - backend/services/background_tasks.py


# ========================================================
# CORS - allow frontend development origins
# ========================================================
FRONTEND_ORIGINS = [
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "https://tuempresainternacional.com",
    "https://www.tuempresainternacional.com",
    "https://storage.googleapis.com",
]

# Allow overriding/adding via environment variables
env_frontend = os.getenv("FRONTEND_ORIGIN")
if env_frontend:
    FRONTEND_ORIGINS.append(env_frontend)

env_next_public = os.getenv("NEXT_PUBLIC_API_BASE")
if env_next_public:
    FRONTEND_ORIGINS.append(env_next_public)

# Production: Allow comma-separated list of origins
env_allowed_origins = os.getenv("ALLOWED_ORIGINS")
if env_allowed_origins:
    origins_list = [origin.strip() for origin in env_allowed_origins.split(",") if origin.strip()]
    FRONTEND_ORIGINS.extend(origins_list)

app.add_middleware(
    CORSMiddleware,
    allow_origins=FRONTEND_ORIGINS,
    allow_origin_regex=r"https://(tei-frontend-us|mlm-frontend|mlm-backend)(-[a-z0-9-]+)?\.(us-central1|southamerica-east1)\.run\.app",
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["X-Total-Count", "X-Limit", "X-Offset", "X-Has-More", "X-Request-ID"],
)

# ========================================================
# BLINDAJE ANTI-CLONACIÓN IA (REA) Y CABECERAS DE SEGURIDAD
# ========================================================
BLOCKED_BOT_SIGNATURES = (
    "readev", "rea-ai", "rea/", "gptbot", "chatgpt-user", "oai-searchbot",
    "ccbot", "claudebot", "anthropic-ai", "cohere-ai", "bytespider",
    "petalbot", "scrapy", "httrack", "webcopier", "teleport", "wget/",
    "sqlmap", "nikto", "nmap", "masscan", "zgrab", "nuclei", "dirbuster",
    "gobuster", "acunetix", "nessus", "wpscan", "feroxbuster",
)

BLOCKED_SCHEMA_PATHS = {
    "/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc",
    "/swagger.json", "/swagger.yaml", "/api-docs", "/v1/openapi.json",
    "/.env", "/.git/config", "/wp-admin", "/phpmyadmin",
}


@app.middleware("http")
async def security_and_anti_scraping_middleware(request, call_next):
    from fastapi.responses import JSONResponse

    path_lower = request.url.path.lower()

    # 1. Bloquear acceso a mapas de esquema o rutas de reconocimiento si no están explícitamente habilitados
    if not ENABLE_API_DOCS and path_lower in BLOCKED_SCHEMA_PATHS:
        return JSONResponse(status_code=404, content={"detail": "Not Found"})

    # 2. Bloquear User-Agents de IAs de ingeniería inversa, clonadores web y escáneres de vulnerabilidades
    user_agent = (request.headers.get("user-agent") or "").lower()
    if any(sig in user_agent for sig in BLOCKED_BOT_SIGNATURES):
        return JSONResponse(
            status_code=403,
            content={"detail": "Access denied by TEI Security Shield."},
        )

    # 3. Verificación estricta de Origin cuando la petición proviene de un navegador externo no autorizado
    origin = request.headers.get("origin")
    if origin and not path_lower.startswith("/api/payment/wompi") and not path_lower.startswith("/payment/wompi"):
        import re
        allowed_run_app = re.match(
            r"^https://(tei-frontend-us|mlm-frontend|mlm-backend)(-[a-z0-9-]+)?\.(us-central1|southamerica-east1)\.run\.app$",
            origin,
        )
        if origin not in FRONTEND_ORIGINS and not allowed_run_app:
            return JSONResponse(
                status_code=403,
                content={"detail": "Origin not authorized."},
            )

    response = await call_next(request)

    # 4. Cabeceras de blindaje HTTP contra incrustación, sniffing e indexación por bots de IA
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(self), camera=(self), microphone=()"
    response.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive, nosnippet, noimageindex"
    if "content-security-policy" not in response.headers:
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none';"
    if "server" in response.headers:
        del response.headers["server"]

    return response


@app.middleware("http")
async def request_context_and_logging_middleware(request, call_next):
    req_id = sanitize_request_id(request.headers.get("x-request-id"))
    token = request_id_ctx.set(req_id)
    request.state.request_id = req_id
    set_sentry_request_context(
        request_id=req_id,
        path=request.url.path,
        method=request.method,
    )
    start = time.perf_counter()
    client_ip = get_client_ip(request)
    try:
        response = await call_next(request)
    except Exception:
        latency_s = time.perf_counter() - start
        logger.exception(
            "Unhandled HTTP request exception",
            extra={
                "event": "http_request_error",
                "method": request.method,
                "path": request.url.path,
                "latency_ms": round(latency_s * 1000, 2),
                "client_ip": client_ip,
                "request_id": req_id,
            },
        )
        raise
    else:
        latency_s = time.perf_counter() - start
        latency_ms = round(latency_s * 1000, 2)
        response.headers["X-Request-ID"] = req_id
        status_code = response.status_code
        log_fn = (
            logger.error
            if status_code >= 500
            else (logger.warning if status_code >= 400 else logger.info)
        )
        log_fn(
            "%s %s -> %s (%.2fms)",
            request.method,
            request.url.path,
            status_code,
            latency_ms,
            extra={
                "event": "http_request",
                "method": request.method,
                "path": request.url.path,
                "status_code": status_code,
                "latency_ms": latency_ms,
                "client_ip": client_ip,
                "request_id": req_id,
                "httpRequest": {
                    "requestMethod": request.method,
                    "requestUrl": str(request.url.path),
                    "status": status_code,
                    "remoteIp": client_ip,
                    "latency": f"{latency_s:.4f}s",
                },
            },
        )
        return response
    finally:
        request_id_ctx.reset(token)


# Payments router (webhook + create/get endpoints)
app.include_router(payments_router)

# Wallet router
app.include_router(wallet.router, prefix="/api")

# Admin router (Manual Triggers)
app.include_router(admin.router)

# Categories router (mounted under /api/categories)
app.include_router(categories_router.router, prefix="/api", tags=["Categories"])

# Products router
from backend.routers import products
app.include_router(products.router, prefix="/api")

# Orders router
from backend.routers import orders
app.include_router(orders.router)

# Shipping router
from backend.routers import shipping
app.include_router(shipping.router)

# Auth router (registration and login)
app.include_router(auth.router)

# Binary router (pre-registration in binary plan)
app.include_router(binary.router, prefix="/api")

# Millionaire router (Binary Millionaire plan)
from backend.routers import millionaire
app.include_router(millionaire.router)

# Forced Matrix router (9-level matrix system)
from backend.routers import forced_matrix
app.include_router(forced_matrix.router)

# Unilevel router (7-level unilevel system)
from backend.routers import unilevel
app.include_router(unilevel.router)

# Marketing router (bubbles)
from backend.routers import marketing
app.include_router(marketing.router)

# WebSocket notifications
from backend.routers.ws_notifications import router as ws_notifications_router
app.include_router(ws_notifications_router)

# Public stats (for homepage)
from backend.routers import public_stats_endpoint
app.include_router(public_stats_endpoint.router)
from backend.routers import admin_pools
app.include_router(admin_pools.router)

# Pickup Points router
from backend.routers import pickup_points
app.include_router(pickup_points.router)

# Upgrade Router (Package Advances)
from backend.routers import upgrade
app.include_router(upgrade.router)

# KYC Router (AI Document Validation)
from backend.routers import kyc
app.include_router(kyc.router)

# Suppliers Router
from backend.routers import suppliers
app.include_router(suppliers.router, prefix="/api")

# Logistics / Consolidated Shipping Router
from backend.routers import logistics
app.include_router(logistics.router)

# Travel Promotions Router
from backend.routers import promotions as promotions_router
app.include_router(promotions_router.router)

# Allied Merchants Router
from backend.routers import merchants as merchants_router
app.include_router(merchants_router.router, prefix="/api")

# Admin Allied Merchants Router
from backend.routers import admin_merchants as admin_merchants_router, admin_merchants_directory
app.include_router(admin_merchants_router.router, prefix="/api")
app.include_router(admin_merchants_directory.router, prefix="/api")

from backend.routers import allied_commerce as allied_commerce_router
app.include_router(allied_commerce_router.router, prefix="/api")

from backend.routers import stores as stores_router
app.include_router(stores_router.router, prefix="/api")

from backend.routers import merchant_orders as merchant_orders_router
app.include_router(merchant_orders_router.router, prefix="/api")

from backend.routers import transport as transport_router
app.include_router(transport_router.router, prefix="/api")

from backend.routers import media as media_router
app.include_router(media_router.router, prefix="/api")

from backend.routers import exchange_rates as exchange_rates_router
app.include_router(exchange_rates_router.router)

from backend.routers import cron as cron_router
app.include_router(cron_router.router)

from backend.routers import ledger as ledger_router
app.include_router(ledger_router.router)

from backend.routers import tasks as tasks_router
app.include_router(tasks_router.router)

logger.info("FastAPI router registration complete")

# ========================================================
# HEALTH & ROOT ENDPOINTS
# ========================================================
@app.get("/")
def root():
    return {"message": "Welcome to the TEI Shopping Center Backend 🚀", "version": "1.0.1"}


@app.get("/healthz", tags=["Health"])
def healthz():
    return {
        "status": "ok",
        "service": os.getenv("K_SERVICE", "mlm-backend"),
    }
