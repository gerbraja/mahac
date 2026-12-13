import os
from datetime import datetime, timedelta
from unittest.mock import patch
from backend.utils.timezone import utc_now

os.environ["TESTING"] = "true"
os.environ["SECRET_KEY"] = "test_secret_key_for_phase1_security_suite_123456"
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["CRON_SECRET"] = "test_cron_secret_xyz"

import pytest
from fastapi.testclient import TestClient
from jose import jwt
from passlib.hash import bcrypt as bcrypt_hasher
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database.connection import Base, get_db
import backend.database.models  # noqa: F401
from backend.database.models.exchange_rate import ExchangeRateConfig
from backend.database.models.global_pool import GlobalPool
from backend.database.models.merchant import Merchant
from backend.database.models.monthly_closing_run import MonthlyClosingRun
from backend.database.models.order import Order
from backend.database.models.order_item import OrderItem
from backend.database.models.payment_transaction import PaymentTransaction
from backend.database.models.product import Product
from backend.database.models.unilevel import UnilevelCommission, UnilevelMember
from backend.database.models.user import User
from backend.main import app
from backend.mlm.services.payment_service import process_successful_payment
from backend.routers.auth import pwd_context
from backend.services.background_tasks import start_background_tasks
from backend.services.exchange_rate_service import MARKET_TRM_KEY
from backend.utils.auth import ALGORITHM, SECRET_KEY
from backend.utils.rate_limit import limiter, reset_rate_limiter
from backend.utils.timezone import BOGOTA_TZ

TEST_ENGINE = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=TEST_ENGINE)

PIN_HASH = pwd_context.hash("123456")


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
    reset_rate_limiter()
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        limiter.enabled = False
        reset_rate_limiter()
        app.dependency_overrides.clear()


def _auth_header(user: User) -> dict:
    token = jwt.encode(
        {
            "user_id": user.id,
            "sub": user.username or user.email,
            "is_admin": bool(user.is_admin),
            "admin_role": user.admin_role,
            "exp": utc_now() + timedelta(minutes=60),
        },
        SECRET_KEY,
        algorithm=ALGORITHM,
    )
    return {"Authorization": f"Bearer {token}"}


