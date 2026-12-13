import hashlib
import os
import time
from datetime import datetime, timedelta
from unittest.mock import patch
from backend.utils.timezone import utc_now

os.environ["TESTING"] = "true"
os.environ["SECRET_KEY"] = "test_secret_key_for_phase1_security_suite_123456"
os.environ["DATABASE_URL"] = "sqlite:///:memory:"

import pytest
from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database.connection import Base, get_db
import backend.database.models  # noqa: F401
from backend.database.models.refresh_token import RefreshToken
from backend.database.models.transport import Vehicle, VehicleStatus
from backend.database.models.user import User
from backend.main import app
from backend.routers.auth import pwd_context
from backend.services.session_service import REFRESH_COOKIE_NAME
from backend.update_rules import DEFAULT_RULES_PATH, load_rules
from backend.utils.auth import ALGORITHM, SECRET_KEY
from backend.utils.rate_limit import limiter, reset_rate_limiter

TEST_ENGINE = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=TEST_ENGINE)
PIN_HASH = pwd_context.hash("123456")
PASSWORD_PLAIN = "StrongPass123!"
PASSWORD_HASH = pwd_context.hash(PASSWORD_PLAIN)


@pytest.fixture()
def db():
    Base.metadata.create_all(bind=TEST_ENGINE)
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=TEST_ENGINE)


@pytest.fixture()
def client(db):
    def override_get_db():
        try:
            yield db
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    limiter.enabled = False
    reset_rate_limiter()
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        limiter.enabled = False
        reset_rate_limiter()
        app.dependency_overrides.clear()


