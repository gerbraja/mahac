import json
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("TESTING", "true")
os.environ.setdefault("SECRET_KEY", "test_secret_key_for_phase4_infra_suite_123456")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import pytest
import yaml
from fastapi.testclient import TestClient

from backend.main import app
from backend.utils.logging_config import (
    CloudJsonFormatter,
    configure_logging,
    init_sentry,
    mask_database_url,
    mask_email,
    redact_sensitive_text,
    request_id_ctx,
    sanitize_request_id,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
FRONTEND_DIR = REPO_ROOT / "frontend"


def test_mask_database_url_scrubs_passwords():
    std_pg = "postgresql+psycopg2://tei_user:SuperSecret!%40%232026@10.0.0.5:5432/tei_prod"
    masked_std = mask_database_url(std_pg)
    assert "SuperSecret" not in masked_std
    assert "%40" not in masked_std
    assert masked_std == "postgresql+psycopg2://tei_user:******@10.0.0.5:5432/tei_prod"

    raw_hash_pg = "postgresql://tei_user:Raw#Pass@10.0.0.5:5432/tei_prod"
    assert mask_database_url(raw_hash_pg) == "postgresql://tei_user:******@10.0.0.5:5432/tei_prod"

    unix_pg = (
        "postgresql+psycopg2://tei_admin:CloudSqlPass_99%25@/tei_db"
        "?host=/cloudsql/tei-mlm-prod:us-central1:tei-db"
    )
    masked_unix = mask_database_url(unix_pg)
    assert "CloudSqlPass_99" not in masked_unix
    assert (
        masked_unix
        == "postgresql+psycopg2://tei_admin:******@/tei_db?host=/cloudsql/tei-mlm-prod:us-central1:tei-db"
    )

    assert mask_database_url("sqlite:///:memory:") == "sqlite:///:memory:"
    assert mask_database_url("") == ""


def test_mask_email_and_redact_sensitive_text():
    assert mask_email("mario.test@tuempresainternacional.com") == "m***@tuempresainternacional.com"
    assert mask_email("") == "***"
    assert mask_email("invalid-email") == "***"

    sample = (
        "Connecting with https://user:TopSecretPass@example.com/hook "
        "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc.def "
        'and {"password": "my_plain_password", "token": "tok_12345"}'
    )
    redacted = redact_sensitive_text(sample)
    assert "TopSecretPass" not in redacted
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in redacted
    assert "my_plain_password" not in redacted
    assert "tok_12345" not in redacted
    assert "******" in redacted
    assert "[REDACTED]" in redacted


def test_cloud_json_formatter_outputs_cloud_logging_schema():
    formatter = CloudJsonFormatter()
    token = request_id_ctx.set("req-trace-abc12345")
    try:
        record = logging.LogRecord(
            name="backend.test",
            level=logging.WARNING,
            pathname=__file__,
            lineno=10,
            msg="Failed attempt with Bearer secret_jwt_token_value",
            args=(),
            exc_info=None,
        )
        record.httpRequest = {
            "requestMethod": "POST",
            "requestUrl": "/auth/login",
            "status": 401,
            "latency": "0.0123s",
        }
        record.custom_detail = "password=do_not_leak"

        line = formatter.format(record)
        assert "\n" not in line
        parsed = json.loads(line)

        assert parsed["severity"] == "WARNING"
        assert parsed["logger"] == "backend.test"
        assert parsed["request_id"] == "req-trace-abc12345"
        assert parsed["timestamp"].endswith("+00:00")
        assert parsed["httpRequest"]["status"] == 401
        assert "secret_jwt_token_value" not in parsed["message"]
        assert "do_not_leak" not in parsed["custom_detail"]
    finally:
        request_id_ctx.reset(token)

    root = configure_logging(force_format="text")
    assert len(root.handlers) >= 1


def test_init_sentry_noop_without_dsn_and_safe_on_missing_sdk(monkeypatch):
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    assert init_sentry() is False

    monkeypatch.setenv("SENTRY_DSN", "https://public@example.ingest.sentry.io/1")
    monkeypatch.setenv("TESTING", "false")

    # Case 1: missing sentry_sdk in sys.modules
    monkeypatch.setitem(sys.modules, "sentry_sdk", None)
    assert init_sentry() is False

    # Case 2: fake sentry_sdk installed cleanly
    captured = {}

    class FakeIntegration:
        pass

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

    assert init_sentry() is True
    assert captured["dsn"] == "https://public@example.ingest.sentry.io/1"
    assert captured["send_default_pii"] is False


def test_request_id_middleware_and_healthz(caplog):
    assert sanitize_request_id("bad\r\ninjection") != "bad\r\ninjection"
    assert sanitize_request_id("valid-trace-id-12345") == "valid-trace-id-12345"

    with TestClient(app) as client:
        with caplog.at_level(logging.INFO):
            r_health = client.get("/healthz")
            assert r_health.status_code == 200
            assert r_health.json()["status"] == "ok"
            generated_id = r_health.headers.get("X-Request-ID")
            assert generated_id and len(generated_id) >= 8

            r_echo = client.get("/", headers={"X-Request-ID": "client-req-98765432"})
            assert r_echo.status_code == 200
            assert r_echo.headers.get("X-Request-ID") == "client-req-98765432"

            r_sanitized = client.get("/healthz", headers={"X-Request-ID": "bad header with spaces"})
            assert r_sanitized.status_code == 200
            sanitized_id = r_sanitized.headers.get("X-Request-ID")
            assert sanitized_id and sanitized_id != "bad header with spaces"

            r_preflight = client.options(
                "/healthz",
                headers={
                    "Origin": "https://tuempresainternacional.com",
                    "Access-Control-Request-Method": "GET",
                },
            )
            assert r_preflight.status_code in (200, 204)

    http_logs = [rec for rec in caplog.records if getattr(rec, "event", None) == "http_request"]
    assert len(http_logs) >= 2
    assert any(getattr(rec, "request_id", None) == "client-req-98765432" for rec in http_logs)

    from fastapi.middleware.cors import CORSMiddleware

    cors_mw = next((m for m in app.user_middleware if m.cls is CORSMiddleware), None)
    assert cors_mw is not None
    exposed = cors_mw.kwargs.get("expose_headers", [])
    assert "X-Request-ID" in exposed


def test_connection_py_has_no_unmasked_database_url_print():
    src = (BACKEND_DIR / "database" / "connection.py").read_text(encoding="utf-8")
    assert "mask_database_url" in src
    for line in src.splitlines():
        stripped = line.strip()
        assert not stripped.startswith("print("), f"Found unexpected print() in connection.py: {stripped}"
    assert "🔌 DATABASE URL" not in src


def test_auth_py_no_password_error_log_disk_write():
    src = (BACKEND_DIR / "routers" / "auth.py").read_text(encoding="utf-8")
    assert "password_error.log" not in src
    assert "mask_email" in src
    assert "traceback.print_exc()" not in src


def test_dockerfiles_and_dockerignore_hardening():
    backend_df = (BACKEND_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "AS builder" in backend_df
    assert "AS runtime" in backend_df
    runtime_section = backend_df.split("AS runtime", 1)[1]
    assert "build-essential" not in runtime_section
    assert "USER appuser" in runtime_section
    assert "--proxy-headers" in runtime_section
    assert "--forwarded-allow-ips='*'" in runtime_section
    assert "exec uvicorn backend.main:app" in runtime_section

    frontend_df = (FRONTEND_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM nginxinc/nginx-unprivileged:alpine" in frontend_df
    assert "npm ci" in frontend_df
    assert "USER 101" in frontend_df

    dockerignore = (BACKEND_DIR / ".dockerignore").read_text(encoding="utf-8")
    for pattern in (".env", "*firebase*.json", "*.db", "tests/"):
        assert pattern in dockerignore


def test_cloudbuild_yaml_valid_and_has_pytest_gate():
    cb_path = REPO_ROOT / "cloudbuild.yaml"
    data = yaml.safe_load(cb_path.read_text(encoding="utf-8"))
    steps = data["steps"]

    step_ids = [s.get("id") for s in steps]
    assert "backend-tests" in step_ids
    assert "build-backend" in step_ids
    assert "deploy-backend" in step_ids
    assert step_ids.index("backend-tests") < step_ids.index("build-backend")
    assert step_ids.index("build-backend") < step_ids.index("deploy-backend")

    test_step = steps[step_ids.index("backend-tests")]
    test_script = "\n".join(test_step.get("args", []))
    assert "pytest" in test_script
    assert "update_rules.py --dry-run" in test_script

    deploy_step = steps[step_ids.index("deploy-backend")]
    deploy_args = deploy_step.get("args", [])
    assert "mlm-backend" in deploy_args
    assert "tei-backend" not in deploy_args