def _create_user(
    db,
    username: str,
    *,
    password_hash: str | None = None,
    is_admin: bool = False,
    admin_role: str | None = None,
    admin_country: str | None = None,
    status: str = "active",
    document_id: str | None = "1020304050",
) -> User:
    u = User(
        name=username.title(),
        username=username,
        email=f"{username}@example.com",
        password=password_hash or pwd_context.hash("Secret123!"),
        transaction_pin=PIN_HASH,
        is_admin=is_admin,
        admin_role=admin_role,
        admin_country=admin_country,
        country="Colombia",
        status=status,
        document_id=document_id,
        referral_code=username,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def test_rate_limiting_enforces_429_and_isolates_forwarded_ips(client, db):
    user = _create_user(db, "rl_user")
    _create_user(db, "rl_target")
    headers = _auth_header(user)

    limiter.enabled = True
    reset_rate_limiter()

    # 1. Login: 10/minute from same IP -> 11th returns 429
    ip1 = {"X-Forwarded-For": "203.0.113.10"}
    for _ in range(10):
        res = client.post(
            "/auth/login",
            json={"username": "rl_user", "password": "wrong"},
            headers=ip1,
        )
        assert res.status_code == 401
    limited_login = client.post(
        "/auth/login",
        json={"username": "rl_user", "password": "wrong"},
        headers=ip1,
    )
    assert limited_login.status_code == 429

    # Different X-Forwarded-For IP is isolated and still allowed
    ip2 = {"X-Forwarded-For": "203.0.113.11"}
    ok_other_ip = client.post(
        "/auth/login",
        json={"username": "rl_user", "password": "Secret123!"},
        headers=ip2,
    )
    assert ok_other_ip.status_code == 200

    # 2. Forgot-password: 5/minute
    ip3 = {"X-Forwarded-For": "203.0.113.12"}
    with patch("backend.routers.auth.send_password_reset_email"):
        for _ in range(5):
            r = client.post(
                "/auth/forgot-password",
                json={"email": "nobody@example.com"},
                headers=ip3,
            )
            assert r.status_code == 200
        r_429 = client.post(
            "/auth/forgot-password",
            json={"email": "nobody@example.com"},
            headers=ip3,
        )
        assert r_429.status_code == 429

    # 3. Lookup user: 20/minute
    ip4 = {"X-Forwarded-For": "203.0.113.13"}
    for _ in range(20):
        r = client.get(
            "/api/wallet/lookup_user?query=rl_target",
            headers={**headers, **ip4},
        )
        assert r.status_code == 200
    assert (
        client.get(
            "/api/wallet/lookup_user?query=rl_target",
            headers={**headers, **ip4},
        ).status_code
        == 429
    )

    # 4. Media upload: 15/minute
    ip5 = {"X-Forwarded-For": "203.0.113.14"}
    png_bytes = b"\x89PNG\r\n\x1a\n0000"
    for _ in range(15):
        r = client.post(
            "/api/media/upload",
            files={"file": ("tiny.png", png_bytes, "image/png")},
            headers={**headers, **ip5},
        )
        assert r.status_code == 200
    assert (
        client.post(
            "/api/media/upload",
            files={"file": ("tiny.png", png_bytes, "image/png")},
            headers={**headers, **ip5},
        ).status_code
        == 429
    )


def test_auth_password_72_char_consistency_and_bcrypt_auto_upgrade(client, db):
    pwd_72 = "A" * 72
    argon_user = _create_user(db, "argon72", password_hash=pwd_context.hash(pwd_72))

    # Argon2 verifies exact length: 72-char + suffix MUST fail instead of being silently truncated!
    bad_extra = client.post(
        "/auth/login",
        json={"username": "argon72", "password": pwd_72 + "EXTRA"},
    )
    assert bad_extra.status_code == 401

    good_72 = client.post(
        "/auth/login",
        json={"username": "argon72", "password": pwd_72},
    )
    assert good_72.status_code == 200

    # change-password must also reject pwd_72 + "EXTRA" as current_password, and reject > 72 byte new_password
    argon_headers = _auth_header(argon_user)
    bad_cp_cur = client.put(
        "/auth/change-password",
        json={"current_password": pwd_72 + "EXTRA", "new_password": "NewPassword1!"},
        headers=argon_headers,
    )
    assert bad_cp_cur.status_code == 401

    bad_cp_len = client.put(
        "/auth/change-password",
        json={"current_password": pwd_72, "new_password": "B" * 73},
        headers=argon_headers,
    )
    assert bad_cp_len.status_code == 400

    # Multi-byte UTF-8 > 72 bytes (e.g. 40 * 'ñ' = 80 bytes) rejected consistently on register & change-password
    bad_utf8 = client.put(
        "/auth/change-password",
        json={"current_password": pwd_72, "new_password": "ñ" * 40},
        headers=argon_headers,
    )
    assert bad_utf8.status_code == 400

    with patch("backend.routers.auth.send_welcome_email"):
        bad_reg = client.post(
            "/auth/register",
            json={
                "first_name": "Test",
                "last_name": "User",
                "email": "utf8reg@example.com",
                "username": "utf8reg1",
                "password": "ñ" * 40,
                "confirm_password": "ñ" * 40,
                "referral_code": "argon72",
                "gender": "M",
                "document_id": "99887766",
                "birth_date": "1990-01-01",
                "phone": "3001234567",
                "address": "Calle 1",
                "city": "Bogota",
                "province": "Cundinamarca",
                "postal_code": "110111",
                "country": "Colombia",
            },
        )
        assert bad_reg.status_code == 400

    # Legacy bcrypt user logs in -> auto-upgraded to Argon2 in DB
    legacy_pwd = "LegacyPass123!"
    legacy_hash = bcrypt_hasher.hash(legacy_pwd)
    assert legacy_hash.startswith("$2")
    legacy_user = _create_user(db, "legacy_bcrypt", password_hash=legacy_hash)

    res_legacy = client.post(
        "/auth/login",
        json={"username": "legacy_bcrypt", "password": legacy_pwd},
    )
    assert res_legacy.status_code == 200
    db.refresh(legacy_user)
    assert legacy_user.password.startswith("$argon2")


def test_process_successful_payment_idempotency_across_webhooks_and_admin_endpoints(client, db):
    superadmin = _create_user(db, "idem_super", is_admin=True, admin_role="superadmin")
    grand_sponsor = _create_user(db, "idem_grand")
    sponsor = _create_user(db, "idem_sponsor")
    buyer = _create_user(db, "idem_buyer", status="pre-affiliate")
    buyer.referred_by_id = sponsor.id
    manual_target = _create_user(db, "idem_manual", status="pre-affiliate")

    g_node = UnilevelMember(user_id=grand_sponsor.id, level=0)
    db.add(g_node)
    db.commit()
    db.refresh(g_node)
    s_node = UnilevelMember(user_id=sponsor.id, sponsor_id=g_node.id, level=1)
    db.add(s_node)
    db.commit()
    db.refresh(s_node)
    b_node = UnilevelMember(user_id=buyer.id, sponsor_id=s_node.id, level=2)
    db.add(b_node)
    db.commit()

    prod = Product(
        name="Paquete Test Idem",
        category="Franquicia",
        price_usd=100.0,
        price_local=450000.0,
        pv=100,
        stock=20,
        active=True,
        is_activation=True,
        package_level=2,
    )
    db.add(prod)
    db.commit()
    db.refresh(prod)

    # Order 1: Two distinct PaymentTransactions + distinct event_ids hitting Wompi webhook
    order1 = Order(
        user_id=buyer.id,
        total_usd=100.0,
        total_cop=450000.0,
        total_pv=100,
        status="reservado",
        shipping_type="delivery",
    )
    db.add(order1)
    db.commit()
    db.refresh(order1)
    db.add(
        OrderItem(
            order_id=order1.id,
            product_id=prod.id,
            product_name=prod.name,
            quantity=1,
            subtotal_usd=100.0,
            subtotal_cop=450000.0,
            subtotal_pv=100,
        )
    )
    tx1 = PaymentTransaction(order_id=order1.id, provider="wompi", amount=450000.0, status="pending")
    tx2 = PaymentTransaction(order_id=order1.id, provider="wompi", amount=450000.0, status="pending")
    tx3 = PaymentTransaction(order_id=order1.id, provider="wompi", amount=450000.0, status="pending")
    db.add_all([tx1, tx2, tx3])
    db.commit()
    db.refresh(tx1)
    db.refresh(tx2)
    db.refresh(tx3)

    with patch("backend.routers.payments.verify_wompi_signature", return_value=True), patch(
        "backend.mlm.services.payment_service.emit_siigo_invoice"
    ), patch("backend.mlm.services.payment_service.notify_order_event"), patch(
        "backend.mlm.services.payment_service.generar_guia_interrapidisimo"
    ):
        wh1 = client.post(
            "/api/payments/webhook",
            json={
                "event": "evt_wompi_1",
                "data": {
                    "transaction": {
                        "id": "wompi-1",
                        "status": "APPROVED",
                        "amount_in_cents": 45000000,
                        "reference": f"TEI-{tx1.id}",
                    }
                },
                "timestamp": 1700000001,
                "signature": {
                    "checksum": "abc",
                    "properties": ["transaction.id", "transaction.status", "transaction.amount_in_cents"],
                },
            },
        )
        assert wh1.status_code == 200
        db.refresh(order1)
        assert order1.payment_confirmed_at is not None
        assert order1.status == "en_preparacion"

        comm_count_after_first = db.query(UnilevelCommission).count()
        pool_after_first = db.query(GlobalPool).filter_by(name="Master Pool").first()
        assert pool_after_first is not None
        assert pool_after_first.total_accumulated == pytest.approx(1.0, rel=1e-4)

        # Second APPROVED webhook with DIFFERENT event_id & tx2 must NOT duplicate commissions!
        wh2 = client.post(
            "/api/payments/webhook",
            json={
                "event": "evt_wompi_2",
                "data": {
                    "transaction": {
                        "id": "wompi-2",
                        "status": "APPROVED",
                        "amount_in_cents": 45000000,
                        "reference": f"TEI-{tx2.id}",
                    }
                },
                "timestamp": 1700000002,
                "signature": {
                    "checksum": "abc",
                    "properties": ["transaction.id", "transaction.status", "transaction.amount_in_cents"],
                },
            },
        )
        assert wh2.status_code == 200
        assert db.query(UnilevelCommission).count() == comm_count_after_first
        db.refresh(pool_after_first)
        assert pool_after_first.total_accumulated == pytest.approx(1.0, rel=1e-4)

        # Direct call returns False on already-confirmed order
        assert process_successful_payment(db, order1.id, tx1.id) is False

        # Late DECLINED webhook on tx3 must NOT overwrite confirmed order back to 'failed'
        wh3_declined = client.post(
            "/api/payments/webhook",
            json={
                "event": "evt_wompi_3",
                "data": {
                    "transaction": {
                        "id": "wompi-3",
                        "status": "DECLINED",
                        "amount_in_cents": 45000000,
                        "reference": f"TEI-{tx3.id}",
                    }
                },
                "timestamp": 1700000003,
                "signature": {
                    "checksum": "abc",
                    "properties": ["transaction.id", "transaction.status", "transaction.amount_in_cents"],
                },
            },
        )
        assert wh3_declined.status_code == 200
        db.refresh(order1)
        assert order1.status == "en_preparacion"

    # Admin confirm-payment & approve-payment reject already-confirmed order with 409
    super_headers = _auth_header(superadmin)
    assert client.post(f"/api/orders/{order1.id}/confirm-payment", headers=super_headers).status_code == 409
    tx4 = PaymentTransaction(order_id=order1.id, provider="bank", amount=450000.0, status="pending")
    db.add(tx4)
    db.commit()
    db.refresh(tx4)
    assert client.post(f"/api/admin/approve-payment/{tx4.id}", headers=super_headers).status_code == 409

    # manual activate-user creates order in 'reservado' so process_successful_payment sets payment_confirmed_at & activates
    with patch("backend.mlm.services.payment_service.emit_siigo_invoice"), patch(
        "backend.mlm.services.payment_service.notify_order_event"
    ), patch("backend.mlm.services.payment_service.generar_guia_interrapidisimo"):
        act_res = client.post(
            "/api/admin/activate-user",
            json={"user_identifier": manual_target.username, "package_id": prod.id},
            headers=super_headers,
        )
        assert act_res.status_code == 200
        manual_order = db.query(Order).filter(Order.id == act_res.json()["order_id"]).first()
        db.refresh(manual_target)
        assert manual_order.status == "en_preparacion"
        assert manual_order.payment_confirmed_at is not None
        assert manual_target.status == "active"
        assert manual_target.package_level == 2

    # update_order_status from reservado -> completado seals payment_confirmed_at so confirm-payment cannot double-pay
    order_status_flow = Order(
        user_id=buyer.id,
        total_usd=50.0,
        total_cop=225000.0,
        total_pv=50,
        status="reservado",
        shipping_type="delivery",
    )
    db.add(order_status_flow)
    db.commit()
    db.refresh(order_status_flow)
    db.add(
        OrderItem(
            order_id=order_status_flow.id,
            product_id=prod.id,
            product_name=prod.name,
            quantity=1,
            subtotal_usd=50.0,
            subtotal_cop=225000.0,
            subtotal_pv=50,
        )
    )
    db.commit()

    st_res = client.put(
        f"/api/orders/{order_status_flow.id}/status",
        json={"status": "completado", "tracking_number": "GUIA-999"},
        headers=super_headers,
    )
    assert st_res.status_code == 200
    db.refresh(order_status_flow)
    assert order_status_flow.payment_confirmed_at is not None
    assert client.post(f"/api/orders/{order_status_flow.id}/confirm-payment", headers=super_headers).status_code == 409


def test_cloud_scheduler_cron_endpoints_and_disabled_in_memory_loops(client, db):
    # In-memory background loops disabled by default (ENABLE_IN_MEMORY_CRONS unset)
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("ENABLE_IN_MEMORY_CRONS", None)
        assert start_background_tasks() == []

    regular = _create_user(db, "cron_user")
    country_admin = _create_user(
        db, "cron_cadmin", is_admin=True, admin_role="country_admin", admin_country="Colombia"
    )
    superadmin = _create_user(db, "cron_super", is_admin=True, admin_role="superadmin")

    # Auth enforcement on /api/cron/*
    for path in (
        "/api/cron/sync-trm",
        "/api/cron/sync-allied-commerces",
        "/api/cron/monthly-fiscal-closing",
    ):
        assert client.post(path).status_code == 403
        assert (
            client.post(
                path,
                headers={"X-CloudScheduler": "true", "User-Agent": "Google-Cloud-Scheduler"},
            ).status_code
            == 403
        )
        assert client.post(path, headers={"X-Cron-Secret": "wrong"}).status_code == 403
        assert client.post(path, headers=_auth_header(regular)).status_code == 403
        assert client.post(path, headers=_auth_header(country_admin)).status_code == 403

    cron_headers = {"X-Cron-Secret": "test_cron_secret_xyz"}
    super_headers = _auth_header(superadmin)

    # 1. sync-trm updates Product.price_usd and market_trm_cop
    p = Product(
        name="Prod Cron TRM",
        category="General",
        price_usd=10.0,
        price_local=41800.0,
        pv=5,
        stock=5,
        active=True,
    )
    db.add(p)
    db.commit()
    db.refresh(p)

    trm_res = client.post(
        "/api/cron/sync-trm",
        json={"force": True, "custom_trm": 4180.0},
        headers=cron_headers,
    )
    assert trm_res.status_code == 200
    assert trm_res.json()["status"] == "completed"
    assert trm_res.json()["trm"] == 4180.0
    db.refresh(p)
    assert p.price_usd == pytest.approx(10.0, rel=1e-4)
    rate_row = db.query(ExchangeRateConfig).filter_by(rate_key=MARKET_TRM_KEY).first()
    assert rate_row is not None and rate_row.rate_value == 4180.0

    # 2. sync-allied-commerces accepts superadmin & cron secret
    m = Merchant(
        name="Aliado Cron",
        user_id=regular.id,
        category="Restaurante",
        address="Cra 10",
        city="Bogota",
        country="Colombia",
        status="active",
    )
    db.add(m)
    db.commit()
    with patch(
        "backend.routers.allied_commerce.get_coordinates_from_address",
        return_value=(4.65, -74.05),
    ):
        allied_res = client.post("/api/cron/sync-allied-commerces", headers=super_headers)
    assert allied_res.status_code == 200
    assert allied_res.json()["status"] == "completed"

    # 3. monthly-fiscal-closing skips when not last day of month in Bogota
    non_last_day = datetime(2026, 12, 15, 23, 5, 0, tzinfo=BOGOTA_TZ)
    with patch("backend.services.background_tasks.now_bogota", return_value=non_last_day):
        skip_res = client.post("/api/cron/monthly-fiscal-closing", headers=cron_headers)
        assert skip_res.status_code == 200
        assert skip_res.json()["status"] == "skipped"
        assert skip_res.json()["reason"] == "not_last_day_of_month"

    # Runs on last day of month in Bogota and blocks duplicate YYYY-MM with 409
    last_day = datetime(2026, 12, 31, 23, 1, 0, tzinfo=BOGOTA_TZ)
    with patch("backend.services.background_tasks.now_bogota", return_value=last_day), patch(
        "backend.services.fiscal_closing_service.emit_consolidated_monthly_invoice"
    ):
        ok_res = client.post("/api/cron/monthly-fiscal-closing", headers=cron_headers)
        assert ok_res.status_code == 200
        assert ok_res.json()["status"] == "completed"
        assert ok_res.json()["period"] == "2026-12"
        assert (
            db.query(MonthlyClosingRun)
            .filter_by(closing_type="fiscal_monthly_closing", period="2026-12", status="completed")
            .count()
            == 1
        )

        dup_res = client.post("/api/cron/monthly-fiscal-closing", headers=cron_headers)
        assert dup_res.status_code == 409
