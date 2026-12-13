import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("TESTING", "true")
os.environ.setdefault("SECRET_KEY", "test_secret_key_for_phase4_sentry_suite_123456")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import pytest
import yaml
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database.models.async_task_job import AsyncTaskJob
from backend.main import app
from backend.routers import cron as cron_router_mod
from backend.routers import tasks as tasks_router_mod
from backend.scripts import setup_sentry
from backend.utils import auth as auth_utils
from backend.utils import logging_config

REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_DIR = REPO_ROOT / "frontend"


def test_sentry_before_send_and_breadcrumb_scrub_pii_and_secrets():
    token = logging_config.request_id_ctx.set("req-sentry-12345678")
    try:
        event = {
            "request": {
                "url": "https://api.tuempresainternacional.com/auth/reset-password?token=reset_tok_99&step=1",
                "cookies": {"refresh_token": "secret_cookie_val"},
                "headers": {
                    "Authorization": "Bearer super_secret_jwt_value",
                    "Cookie": "refresh_token=abc",
                    "X-Cron-Secret": "cron_top_secret",
                    "X-Tasks-Secret": "tasks_top_secret",
                    "User-Agent": "TEI-Test/1.0",
                },
                "query_string": "token=abc123&page=2",
                "data": {
                    "username": "alice",
                    "password": "my_secret_password",
                    "transaction_pin": "1234",
                    "amount": 50,
                },
            },
            "user": {
                "id": 42,
                "email": "alice@example.com",
                "username": "alice",
                "ip_address": "10.20.30.40",
                "name": "Alice Doe",
                "phone": "+573001112233",
            },
            "extra": {
                "db_url": "postgresql://tei:SuperSecretPass@10.0.0.5:5432/tei_prod",
                "email": "alice@example.com",
                "safe_count": 3,
            },
            "contexts": {"integration": {"api_key": "siigo_live_key"}},
            "tags": {"secret": "hidden_value", "module": "payments"},
            "exception": {
                "values": [
                    {
                        "type": "RuntimeError",
                        "value": "Failed connect postgresql://u:SecretPass@db:5432/tei Bearer tok_abc",
                    }
                ]
            },
            "breadcrumbs": {
                "values": [
                    {
                        "message": "POST with Bearer crumb_secret_token",
                        "data": {
                            "authorization": "Bearer nested_secret",
                            "pin": "9876",
                            "status": 500,
                        },
                    }
                ]
            },
        }

        scrubbed = logging_config.sentry_before_send(event)
        assert scrubbed is not None
        assert "cookies" not in scrubbed["request"]
        assert "reset_tok_99" not in scrubbed["request"]["url"]
        assert scrubbed["request"]["headers"]["Authorization"] == "[REDACTED]"
        assert scrubbed["request"]["headers"]["Cookie"] == "[REDACTED]"
        assert scrubbed["request"]["headers"]["X-Cron-Secret"] == "[REDACTED]"
        assert scrubbed["request"]["headers"]["X-Tasks-Secret"] == "[REDACTED]"
        assert scrubbed["request"]["headers"]["User-Agent"] == "TEI-Test/1.0"
        assert "abc123" not in scrubbed["request"]["query_string"]
        assert scrubbed["request"]["data"]["password"] == "[REDACTED]"
        assert scrubbed["request"]["data"]["transaction_pin"] == "[REDACTED]"
        assert scrubbed["request"]["data"]["amount"] == 50

        assert scrubbed["user"] == {"id": "42"}
        assert "SuperSecretPass" not in scrubbed["extra"]["db_url"]
        assert scrubbed["extra"]["email"] == "a***@example.com"
        assert scrubbed["extra"]["safe_count"] == 3
        assert scrubbed["contexts"]["integration"]["api_key"] == "[REDACTED]"
        assert scrubbed["tags"]["secret"] == "[REDACTED]"
        assert scrubbed["tags"]["module"] == "payments"
        assert scrubbed["tags"]["request_id"] == "req-sentry-12345678"

        exc_msg = scrubbed["exception"]["values"][0]["value"]
        assert "SecretPass" not in exc_msg
        assert "tok_abc" not in exc_msg

        crumb = scrubbed["breadcrumbs"]["values"][0]
        assert "crumb_secret_token" not in crumb["message"]
        assert crumb["data"]["authorization"] == "[REDACTED]"
        assert crumb["data"]["pin"] == "[REDACTED]"
        assert crumb["data"]["status"] == 500
    finally:
        logging_config.request_id_ctx.reset(token)


