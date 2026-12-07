import os

os.environ.setdefault("TESTING", "true")
os.environ.setdefault("SECRET_KEY", "test_secret_key_for_phase1_security_suite_123456")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from fastapi.testclient import TestClient
from backend.main import app


def test_root():
    with TestClient(app) as client:
        r = client.get("/")
        assert r.status_code == 200
        body = r.json()
        assert body.get("message") is not None
        assert body.get("version") is not None


def test_admin_users_requires_auth():
    with TestClient(app) as client:
        r = client.get("/api/admin/users")
        assert r.status_code == 401
