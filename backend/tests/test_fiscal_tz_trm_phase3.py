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
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database.connection import Base, get_db
import backend.database.models  # noqa: F401
from backend.database.models.exchange_rate import ExchangeRateConfig
from backend.database.models.merchant import Merchant
from backend.database.models.merchant_product import MerchantProduct
from backend.database.models.order import Order
from backend.database.models.product import Product
from backend.database.models.unilevel import UnilevelCommission
from backend.database.models.user import User
from backend.database.models.wallet_transfer import WalletTransfer
from backend.main import app
from backend.mlm.services.closing_service import _resolve_period_bounds
from backend.routers.auth import pwd_context
from backend.routers.wallet_modules.common import (
    _calculate_system_usage_fee_usd,
    compute_pending_releases_for_user,
)
from backend.schemas.order import OrderCreate, OrderItemCreate
from backend.services.exchange_rate_service import (
    ExchangeRateService,
    INTERNAL_RATE_KEY,
    MARKET_TRM_KEY,
)
from backend.services.order_service import create_order
from backend.utils.auth import ALGORITHM, SECRET_KEY
from backend.utils.timezone import BOGOTA_TZ, bogota_datetime_to_utc_naive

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
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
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
    is_admin: bool = False,
    admin_role: str | None = None,
    available_balance: float = 0.0,
    bank_balance: float = 0.0,
    verified_balance: float = 0.0,
    purchase_balance: float = 0.0,
    is_kyc_verified: bool = False,
    package_level: int = 1,
) -> User:
    u = User(
        name=username.title(),
        username=username,
        email=f"{username}@example.com",
        password="hashed_placeholder_password",
        transaction_pin=PIN_HASH,
        is_admin=is_admin,
        admin_role=admin_role,
        country="Colombia",
        status="active",
        available_balance=available_balance,
        bank_balance=bank_balance,
        verified_balance=verified_balance,
        purchase_balance=purchase_balance,
        is_kyc_verified=is_kyc_verified,
        package_level=package_level,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def test_p2p_closes_tax_and_kyc_bypass(client, db):
    unverified_sender = _create_user(
        db,
        "unverified_sender",
        available_balance=100.0,
        verified_balance=0.0,
        is_kyc_verified=False,
    )
    kyc_sender = _create_user(
        db,
        "kyc_sender",
        available_balance=600.0,
        verified_balance=35.0,
        is_kyc_verified=True,
    )
    recipient = _create_user(
        db,
        "p2p_receiver",
        available_balance=0.0,
        verified_balance=0.0,
        purchase_balance=0.0,
    )

    # 1. Unverified user cannot use source_wallet="bank" (default or explicit)
    r_unverified = client.post(
        "/api/wallet/transfer",
        json={"recipient_identifier": recipient.username, "amount": 10.0, "pin": "123456"},
        headers=_auth_header(unverified_sender),
    )
    assert r_unverified.status_code == 400
    assert "KYC" in r_unverified.json()["detail"]

    # 2. KYC user with $5 in bank and $600 in available_balance CANNOT convert available -> bank via P2P
    kyc_sender.verified_balance = 5.0
    db.commit()
    r_bypass = client.post(
        "/api/wallet/transfer",
        json={
            "recipient_identifier": recipient.username,
            "amount": 10.0,
            "pin": "123456",
            "source_wallet": "bank",
        },
        headers=_auth_header(kyc_sender),
    )
    assert r_bypass.status_code == 400
    db.refresh(kyc_sender)
    db.refresh(recipient)
    assert kyc_sender.verified_balance == 5.0
    assert kyc_sender.available_balance == 600.0
    assert recipient.verified_balance == 0.0

    # 3. release-status exposes strict verified vs consumption separation
    kyc_sender.verified_balance = 35.0
    db.commit()
    rel_status = client.get("/api/wallet/release-status", headers=_auth_header(kyc_sender))
    assert rel_status.status_code == 200
    body = rel_status.json()
    assert body["transferable_balance"] == 35.0
    assert body["consumption_transferable_balance"] == 600.0
    assert body["p2p_bank_requires_kyc"] is True

    # 4. Unverified (or KYC) user sending via source_wallet="consumption" debits available_balance
    #    and credits ONLY recipient.purchase_balance (Loyalty Bag, non-withdrawable)
    r_cons = client.post(
        "/api/wallet/transfer",
        json={
            "recipient_identifier": recipient.username,
            "amount": 20.0,
            "pin": "123456",
            "source_wallet": "consumption",
        },
        headers=_auth_header(unverified_sender),
    )
    assert r_cons.status_code == 200
    assert r_cons.json()["destination_wallet"] == "purchase_balance"
    db.refresh(unverified_sender)
    db.refresh(recipient)
    assert unverified_sender.available_balance == pytest.approx(80.0, rel=1e-4)
    assert recipient.purchase_balance == pytest.approx(20.0, rel=1e-4)
    assert recipient.verified_balance == 0.0

    # 5. Valid KYC bank transfer moves verified_balance -> verified_balance
    r_bank_ok = client.post(
        "/api/wallet/transfer",
        json={
            "recipient_identifier": recipient.username,
            "amount": 20.0,
            "pin": "123456",
            "source_wallet": "bank",
        },
        headers=_auth_header(kyc_sender),
    )
    assert r_bank_ok.status_code == 200
    assert r_bank_ok.json()["destination_wallet"] == "verified_balance"
    db.refresh(kyc_sender)
    db.refresh(recipient)
    assert kyc_sender.verified_balance == pytest.approx(15.0, rel=1e-4)
    assert recipient.verified_balance == pytest.approx(20.0, rel=1e-4)

    # 6. 24h daily limit ($600 USD) combines both "p2p" and "p2p_consumption"
    r_cons_bulk = client.post(
        "/api/wallet/transfer",
        json={
            "recipient_identifier": recipient.username,
            "amount": 575.0,
            "pin": "123456",
            "source_wallet": "consumption",
        },
        headers=_auth_header(kyc_sender),
    )
    assert r_cons_bulk.status_code == 200  # 20 + 575 = 595 <= 600
    r_cap_exceeded = client.post(
        "/api/wallet/transfer",
        json={
            "recipient_identifier": recipient.username,
            "amount": 10.0,
            "pin": "123456",
            "source_wallet": "bank",
        },
        headers=_auth_header(kyc_sender),
    )
    assert r_cap_exceeded.status_code == 400
    assert "600.00 USD" in r_cap_exceeded.json()["detail"]
    assert db.query(WalletTransfer).filter(WalletTransfer.transfer_type == "p2p_consumption").count() == 2


def test_america_bogota_cutoffs_and_release_windows(client, db):
    # Midnight 00:01 America/Bogota == 05:01 UTC
    assert bogota_datetime_to_utc_naive(2026, 12, 1, 0, 1, 0) == datetime(2026, 12, 1, 5, 1, 0)

    # Period bounds for 2026-12 align with 05:00 UTC (00:00 Colombia)
    period_str, start_dt, end_dt = _resolve_period_bounds("2026-12")
    assert period_str == "2026-12"
    assert start_dt == datetime(2026, 12, 1, 5, 0, 0)
    assert end_dt == datetime(2027, 1, 1, 5, 0, 0)

    user = _create_user(
        db,
        "tz_user",
        available_balance=100.0,
        verified_balance=50.0,
        is_kyc_verified=True,
    )
    # 04:30 UTC Dec 1 = 23:30 CO Nov 30 -> BEFORE 00:01 CO Dec 1 (eligible)
    db.add(
        UnilevelCommission(
            user_id=user.id,
            sale_amount=200.0,
            commission_amount=20.0,
            level=2,
            type="unilevel",
            created_at=datetime(2026, 12, 1, 4, 30, 0),
        )
    )
    # 05:10 UTC Dec 1 = 00:10 CO Dec 1 -> AFTER 00:01 CO Dec 1 (excluded until Jan 1)
    db.add(
        UnilevelCommission(
            user_id=user.id,
            sale_amount=300.0,
            commission_amount=30.0,
            level=2,
            type="unilevel",
            created_at=datetime(2026, 12, 1, 5, 10, 0),
        )
    )
    db.commit()

    rel = compute_pending_releases_for_user(
        db,
        user,
        now=datetime(2026, 12, 1, 0, 2, 0),
    )
    assert rel["pending_general"] == pytest.approx(20.0, rel=1e-4)

    headers = _auth_header(user)
    # Day 6 at 22:00 CO (already Day 7 03:00 UTC) -> still active in Colombia
    day6_co = datetime(2026, 12, 6, 22, 0, 0, tzinfo=BOGOTA_TZ)
    with patch("backend.routers.wallet_modules.balances.now_bogota", return_value=day6_co):
        st_open = client.get("/api/wallet/withdrawal-status", headers=headers)
        assert st_open.status_code == 200
        assert st_open.json()["active_window"] is True

        wd_ok = client.post(
            "/api/wallet/withdraw",
            json={"amount": 15.0, "payment_info": "Bancolombia", "pin": "123456"},
            headers=headers,
        )
        assert wd_ok.status_code == 200

    # Day 2 at 22:00 CO (already Day 3 03:00 UTC) -> closed in Colombia (day 2)
    day2_co = datetime(2026, 12, 2, 22, 0, 0, tzinfo=BOGOTA_TZ)
    with patch("backend.routers.wallet_modules.balances.now_bogota", return_value=day2_co):
        st_closed = client.get("/api/wallet/withdrawal-status", headers=headers)
        assert st_closed.status_code == 200
        assert st_closed.json()["active_window"] is False

        wd_fail = client.post(
            "/api/wallet/withdraw",
            json={"amount": 15.0, "payment_info": "Bancolombia", "pin": "123456"},
            headers=headers,
        )
        assert wd_fail.status_code == 400
        assert "día 2" in wd_fail.json()["detail"]


def test_exchange_rate_service_rbac_and_dynamic_propagation(client, db):
    regular = _create_user(db, "rate_regular")
    country_admin = _create_user(db, "rate_admin", is_admin=True, admin_role="country_admin")
    superadmin = _create_user(db, "rate_super", is_admin=True, admin_role="superadmin")

    # 1. GET defaults
    r_get = client.get("/api/exchange-rates")
    assert r_get.status_code == 200
    assert r_get.json()["internal_tei_cop"] == 4500.0
    assert r_get.json()["market_trm_cop"] == 4500.0

    # 2. RBAC enforcement on PUT
    assert (
        client.put(
            "/api/exchange-rates",
            json={"internal_tei_cop": 4000.0},
            headers=_auth_header(regular),
        ).status_code
        == 403
    )
    assert (
        client.put(
            "/api/exchange-rates",
            json={"internal_tei_cop": 4000.0},
            headers=_auth_header(country_admin),
        ).status_code
        == 403
    )
    assert (
        client.put(
            "/api/exchange-rates",
            json={"internal_tei_cop": -100.0},
            headers=_auth_header(superadmin),
        ).status_code
        == 422
    )

    # 3. Superadmin updates internal TEI rate to 4000.0 and market TRM to 4250.0
    r_put = client.put(
        "/api/exchange-rates",
        json={"internal_tei_cop": 4000.0, "market_trm_cop": 4250.0},
        headers=_auth_header(superadmin),
    )
    assert r_put.status_code == 200
    assert r_put.json()["internal_tei_cop"] == 4000.0
    assert r_put.json()["market_trm_cop"] == 4250.0
    assert ExchangeRateService.get_internal_rate(db) == 4000.0

    # Tiered fee adapts dynamically: $50 USD * 4000 = $200,000 COP (<= 200k => $0 fee)
    # whereas $50 USD * 4500 = $225,000 COP (> 200k => $0.50 fee)
    assert _calculate_system_usage_fee_usd(50.0, exchange_rate=4000.0) == 0.0
    assert _calculate_system_usage_fee_usd(50.0, exchange_rate=4500.0) == 0.50

    rel_st = client.get("/api/wallet/release-status", headers=_auth_header(regular))
    assert rel_st.status_code == 200
    assert rel_st.json()["exchange_rate_cop"] == 4000.0

    # 4. Dynamic propagation across upgrade.py, order_service.py, and stores.py
    upgrader = _create_user(db, "rate_upgrader", package_level=1, available_balance=100.0)
    up_res = client.post(
        "/api/upgrade/purchase",
        json={"target_level": 2, "payment_method": "external"},
        headers=_auth_header(upgrader),
    )
    assert up_res.status_code == 200
    up_order = db.query(Order).filter(Order.id == up_res.json()["order_id"]).first()
    # cost_cop = 490160 - 257000 = 233160; 233160 / 4000 = 58.29
    assert up_order.total_usd == pytest.approx(round(233160.0 / 4000.0, 2), rel=1e-4)

    cop_product = Product(
        name="COP Only Product",
        description="Dynamic rate test",
        category="test",
        price_usd=0.0,
        price_local=40000.0,
        stock=10,
        active=True,
    )
    cop_product.pv = 1.0
    db.add(cop_product)
    db.commit()
    db.refresh(cop_product)

    order = create_order(
        db,
        OrderCreate(items=[OrderItemCreate(product_id=cop_product.id, quantity=1)], shipping_type="pickup"),
        upgrader,
    )
    assert order.total_usd == pytest.approx(10.0, rel=1e-4)

    # Store checkout loyalty_bag uses internal_tei_cop = 4000.0
    store_owner = _create_user(db, "rate_store_owner")
    store = Merchant(
        name="Rate Store",
        user_id=store_owner.id,
        is_virtual_store=True,
        is_approved_virtual_store=True,
        store_slug="rate-store",
        status="active",
        commission_margin=10.0,
    )
    db.add(store)
    db.commit()
    db.refresh(store)

    mp = MerchantProduct(merchant_id=store.id, name="Item 25k", price_cop=25000.0, stock=5, active=True)
    db.add(mp)
    buyer = _create_user(db, "rate_store_buyer", purchase_balance=20.0)
    db.commit()
    db.refresh(mp)

    chk = client.post(
        "/api/stores/rate-store/checkout",
        json={"items": [{"product_id": mp.id, "quantity": 1}], "payment_mode": "loyalty_bag", "pin": "123456"},
        headers=_auth_header(buyer),
    )
    assert chk.status_code == 200
    db.refresh(buyer)
    # 25000 + 15000 shipping = 40000 COP / 4000 = 10.0 USD -> 20.0 - 10.0 = 10.0
    assert buyer.purchase_balance == pytest.approx(10.0, rel=1e-4)

    # 5. POST /api/products/sync-trm updates market_trm_cop WITHOUT changing internal_tei_cop
    sync_res = client.post(
        "/api/products/sync-trm",
        json={"custom_trm": 4125.0},
        headers=_auth_header(superadmin),
    )
    assert sync_res.status_code == 200
    db.refresh(cop_product)
    assert cop_product.price_usd == pytest.approx(round(40000.0 / 4125.0, 2), rel=1e-4)

    r_after_sync = client.get("/api/exchange-rates")
    assert r_after_sync.status_code == 200
    assert r_after_sync.json()["market_trm_cop"] == 4125.0
    assert r_after_sync.json()["internal_tei_cop"] == 4000.0
    row_market = db.query(ExchangeRateConfig).filter_by(rate_key=MARKET_TRM_KEY).first()
    row_internal = db.query(ExchangeRateConfig).filter_by(rate_key=INTERNAL_RATE_KEY).first()
    assert row_market.rate_value == 4125.0
    assert row_market.source == "manual"
    assert row_internal.rate_value == 4000.0