def test_sentry_traces_sampler_skips_healthz_and_options_and_clamps_rate(monkeypatch):
    monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", "0.25")
    assert logging_config.sentry_traces_sampler({"asgi_scope": {"method": "GET", "path": "/healthz"}}) == 0.0
    assert logging_config.sentry_traces_sampler({"asgi_scope": {"method": "GET", "path": "/"}}) == 0.0
    assert logging_config.sentry_traces_sampler({"asgi_scope": {"method": "GET", "path": "/favicon.ico"}}) == 0.0
    assert logging_config.sentry_traces_sampler({"asgi_scope": {"method": "OPTIONS", "path": "/api/orders/"}}) == 0.0
    assert logging_config.sentry_traces_sampler({"asgi_scope": {"method": "POST", "path": "/api/orders/"}}) == 0.25

    monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", "5.0")
    assert logging_config.sentry_traces_sampler({"asgi_scope": {"method": "GET", "path": "/api/products/"}}) == 1.0

    monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", "-0.5")
    assert logging_config.sentry_traces_sampler({"asgi_scope": {"method": "GET", "path": "/api/products/"}}) == 0.0

    monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", "not_a_float")
    assert logging_config.sentry_traces_sampler({"asgi_scope": {"method": "GET", "path": "/api/products/"}}) == 0.1


def test_init_sentry_wires_logging_integration_hooks_and_safe_status(monkeypatch):
    monkeypatch.setattr(logging_config, "_sentry_initialized", False)
    monkeypatch.setenv("SENTRY_DSN", "https://pubkey123@o450123.ingest.us.sentry.io/999001")
    monkeypatch.setenv("TESTING", "false")
    monkeypatch.setenv("SENTRY_ENVIRONMENT", "staging")
    monkeypatch.setenv("SENTRY_RELEASE", "rel-2026-12-12")
    monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", "0.2")

    captured = {}

    class FakeIntegration:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    fake_sdk = SimpleNamespace(init=lambda **kwargs: captured.update(kwargs))
    monkeypatch.setitem(sys.modules, "sentry_sdk", fake_sdk)
    monkeypatch.setitem(
        sys.modules,
        "sentry_sdk.integrations.fastapi",
        SimpleNamespace(FastApiIntegration=FakeIntegration),
    )
    monkeypatch.setitem(
        sys.modules,
        "sentry_sdk.integrations.sqlalchemy",
        SimpleNamespace(SqlalchemyIntegration=FakeIntegration),
    )
    monkeypatch.setitem(
        sys.modules,
        "sentry_sdk.integrations.logging",
        SimpleNamespace(LoggingIntegration=FakeIntegration),
    )

    assert logging_config.init_sentry() is True
    assert captured["dsn"] == "https://pubkey123@o450123.ingest.us.sentry.io/999001"
    assert captured["send_default_pii"] is False
    assert captured["before_send"] is logging_config.sentry_before_send
    assert captured["before_breadcrumb"] is logging_config.sentry_before_breadcrumb
    assert captured["traces_sampler"] is logging_config.sentry_traces_sampler
    assert captured["traces_sample_rate"] == 0.2
    assert captured["environment"] == "staging"
    assert captured["release"] == "rel-2026-12-12"
    assert len(captured["integrations"]) == 3

    status = logging_config.get_sentry_status()
    assert status["enabled"] is True
    assert status["dsn_configured"] is True
    assert status["environment"] == "staging"
    assert status["release"] == "rel-2026-12-12"
    serialized = json.dumps(status)
    assert "pubkey123" not in serialized
    assert "ingest.us.sentry.io" not in serialized


