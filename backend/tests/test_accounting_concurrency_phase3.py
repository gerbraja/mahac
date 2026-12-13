import os
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch
from backend.utils.timezone import utc_now

os.environ["TESTING"] = "true"
os.environ["SECRET_KEY"] = "test_secret_key_for_phase1_security_suite_123456"
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["CRON_SECRET"] = "test_cron_secret_xyz"

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database.connection import Base, get_db
from backend.database.models.global_pool import (
    GlobalPool,
    GlobalPoolDistribution,
    GlobalPoolPayout,
)
from backend.database.models.merchant import Merchant
from backend.database.models.merchant_order import MerchantOrder, MerchantOrderStatus
from backend.database.models.merchant_product import MerchantProduct
from backend.database.models.monthly_closing_run import MonthlyClosingRun
from backend.database.models.order import Order
from backend.database.models.payment_request import PaymentRequest
from backend.database.models.product import Product
from backend.database.models.qualified_rank import QualifiedRank, UserQualifiedRank
from backend.database.models.transport import Trip, TripStatus, VehicleType
from backend.database.models.unilevel import UnilevelCommission, UnilevelMember
from backend.database.models.user import User
from backend.database.models.wallet import WalletHistory
from backend.main import app
from backend.mlm.services.closing_service import (
    ClosingAlreadyExecutedError,
    process_global_pool,
    process_monthly_closing,
)
from backend.routers.auth import pwd_context
from backend.routers.mlm import run_monthly_closing
from backend.routers.wallet_modules.common import compute_pending_releases_for_user
from backend.utils.auth import ALGORITHM, SECRET_KEY
from backend.utils.timezone import now_bogota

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
    with_pin: bool = True,
    package_level: int = 1,
    referred_by_id: int | None = None,
) -> User:
    u = User(
        name=username.title(),
        username=username,
        email=f"{username}@example.com",
        password="hashed_placeholder_password",
        transaction_pin=PIN_HASH if with_pin else None,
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
        referred_by_id=referred_by_id,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def test_wallet_summary_is_strictly_read_only_and_release_plus_cron_are_idempotent(client, db):
    now = now_bogota()
    cutoff_eligible_dt = datetime(now.year, now.month, 1, 0, 0, 10)

    user = _create_user(
        db,
        "readonly_user",
        available_balance=100.0,
        bank_balance=0.0,
        verified_balance=0.0,
        is_kyc_verified=True,
    )
    db.add(
        UnilevelCommission(
            user_id=user.id,
            sale_amount=250.0,
            commission_amount=25.0,
            level=2,
            type="unilevel",
            created_at=cutoff_eligible_dt,
        )
    )
    db.commit()

    headers = _auth_header(user)
    s1 = client.get("/api/wallet/summary", headers=headers)
    s2 = client.get("/api/wallet/summary", headers=headers)
    assert s1.status_code == 200 and s2.status_code == 200
    assert s1.json()["bank_balance"] == 0.0
    assert s1.json()["available_balance"] == 100.0
    assert s1.json()["pending_release_to_vault"] == 25.0

    db.refresh(user)
    assert user.bank_balance == 0.0
    assert user.available_balance == 100.0

    # Explicit POST /api/wallet/release moves 25.0 once
    rel1 = client.post("/api/wallet/release", json={"confirm": True}, headers=headers)
    assert rel1.status_code == 200
    assert rel1.json()["released_amount"] == 25.0
    db.refresh(user)
    assert user.bank_balance == 25.0
    assert user.available_balance == 75.0
    assert user.released_general == 25.0

    # Immediate repeat does not double release
    rel2 = client.post("/api/wallet/release", json={"confirm": True}, headers=headers)
    assert rel2.status_code == 400

    # Add a second general commission eligible for cutoff and run cron twice -> idempotent
    db.add(
        UnilevelCommission(
            user_id=user.id,
            sale_amount=150.0,
            commission_amount=15.0,
            level=2,
            type="unilevel",
            created_at=cutoff_eligible_dt,
        )
    )
    db.commit()

    cron_headers = {"X-Cron-Secret": "test_cron_secret_xyz"}
    c1 = client.post("/api/wallet/cron/process-releases", headers=cron_headers)
    assert c1.status_code == 200
    assert c1.json()["users_released_to_vault"] == 1
    assert c1.json()["users_auto_transferred_to_bank"] == 1

    db.refresh(user)
    verified_after_first_cron = user.verified_balance
    assert user.available_balance == 60.0
    assert user.bank_balance == 0.0
    assert user.released_general == 40.0
    assert verified_after_first_cron > 0.0

    c2 = client.post("/api/wallet/cron/process-releases", headers=cron_headers)
    assert c2.status_code == 200
    assert c2.json()["users_released_to_vault"] == 0
    assert c2.json()["users_auto_transferred_to_bank"] == 0
    db.refresh(user)
    assert user.verified_balance == verified_after_first_cron
    assert user.available_balance == 60.0


def test_p2p_transfer_and_pos_approve_require_pin_lockout_and_pos_idempotency(client, db):
    sender = _create_user(
        db,
        "p2p_sender",
        verified_balance=50.0,
        available_balance=40.0,
        is_kyc_verified=True,
    )
    recipient = _create_user(db, "p2p_recipient", available_balance=5.0, verified_balance=0.0)
    sender_headers = _auth_header(sender)

    # Missing PIN rejected
    no_pin = client.post(
        "/api/wallet/transfer",
        json={"recipient_identifier": recipient.username, "amount": 10.0, "pin": ""},
        headers=sender_headers,
    )
    assert no_pin.status_code == 400

    # 3 wrong PINs trigger 24h lock
    for expected_code in (401, 401, 403):
        bad = client.post(
            "/api/wallet/transfer",
            json={"recipient_identifier": recipient.username, "amount": 10.0, "pin": "000000"},
            headers=sender_headers,
        )
        assert bad.status_code == expected_code

    # Valid PIN cannot bypass active 24h lock
    locked_try = client.post(
        "/api/wallet/transfer",
        json={"recipient_identifier": recipient.username, "amount": 10.0, "pin": "123456"},
        headers=sender_headers,
    )
    assert locked_try.status_code == 403

    # Expire lock in DB and retry with valid PIN -> succeeds
    sender.pin_locked_until = utc_now() - timedelta(minutes=1)
    db.commit()
    ok = client.post(
        "/api/wallet/transfer",
        json={"recipient_identifier": recipient.username, "amount": 10.0, "pin": "123456"},
        headers=sender_headers,
    )
    assert ok.status_code == 200
    db.refresh(sender)
    db.refresh(recipient)
    assert sender.verified_balance == 40.0
    assert recipient.verified_balance == 10.0

    # POS approval requires PIN and is idempotent
    req = PaymentRequest(merchant_id=recipient.id, customer_id=sender.id, amount=10.0, status="pending")
    db.add(req)
    db.commit()
    db.refresh(req)

    pos_bad = client.post(
        f"/api/wallet/pos/approve/{req.id}",
        json={"pin": ""},
        headers=sender_headers,
    )
    assert pos_bad.status_code == 400

    pos_ok = client.post(
        f"/api/wallet/pos/approve/{req.id}",
        json={"pin": "123456"},
        headers=sender_headers,
    )
    assert pos_ok.status_code == 200
    pos_repeat = client.post(
        f"/api/wallet/pos/approve/{req.id}",
        json={"pin": "123456"},
        headers=sender_headers,
    )
    assert pos_repeat.status_code == 404
    db.refresh(sender)
    db.refresh(recipient)
    assert sender.available_balance == 30.0
    assert recipient.available_balance == 13.0  # 5.0 + 8.0 net (20% default commission)


def test_store_checkout_requires_pin_for_wallet_modes_and_handles_stock_atomically(client, db):
    buyer = _create_user(
        db,
        "store_buyer",
        purchase_balance=50.0,
        verified_balance=50.0,
        available_balance=50.0,
    )
    merchant_owner = _create_user(db, "store_owner", available_balance=50.0)
    store = Merchant(
        name="Tienda Segura",
        user_id=merchant_owner.id,
        is_virtual_store=True,
        is_approved_virtual_store=True,
        store_slug="tienda-segura",
        status="active",
        commission_margin=10.0,
    )
    db.add(store)
    db.commit()
    db.refresh(store)

    p1 = MerchantProduct(merchant_id=store.id, name="Prod 1", price_cop=30000.0, stock=5, active=True)
    p2 = MerchantProduct(merchant_id=store.id, name="Prod 2", price_cop=15000.0, stock=3, active=True)
    db.add_all([p1, p2])
    db.commit()
    db.refresh(p1)
    db.refresh(p2)

    headers = _auth_header(buyer)

    # escrow without PIN fails cleanly
    no_pin = client.post(
        "/api/stores/tienda-segura/checkout",
        json={"items": [{"product_id": p1.id, "quantity": 1}], "payment_mode": "escrow"},
        headers=headers,
    )
    assert no_pin.status_code == 400

    # Cumulative duplicate product_id exceeding stock fails and rolls back stock
    over_stock = client.post(
        "/api/stores/tienda-segura/checkout",
        json={
            "items": [
                {"product_id": p2.id, "quantity": 2},
                {"product_id": p1.id, "quantity": 1},
                {"product_id": p2.id, "quantity": 2},
            ],
            "payment_mode": "escrow",
            "pin": "123456",
        },
        headers=headers,
    )
    assert over_stock.status_code == 400
    db.refresh(p1)
    db.refresh(p2)
    assert p1.stock == 5 and p2.stock == 3

    # Valid escrow order with PIN succeeds
    ok_escrow = client.post(
        "/api/stores/tienda-segura/checkout",
        json={
            "items": [
                {"product_id": p2.id, "quantity": 2},
                {"product_id": p1.id, "quantity": 1},
            ],
            "payment_mode": "escrow",
            "pin": "123456",
        },
        headers=headers,
    )
    assert ok_escrow.status_code == 200
    db.refresh(p1)
    db.refresh(p2)
    db.refresh(buyer)
    assert p1.stock == 4 and p2.stock == 1
    assert buyer.purchase_balance < 50.0

    # loyalty_bag also requires PIN
    no_pin_loyalty = client.post(
        "/api/stores/tienda-segura/checkout",
        json={"items": [{"product_id": p1.id, "quantity": 1}], "payment_mode": "loyalty_bag"},
        headers=headers,
    )
    assert no_pin_loyalty.status_code == 400
    ok_loyalty = client.post(
        "/api/stores/tienda-segura/checkout",
        json={"items": [{"product_id": p1.id, "quantity": 1}], "payment_mode": "loyalty_bag", "pin": "123456"},
        headers=headers,
    )
    assert ok_loyalty.status_code == 200

    # direct_cod does NOT require buyer PIN
    ok_cod = client.post(
        "/api/stores/tienda-segura/checkout",
        json={"items": [{"product_id": p2.id, "quantity": 1}], "payment_mode": "direct_cod"},
        headers=headers,
    )
    assert ok_cod.status_code == 200
    db.refresh(merchant_owner)
    assert merchant_owner.available_balance < 50.0
    assert db.query(WalletHistory).filter_by(user_id=buyer.id, transaction_type="purchase").count() == 2
    assert db.query(WalletHistory).filter_by(user_id=merchant_owner.id, transaction_type="commission_fee").count() == 1


def test_upgrade_wallet_requires_pin_while_external_remains_reserved(client, db):
    user = _create_user(db, "upg_pin_user", available_balance=200.0, package_level=1)
    pkg2 = Product(
        name="Franquicia Digital 2",
        category="Franquicia",
        price_usd=108.92,
        price_local=490160.0,
        pv=3,
        stock=50,
        active=True,
        is_upgrade=True,
        package_level=2,
    )
    db.add(pkg2)
    db.commit()

    headers = _auth_header(user)
    missing_pin = client.post(
        "/api/upgrade/purchase",
        json={"target_level": 2, "payment_method": "wallet"},
        headers=headers,
    )
    assert missing_pin.status_code == 400

    wrong_pin = client.post(
        "/api/upgrade/purchase",
        json={"target_level": 2, "payment_method": "wallet", "pin": "999999"},
        headers=headers,
    )
    assert wrong_pin.status_code == 401

    ext_res = client.post(
        "/api/upgrade/purchase",
        json={"target_level": 2, "payment_method": "external"},
        headers=headers,
    )
    assert ext_res.status_code == 200
    assert ext_res.json()["status"] == "reservado"

    ok_res = client.post(
        "/api/upgrade/purchase",
        json={"target_level": 2, "payment_method": "wallet", "pin": "123456"},
        headers=headers,
    )
    assert ok_res.status_code == 200
    assert ok_res.json()["new_level"] == 2
    db.refresh(user)
    assert user.package_level == 2
    assert user.available_balance < 200.0


def test_finish_trip_and_merchant_escrow_cron_are_idempotent(client, db):
    passenger = _create_user(db, "trip_pax")
    driver = _create_user(db, "trip_drv", available_balance=0.0)
    trip = Trip(
        passenger_id=passenger.id,
        driver_id=driver.id,
        vehicle_type_requested=VehicleType.MOTO,
        origin_lat=4.6,
        origin_lon=-74.08,
        origin_address="A",
        destination_lat=4.65,
        destination_lon=-74.06,
        destination_address="B",
        distance_km=5.0,
        proposed_price=45000.0,
        final_price=45000.0,
        platform_fee=4500.0,
        driver_earnings=40500.0,
        payment_method="tei_bank",
        status=TripStatus.IN_PROGRESS,
    )
    db.add(trip)
    db.commit()
    db.refresh(trip)

    fake_fb = MagicMock()
    with patch("backend.routers.transport.firebase_db", fake_fb):
        r1 = client.post(f"/api/transport/trip/{trip.id}/finish", headers=_auth_header(driver))
        assert r1.status_code == 200
        r2 = client.post(f"/api/transport/trip/{trip.id}/finish", headers=_auth_header(driver))
        assert r2.status_code == 400

    db.refresh(driver)
    assert driver.available_balance == pytest.approx(9.0, rel=1e-4)

    merchant_owner = _create_user(db, "escrow_merch_owner", available_balance=0.0)
    buyer = _create_user(db, "escrow_buyer")
    merchant = Merchant(
        name="Escrow Store",
        user_id=merchant_owner.id,
        is_virtual_store=True,
        is_approved_virtual_store=True,
        store_slug="escrow-store",
        status="active",
        commission_margin=10.0,
    )
    db.add(merchant)
    db.commit()
    db.refresh(merchant)

    past = utc_now() - timedelta(hours=1)
    mo_escrow = MerchantOrder(
        user_id=buyer.id,
        merchant_id=merchant.id,
        payment_mode="escrow",
        total_amount_cop=90000.0,
        shipping_cost_cop=0.0,
        commission_amount_cop=9000.0,
        status=MerchantOrderStatus.delivered_pending_release,
        release_at=past,
    )
    mo_loyalty = MerchantOrder(
        user_id=buyer.id,
        merchant_id=merchant.id,
        payment_mode="loyalty_bag",
        total_amount_cop=45000.0,
        shipping_cost_cop=0.0,
        commission_amount_cop=4500.0,
        status=MerchantOrderStatus.delivered_pending_release,
        release_at=past,
    )
    db.add_all([mo_escrow, mo_loyalty])
    db.commit()

    cron_headers = {"X-Cron-Secret": "test_cron_secret_xyz"}
    res1 = client.post("/api/store/orders/cron/release-escrow", headers=cron_headers)
    assert res1.status_code == 200
    assert "2 pedidos liberados" in res1.json()["message"]

    res2 = client.post("/api/store/orders/cron/release-escrow", headers=cron_headers)
    assert res2.status_code == 200
    assert "0 pedidos liberados" in res2.json()["message"]

    db.refresh(merchant_owner)
    # 81000 / 4500 + 40500 / 4500 = 18.0 + 9.0 = 27.0 USD
    assert merchant_owner.available_balance == pytest.approx(27.0, rel=1e-4)
    assert db.query(WalletHistory).filter_by(user_id=merchant_owner.id, transaction_type="escrow_release").count() == 2


def test_monthly_closing_unifies_wallet_summary_excludes_crypto_and_blocks_duplicate_period(client, db):
    now = now_bogota()
    period_str = now.strftime("%Y-%m")
    in_month_dt = datetime(now.year, now.month, 1, 12, 0, 0)

    superadmin = _create_user(db, "closing_super", is_admin=True, admin_role="superadmin")
    sponsor = _create_user(db, "closing_sponsor", available_balance=0.0, is_kyc_verified=True)
    member = _create_user(db, "closing_member")

    sponsor_node = UnilevelMember(user_id=sponsor.id, level=0)
    db.add(sponsor_node)
    db.commit()
    db.refresh(sponsor_node)

    member_node = UnilevelMember(user_id=member.id, sponsor_id=sponsor_node.id, level=1)
    db.add(member_node)
    db.commit()

    db.add(
        UnilevelCommission(
            user_id=member.id,
            sale_amount=1000.0,
            commission_amount=100.0,
            level=1,
            type="unilevel",
            created_at=in_month_dt,
        )
    )
    db.commit()

    # run_monthly_closing now requires superadmin
    with pytest.raises(HTTPException) as exc_non_admin:
        run_monthly_closing(db=db, current_user=sponsor)
    assert exc_non_admin.value.status_code == 403

    res = client.post("/api/admin/trigger-monthly-closing", headers=_auth_header(superadmin))
    assert res.status_code == 200
    assert len(res.json()["details"]) == 1

    db.refresh(sponsor)
    assert sponsor.available_balance == pytest.approx(50.0, rel=1e-4)
    assert sponsor.crypto_balance == pytest.approx(10.0, rel=1e-4)

    # /api/wallet/summary sees matching_monthly_closing; before next month's day-01 cutoff it is not yet releasable
    summary = client.get("/api/wallet/summary", headers=_auth_header(sponsor))
    assert summary.status_code == 200
    body = summary.json()
    assert body["earnings_by_source"]["matching_bonus"]["total"] == pytest.approx(50.0, rel=1e-4)
    assert body["pending_release_to_vault"] == 0.0

    # At next month's day-01 cutoff, compute_pending_releases_for_user releases only 50.0 matching (excludes 10.0 crypto_bonus)
    next_year = now.year + 1 if now.month == 12 else now.year
    next_month = 1 if now.month == 12 else now.month + 1
    next_cutoff = datetime(next_year, next_month, 1, 0, 5, 0)
    sponsor.available_balance = 100.0
    rel_next = compute_pending_releases_for_user(db, sponsor, now=next_cutoff)
    assert rel_next["total_available_to_release"] == pytest.approx(50.0, rel=1e-4)
    db.refresh(sponsor)

    # Repeat triggers in same YYYY-MM return 409 and service raises ClosingAlreadyExecutedError
    dup_admin = client.post("/api/admin/trigger-monthly-closing", headers=_auth_header(superadmin))
    assert dup_admin.status_code == 409
    with pytest.raises(HTTPException) as exc_dup_mlm:
        run_monthly_closing(db=db, current_user=superadmin)
    assert exc_dup_mlm.value.status_code == 409
    with pytest.raises(ClosingAlreadyExecutedError):
        process_monthly_closing(db, period=period_str)


def test_global_pool_creates_real_payouts_shows_in_summary_and_blocks_duplicate_period(client, db):
    now = now_bogota()
    superadmin = _create_user(db, "pool_super", is_admin=True, admin_role="superadmin")
    diamond_user = _create_user(db, "pool_diamond", available_balance=0.0)

    rank = QualifiedRank(name="Diamante", matrix_id_required=100000, reward_amount=0.0)
    db.add(rank)
    db.commit()
    db.refresh(rank)

    db.add(UserQualifiedRank(user_id=diamond_user.id, rank_id=rank.id))
    db.add(
        Order(
            user_id=diamond_user.id,
            total_usd=250.0,
            total_cop=1000000.0,
            total_pv=1000,
            status="paid",
            created_at=datetime(now.year, now.month, 1, 12, 0, 0),
        )
    )
    db.add(GlobalPool(name="Master Pool", total_accumulated=500.0, current_balance=500.0))
    db.commit()

    # Run process_global_pool for historical period 2026-11 and current period via endpoint
    hist_period = "2026-11" if now.strftime("%Y-%m") != "2026-11" else "2026-10"
    pool_res = process_global_pool(db, period=now.strftime("%Y-%m"))
    assert pool_res["pool_amount"] == pytest.approx(100.0, rel=1e-4)
    assert len(pool_res["distributions"]) == 1
    assert pool_res["distributions"][0]["amount_per_user"] == pytest.approx(7.0, rel=1e-4)

    assert db.query(GlobalPoolDistribution).count() == 1
    assert db.query(GlobalPoolPayout).count() == 1
    assert db.query(MonthlyClosingRun).filter_by(closing_type="global_pool", period=now.strftime("%Y-%m")).count() == 1

    summary = client.get("/api/wallet/summary", headers=_auth_header(diamond_user))
    assert summary.status_code == 200
    assert summary.json()["earnings_by_source"]["global_pool"]["total"] == pytest.approx(7.0, rel=1e-4)

    # Second run for the same YYYY-MM period is blocked both in service and admin endpoints
    with pytest.raises(ClosingAlreadyExecutedError):
        process_global_pool(db, period=now.strftime("%Y-%m"))
    assert client.post("/api/admin/trigger-global-pool", headers=_auth_header(superadmin)).status_code == 409
    assert client.post("/admin/pools/distribute-monthly", headers=_auth_header(superadmin)).status_code == 409

    # Running an unexecuted period (hist_period) works cleanly without GlobalPoolCommission error
    hist_res = process_global_pool(db, period=hist_period)
    assert hist_res["period"] == hist_period