def _create_user(
    db,
    username: str,
    *,
    status: str = "active",
    is_admin: bool = False,
    admin_role: str | None = None,
) -> User:
    u = User(
        name=username.replace("_", " ").title(),
        username=username,
        email=f"{username}@example.com",
        password=PASSWORD_HASH,
        transaction_pin=PIN_HASH,
        status=status,
        is_admin=is_admin,
        admin_role=admin_role,
        country="Colombia",
        referral_code=username,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _extract_refresh_cookie_value(response) -> str:
    cookie_val = response.cookies.get(REFRESH_COOKIE_NAME)
    assert cookie_val, f"Missing {REFRESH_COOKIE_NAME} cookie in response"
    return cookie_val


def test_login_issues_short_access_token_and_httponly_refresh_cookie(client, db):
    user = _create_user(db, "sess_login_user")

    login_res = client.post(
        "/auth/login",
        json={"username": user.username, "password": PASSWORD_PLAIN},
    )
    assert login_res.status_code == 200
    body = login_res.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 1800

    claims = jwt.decode(body["access_token"], SECRET_KEY, algorithms=[ALGORITHM])
    assert claims["user_id"] == user.id
    assert claims["tv"] == 1
    assert claims["type"] == "access"
    # Verify short expiration (~30m), never 7 days
    remaining = claims["exp"] - time.time()
    assert 60 < remaining <= 1860

    set_cookie_header = "; ".join(login_res.headers.get_list("set-cookie")).lower()
    assert f"{REFRESH_COOKIE_NAME}=" in set_cookie_header
    assert "httponly" in set_cookie_header
    assert "path=/auth" in set_cookie_header

    raw_refresh = _extract_refresh_cookie_value(login_res)
    expected_hash = hashlib.sha256(raw_refresh.encode("utf-8")).hexdigest()
    db_row = db.query(RefreshToken).filter(RefreshToken.user_id == user.id).first()
    assert db_row is not None
    assert db_row.token_hash == expected_hash
    assert db_row.token_hash != raw_refresh
    assert db_row.revoked_at is None

    # Protected routes reject tokens flagged as type="refresh"
    misused_refresh_jwt = jwt.encode(
        {
            "user_id": user.id,
            "tv": 1,
            "type": "refresh",
            "exp": utc_now() + timedelta(minutes=15),
        },
        SECRET_KEY,
        algorithm=ALGORITHM,
    )
    bad_me = client.get(
        "/auth/me",
        headers={"Authorization": f"Bearer {misused_refresh_jwt}"},
    )
    assert bad_me.status_code == 401
    bad_wallet = client.get(
        "/api/wallet/summary",
        headers={"Authorization": f"Bearer {misused_refresh_jwt}"},
    )
    assert bad_wallet.status_code == 401


def test_refresh_rotates_token_and_detects_reuse_revoking_family(client, db):
    user = _create_user(db, "sess_rotate_user")

    with TestClient(app) as client_a:
        res_login = client_a.post(
            "/auth/login",
            json={"username": user.username, "password": PASSWORD_PLAIN},
        )
        assert res_login.status_code == 200
        cookie_1 = _extract_refresh_cookie_value(res_login)

    with TestClient(app) as client_refresh:
        res_refresh = client_refresh.post(
            "/auth/refresh",
            headers={"Cookie": f"{REFRESH_COOKIE_NAME}={cookie_1}"},
        )
        assert res_refresh.status_code == 200
        ref_body = res_refresh.json()
        assert ref_body["expires_in"] == 1800
        cookie_2 = _extract_refresh_cookie_value(res_refresh)
        assert cookie_2 != cookie_1

    hash_1 = hashlib.sha256(cookie_1.encode("utf-8")).hexdigest()
    hash_2 = hashlib.sha256(cookie_2.encode("utf-8")).hexdigest()
    row_1 = db.query(RefreshToken).filter(RefreshToken.token_hash == hash_1).first()
    row_2 = db.query(RefreshToken).filter(RefreshToken.token_hash == hash_2).first()
    assert row_1 is not None and row_2 is not None
    assert row_1.revoked_at is not None
    assert row_1.replaced_by_hash == hash_2
    assert row_2.revoked_at is None
    assert row_2.family_id == row_1.family_id

    # Replaying old cookie_1 triggers theft reuse detection and revokes whole family
    with TestClient(app) as attacker:
        res_replay = attacker.post(
            "/auth/refresh",
            headers={"Cookie": f"{REFRESH_COOKIE_NAME}={cookie_1}"},
        )
        assert res_replay.status_code == 401

    db.refresh(row_2)
    assert row_2.revoked_at is not None

    with TestClient(app) as victim:
        res_victim = victim.post(
            "/auth/refresh",
            headers={"Cookie": f"{REFRESH_COOKIE_NAME}={cookie_2}"},
        )
        assert res_victim.status_code == 401


def test_change_password_reset_password_and_logout_all_devices_revoke_sessions(client, db):
    superadmin = _create_user(db, "sess_superadmin", is_admin=True, admin_role="superadmin")
    target = _create_user(db, "sess_target_user")

    # Log in two separate sessions (A & B)
    with TestClient(app) as c1:
        r1 = c1.post("/auth/login", json={"username": target.username, "password": PASSWORD_PLAIN})
        assert r1.status_code == 200
        tok_a = r1.json()["access_token"]
        cookie_a = _extract_refresh_cookie_value(r1)

    with TestClient(app) as c2:
        r2 = c2.post("/auth/login", json={"username": target.username, "password": PASSWORD_PLAIN})
        assert r2.status_code == 200
        tok_b = r2.json()["access_token"]
        cookie_b = _extract_refresh_cookie_value(r2)

    assert cookie_a != cookie_b

    # 1. Change password on Session A -> rotates A, revokes B + old access tokens immediately
    new_pwd_1 = "ChangedPass123!"
    with TestClient(app) as c_cp:
        cp_res = c_cp.put(
            "/auth/change-password",
            json={"current_password": PASSWORD_PLAIN, "new_password": new_pwd_1},
            headers={
                "Authorization": f"Bearer {tok_a}",
                "Cookie": f"{REFRESH_COOKIE_NAME}={cookie_a}",
            },
        )
        assert cp_res.status_code == 200
        new_tok_a = cp_res.json()["access_token"]
        new_cookie_a = _extract_refresh_cookie_value(cp_res)

    db.refresh(target)
    assert target.token_version == 2

    # Old access tokens (tv=1) rejected immediately; new Session A works
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {tok_a}"}).status_code == 401
    assert client.get("/api/wallet/summary", headers={"Authorization": f"Bearer {tok_b}"}).status_code == 401
    assert client.post("/auth/refresh", headers={"Cookie": f"{REFRESH_COOKIE_NAME}={cookie_b}"}).status_code == 401
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {new_tok_a}"}).status_code == 200

    # 2. Logout all devices invalidates new_tok_a and new_cookie_a
    with TestClient(app) as c_out:
        out_res = c_out.post(
            "/auth/logout",
            json={"all_devices": True},
            headers={
                "Authorization": f"Bearer {new_tok_a}",
                "Cookie": f"{REFRESH_COOKIE_NAME}={new_cookie_a}",
            },
        )
        assert out_res.status_code == 200
        assert out_res.json()["all_devices"] is True

    db.refresh(target)
    assert target.token_version == 3
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {new_tok_a}"}).status_code == 401
    assert client.post("/auth/refresh", headers={"Cookie": f"{REFRESH_COOKIE_NAME}={new_cookie_a}"}).status_code == 401

    # 3. Superadmin reset-password revokes active session
    admin_login = client.post("/auth/login", json={"username": superadmin.username, "password": PASSWORD_PLAIN})
    admin_tok = admin_login.json()["access_token"]

    r3 = client.post("/auth/login", json={"username": target.username, "password": new_pwd_1})
    assert r3.status_code == 200
    tok_3 = r3.json()["access_token"]
    cookie_3 = _extract_refresh_cookie_value(r3)

    reset_admin_res = client.put(
        f"/api/admin/users/{target.id}/reset-password",
        json={"new_password": "AdminReset123!"},
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert reset_admin_res.status_code == 200
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {tok_3}"}).status_code == 401
    assert client.post("/auth/refresh", headers={"Cookie": f"{REFRESH_COOKIE_NAME}={cookie_3}"}).status_code == 401

    # 4. Self-service reset-password token also bumps token_version
    r4 = client.post("/auth/login", json={"username": target.username, "password": "AdminReset123!"})
    tok_4 = r4.json()["access_token"]
    target.reset_token = "reset_tok_abc123"
    target.reset_token_expires = utc_now() + timedelta(hours=1)
    db.commit()

    sr_res = client.post(
        "/auth/reset-password",
        json={"token": "reset_tok_abc123", "new_password": "SelfReset123!"},
    )
    assert sr_res.status_code == 200
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {tok_4}"}).status_code == 401

    # 5. Suspended user blocked at login, refresh, and bearer endpoints
    target.status = "suspended"
    db.commit()
    assert client.post("/auth/login", json={"username": target.username, "password": "SelfReset123!"}).status_code == 403
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {tok_4}"}).status_code == 403


def test_firebase_token_custom_claims_and_rtdb_rules_security_audit(client, db):
    passenger = _create_user(db, "fb_passenger")
    pending_driver = _create_user(db, "fb_pending_driver")
    approved_driver = _create_user(db, "fb_approved_driver")
    admin = _create_user(db, "fb_admin", is_admin=True, admin_role="superadmin")

    db.add_all([
        Vehicle(
            user_id=pending_driver.id,
            license_plate="PEND01",
            status=VehicleStatus.PENDING,
        ),
        Vehicle(
            user_id=approved_driver.id,
            license_plate="APPR01",
            status=VehicleStatus.APPROVED,
        ),
    ])
    db.commit()

    captured_calls: list[tuple[str, dict]] = []

    def fake_create_custom_token(uid: str, developer_claims: dict | None = None):
        captured_calls.append((uid, developer_claims or {}))
        return b"mock_firebase_custom_jwt"

    def _get_fb_claims(u: User) -> dict:
        tok = client.post("/auth/login", json={"username": u.username, "password": PASSWORD_PLAIN}).json()["access_token"]
        res = client.get("/auth/firebase-token", headers={"Authorization": f"Bearer {tok}"})
        assert res.status_code == 200
        body = res.json()
        assert body["token"] == "mock_firebase_custom_jwt"
        return body["claims"]

    with patch("backend.utils.firebase_init.init_firebase_app"), patch(
        "firebase_admin.auth.create_custom_token",
        side_effect=fake_create_custom_token,
    ):
        p_claims = _get_fb_claims(passenger)
        pd_claims = _get_fb_claims(pending_driver)
        ad_claims = _get_fb_claims(approved_driver)
        adm_claims = _get_fb_claims(admin)

    assert p_claims == {"user_id": passenger.id, "is_driver": False, "is_admin": False}
    assert pd_claims == {"user_id": pending_driver.id, "is_driver": False, "is_admin": False}
    assert ad_claims == {"user_id": approved_driver.id, "is_driver": True, "is_admin": False}
    assert adm_claims == {"user_id": admin.id, "is_driver": False, "is_admin": True}
    assert len(captured_calls) == 4
    assert captured_calls[2] == (str(approved_driver.id), ad_claims)

    # Validate restrictive firebase/database.rules.json
    rules_doc = load_rules(DEFAULT_RULES_PATH)
    rules = rules_doc["rules"]
    assert rules[".read"] is False
    assert rules[".write"] is False

    trips_active = rules["trips"]["active"]
    assert "is_driver === true" in trips_active[".read"]
    assert "is_admin === true" in trips_active[".read"]

    trip_node = trips_active["$trip_id"]
    assert trip_node[".write"] is False
    assert "auth.token.user_id" in trip_node[".read"]
    assert "is_driver === true" in trip_node["driver_location"][".write"]
    assert "driver_id" in trip_node["driver_location"][".write"]
    assert trip_node["offers"]["$driver_id"][".write"] is False
    assert rules["drivers"]["recent_settlements"]["$driver_id"][".write"] is False
    assert "is_driver === true" in rules["drivers"]["locations"]["$driver_id"][".write"]