def test_sentry_context_wiring_in_middleware_auth_tasks_dlq_and_cron(monkeypatch):
    # A. HTTP request middleware -> set_sentry_request_context
    req_calls = []
    monkeypatch.setattr(
        "backend.main.set_sentry_request_context",
        lambda **kwargs: req_calls.append(kwargs),
    )
    with TestClient(app) as client:
        res = client.get("/healthz", headers={"X-Request-ID": "req-wire-123456"})
        assert res.status_code == 200
    assert any(
        c["request_id"] == "req-wire-123456" and c["path"] == "/healthz" and c["method"] == "GET"
        for c in req_calls
    )

    # B. Auth user validation -> set_sentry_user_context (strictly non-PII)
    monkeypatch.setattr(logging_config, "_sentry_initialized", True)
    recorded_users = []
    recorded_tags = []
    fake_sdk = SimpleNamespace(
        set_user=lambda payload: recorded_users.append(payload),
        set_tag=lambda k, v: recorded_tags.append((k, v)),
    )
    monkeypatch.setitem(sys.modules, "sentry_sdk", fake_sdk)
    user_obj = SimpleNamespace(
        id=77,
        email="secret@example.com",
        name="Juan Test",
        status="active",
        is_admin=True,
        admin_role="country_admin",
        country="Colombia",
        token_version=1,
    )
    validated = auth_utils._validate_user_and_token_claims({"user_id": 77}, user_obj)
    assert validated is user_obj
    assert recorded_users == [{"id": "77"}]
    assert ("user_role", "country_admin") in recorded_tags
    assert ("user_country", "Colombia") in recorded_tags

    # C. Cloud Tasks DLQ workers -> capture_sentry_exception on Permanent & Exhausted retries
    dlq_events = []
    monkeypatch.setattr(
        tasks_router_mod,
        "capture_sentry_exception",
        lambda exc, **kwargs: dlq_events.append((exc, kwargs)),
    )
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    AsyncTaskJob.__table__.create(bind=eng)
    LocalSession = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    db = LocalSession()
    try:
        def _raise_perm():
            raise tasks_router_mod.PermanentTaskError("missing siigo customer")

        res_perm = tasks_router_mod._run_tracked_task(
            db,
            request=None,
            job_id=None,
            task_key="perm_test_1",
            queue_name="tei-billing",
            task_type="siigo_invoice",
            endpoint_path="/api/tasks/siigo-invoice",
            payload={"order_id": 1},
            default_max_attempts=3,
            handler_fn=_raise_perm,
        )
        assert res_perm["status"] == "dead_letter"

        def _raise_exhausted():
            raise RuntimeError("transient exhausted")

        res_exh = tasks_router_mod._run_tracked_task(
            db,
            request=None,
            job_id=None,
            task_key="exh_test_1",
            queue_name="tei-logistics",
            task_type="shipping_label",
            endpoint_path="/api/tasks/shipping-label",
            payload={"order_id": 2},
            default_max_attempts=1,
            handler_fn=_raise_exhausted,
        )
        assert res_exh["status"] == "dead_letter"
    finally:
        db.close()

    assert len(dlq_events) == 2
    assert dlq_events[0][1]["tags"]["dead_letter"] == "true"
    assert dlq_events[0][1]["tags"]["error_kind"] == "permanent"
    assert dlq_events[1][1]["tags"]["dead_letter"] == "true"
    assert dlq_events[1][1]["tags"]["error_kind"] == "exhausted"

    # D. Cloud Scheduler cron 500 handler -> capture_sentry_exception
    cron_events = []
    monkeypatch.setattr(
        cron_router_mod,
        "capture_sentry_exception",
        lambda exc, **kwargs: cron_events.append((exc, kwargs)),
    )
    monkeypatch.setattr(
        cron_router_mod,
        "run_sync_allied_commerces_job",
        lambda _db: (_ for _ in ()).throw(RuntimeError("cron failure")),
    )
    with pytest.raises(HTTPException) as exc_info:
        cron_router_mod.cron_sync_allied_commerces(
            db=SimpleNamespace(rollback=lambda: None),
            _actor=None,
        )
    assert exc_info.value.status_code == 500
    assert len(cron_events) == 1
    assert cron_events[0][1]["tags"]["component"] == "cloud_scheduler"
    assert cron_events[0][1]["tags"]["cron_job"] == "sync-allied-commerces"


def test_setup_sentry_script_dry_run_and_dsn_validation():
    assert setup_sentry.validate_sentry_dsn("https://abc123@o450123.ingest.us.sentry.io/450123") == (True, "OK")
    assert setup_sentry.validate_sentry_dsn("")[0] is False
    assert setup_sentry.validate_sentry_dsn("https://abc123@o450.ingest.us.sentry.io/450123\n")[0] is True
    assert setup_sentry.validate_sentry_dsn("https://abc 123@o450.ingest.us.sentry.io/450123")[0] is False
    assert setup_sentry.validate_sentry_dsn("http://abc123@o450.ingest.us.sentry.io/450123")[0] is False
    assert setup_sentry.validate_sentry_dsn("https://public@example.ingest.sentry.io/1")[0] is False
    assert setup_sentry.validate_sentry_dsn("https://abc123@sentry.tuempresainternacional.com/not_int")[0] is False

    cmds = setup_sentry.build_backend_commands()
    joined = [" ".join(c) for c in cmds]
    assert any("secretmanager.googleapis.com" in line for line in joined)
    assert any("secrets add-iam-policy-binding SENTRY_DSN" in line for line in joined)
    assert any("run services update mlm-backend" in line and "--update-secrets=SENTRY_DSN=SENTRY_DSN:latest" in line for line in joined)

    proc = subprocess.run(
        [sys.executable, "backend/scripts/setup_sentry.py", "--dry-run"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "DRY RUN OK" in proc.stdout
    assert "VITE_SENTRY_DSN" in proc.stdout


def test_frontend_sentry_integration_and_scrubber_via_node():
    pkg = json.loads((FRONTEND_DIR / "package.json").read_text(encoding="utf-8"))
    sentry_spec = pkg["dependencies"]["@sentry/react"]
    assert sentry_spec.startswith("^8.")

    main_src = (FRONTEND_DIR / "src" / "main.jsx").read_text(encoding="utf-8")
    assert "initFrontendSentry" in main_src
    assert "syncSentryUserFromStorage" in main_src

    app_src = (FRONTEND_DIR / "src" / "App.jsx").read_text(encoding="utf-8")
    assert "captureFrontendException" in app_src
    assert "root_error_boundary" in app_src

    api_src = (FRONTEND_DIR / "src" / "api" / "api.js").read_text(encoding="utf-8")
    assert "captureApiError" in api_src
    assert "clearSentryUser" in api_src

    login_src = (FRONTEND_DIR / "src" / "pages" / "Login.jsx").read_text(encoding="utf-8")
    assert "syncSentryUserFromStorage" in login_src

    fe_dockerfile = (FRONTEND_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "VITE_SENTRY_DSN" in fe_dockerfile

    cb_data = yaml.safe_load((REPO_ROOT / "cloudbuild.yaml").read_text(encoding="utf-8"))
    assert "_VITE_SENTRY_DSN" in cb_data.get("substitutions", {})

    node_bin = shutil.which("node")
    assert node_bin, "Node.js binary is required to verify frontend Sentry scrubber"
    scrub_uri = (FRONTEND_DIR / "src" / "utils" / "sentryScrub.js").resolve().as_uri()
    script = f"""
import assert from 'node:assert/strict';
import {{
  parseSampleRate,
  scrubSensitiveUrl,
  scrubSentryBreadcrumb,
  scrubSentryEvent,
}} from '{scrub_uri}';

assert.equal(parseSampleRate('0.35', 0.1), 0.35);
assert.equal(parseSampleRate('4', 0.1), 1);
assert.equal(parseSampleRate('-1', 0.1), 0);
assert.equal(parseSampleRate('invalid', 0.1), 0.1);

const url1 = scrubSensitiveUrl('https://tuempresainternacional.com/magic-merchant/secret_tok_99?token=qs_tok&page=1');
assert.ok(!url1.includes('secret_tok_99'));
assert.ok(!url1.includes('qs_tok'));
assert.ok(url1.includes('/magic-merchant/[REDACTED]'));
assert.ok(url1.includes('token=[REDACTED]'));
assert.ok(url1.includes('page=1'));

const url2 = scrubSensitiveUrl('/supplier-inventory/sup_secret_123');
assert.equal(url2, '/supplier-inventory/[REDACTED]');

const crumb = scrubSentryBreadcrumb({{
  message: 'GET with Bearer my_secret_jwt',
  data: {{ url: 'https://tuempresainternacional.com/punto-de-entrega/pp_tok', authorization: 'Bearer tok', ok: true }},
}});
assert.ok(!crumb.message.includes('my_secret_jwt'));
assert.ok(!crumb.data.url.includes('pp_tok'));
assert.equal(crumb.data.authorization, '[REDACTED]');
assert.equal(crumb.data.ok, true);

const ev = scrubSentryEvent({{
  request: {{
    url: 'https://api.tuempresainternacional.com/auth/reset-password?token=reset_abc',
    cookies: {{ refresh_token: 'cookie_val' }},
    headers: {{ Authorization: 'Bearer header_jwt', 'X-App': 'tei' }},
    data: {{ transaction_pin: '4321', note: 'clean' }},
  }},
  user: {{ id: 91, email: 'user@example.com', username: 'alice', ip_address: '1.2.3.4' }},
  exception: {{ values: [{{ value: 'Error with password=my_pw' }}] }},
}});
assert.equal('cookies' in ev.request, false);
assert.ok(!ev.request.url.includes('reset_abc'));
assert.equal(ev.request.headers.Authorization, '[REDACTED]');
assert.equal(ev.request.headers['X-App'], 'tei');
assert.equal(ev.request.data.transaction_pin, '[REDACTED]');
assert.deepEqual(ev.user, {{ id: '91' }});
assert.ok(!ev.exception.values[0].value.includes('my_pw'));
console.log('FRONTEND_SENTRY_SCRUB_OK');
"""
    node_proc = subprocess.run(
        [node_bin, "--input-type=module", "-e", script],
        cwd=str(FRONTEND_DIR),
        capture_output=True,
        text=True,
        check=False,
    )
    assert node_proc.returncode == 0, f"Node test failed: {node_proc.stderr}\n{node_proc.stdout}"
    assert "FRONTEND_SENTRY_SCRUB_OK" in node_proc.stdout
