import os
import time
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

# Must be set before importing backend modules
os.environ["TESTING"] = "true"
os.environ["SECRET_KEY"] = "test_secret_key_for_phase1_security_suite_123456"
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["CRON_SECRET"] = "test_cron_secret_xyz"
os.environ["WOMPI_PUBLIC_KEY"] = "pub_test_phase1"
os.environ["WOMPI_INTEGRITY_SECRET"] = "int_test_phase1"

import pytest
from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database.connection import Base, get_db
from backend.database.models.compliance_record import ComplianceRecord
from backend.database.models.merchant import Merchant
from backend.database.models.merchant_product import MerchantProduct
from backend.database.models.order import Order
from backend.database.models.payment_transaction import PaymentTransaction
from backend.database.models.product import Product
from backend.database.models.transport import DriverCredit, Trip, TripStatus, Vehicle, VehicleStatus, VehicleType
from backend.database.models.user import User
from backend.main import app
from backend.mlm.services.payment_service import process_successful_payment
from backend.routers.kyc import _sign_kyc_doc
from backend.utils.auth import ALGORITHM, SECRET_KEY

TEST_ENGINE = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=TEST_ENGINE)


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


def _make_token(user: User, include_exp: bool = True, minutes: int = 60) -> str:
    payload = {
        "user_id": user.id,
        "sub": user.username or user.email,
        "is_admin": bool(user.is_admin),
        "admin_role": user.admin_role,
    }
    if include_exp:
        payload["exp"] = datetime.utcnow() + timedelta(minutes=minutes)
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def _auth_header(user: User) -> dict:
    return {"Authorization": f"Bearer {_make_token(user)}"}


def _create_user(
    db,
    username: str,
    *,
    is_admin: bool = False,
    admin_role: str | None = None,
    admin_country: str | None = None,
    country: str = "Colombia",
    status: str = "active",
    package_level: int = 1,
    document_id: str | None = None,
) -> User:
    user = User(
        name=username.title(),
        username=username,
        email=f"{username}@example.com",
        password="hashed_placeholder_password",
        is_admin=is_admin,
        admin_role=admin_role,
        admin_country=admin_country,
        country=country,
        status=status,
        package_level=package_level,
        document_id=document_id,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


# ==============================================================================
# 1. MLM, Pools, WebSocket, Allied Commerce, Merchant Cron & Debug Endpoints
# ==============================================================================


def test_privileged_endpoints_require_auth_and_roles(client, db):
    user = _create_user(db, "normal_user")
    other = _create_user(db, "other_user")
    user_headers = _auth_header(user)

    superadmin_post_cases = [
        ("/api/unilevel/calculate", {"seller_id": user.id, "sale_amount": 100.0, "max_levels": 3}),
        ("/api/binary-millionaire/join", {"user_id": user.id, "amount": 50.0}),
        (f"/api/binary/pre-register/{user.id}", {}),
        (f"/api/binary/activate-global/{user.id}", {}),
        ("/api/binary/run-expirations", {}),
        ("/api/binary/arrival", {"new_user_id": user.id}),
        ("/admin/pools/distribute-monthly", {}),
    ]
    for path, body in superadmin_post_cases:
        assert client.post(path, json=body).status_code in (401, 403), f"Anon should fail on {path}"
        assert client.post(path, json=body, headers=user_headers).status_code == 403, f"User should get 403 on {path}"

    admin_cases = [
        ("GET", "/admin/pools/status", None),
        ("POST", "/api/notificacion", {"message": "test"}),
        ("POST", "/api/allied-commerce/sync-merchants", {}),
        (
            "POST",
            "/api/allied-commerce/",
            {
                "name": "Aliado Test",
                "description": "Desc",
                "address": "Calle 1 # 2-3",
                "city": "Bogota",
                "country": "Colombia",
                "phone": "3001234567",
                "category": "Comercio",
            },
        ),
    ]
    for method, path, body in admin_cases:
        req_fn = getattr(client, method.lower())
        kwargs = {"json": body} if body is not None else {}
        assert req_fn(path, **kwargs).status_code in (401, 403), f"Anon should fail on {path}"
        assert req_fn(path, headers=user_headers, **kwargs).status_code == 403, f"User should get 403 on {path}"

    # IDOR checks: user cannot inspect other's MLM endpoints
    idor_paths = [
        f"/api/unilevel/status/{other.id}",
        f"/api/unilevel/stats/{other.id}",
        f"/api/unilevel/directs/{other.id}",
        f"/api/binary-millionaire/tree/{other.id}",
        f"/api/binary-millionaire/status/{other.id}",
        f"/api/binary/global/{other.id}",
        f"/api/forced-matrix/status/{other.id}",
    ]
    for path in idor_paths:
        assert client.get(path).status_code == 401, f"Anon should get 401 on {path}"
        assert client.get(path, headers=user_headers).status_code == 403, f"IDOR should return 403 on {path}"


def test_binary_arrival_blocks_path_traversal_and_debug_routes_removed(client, db):
    superadmin = _create_user(db, "super_bin", is_admin=True, admin_role="superadmin")
    res = client.post(
        "/api/binary/arrival",
        json={"new_user_id": superadmin.id, "plan_file": "../../etc/passwd"},
        headers=_auth_header(superadmin),
    )
    assert res.status_code == 400

    for removed_path in [
        "/api/forced-matrix/debug-matrix-state-v2",
        "/api/binary/debug/fix-commissions",
        "/api/binary/debug/map-users",
    ]:
        assert client.get(removed_path).status_code == 404


def test_merchant_escrow_cron_requires_valid_secret(client):
    assert client.post("/api/store/orders/cron/release-escrow").status_code == 403
    assert client.post(
        "/api/store/orders/cron/release-escrow",
        headers={"X-Cron-Secret": "wrong_secret"},
    ).status_code == 403
    ok = client.post(
        "/api/store/orders/cron/release-escrow",
        headers={"X-Cron-Secret": "test_cron_secret_xyz"},
    )
    assert ok.status_code == 200


# ==============================================================================
# 2. Wallet Cron Spoofing & Debug Endpoints
# ==============================================================================


def test_wallet_cron_rejects_spoofed_scheduler_headers(client, db):
    spoof = client.post(
        "/api/wallet/cron/process-releases",
        headers={
            "X-CloudScheduler": "true",
            "User-Agent": "Google-Cloud-Scheduler",
        },
    )
    assert spoof.status_code == 403

    valid = client.post(
        "/api/wallet/cron/process-releases",
        headers={"X-Cron-Secret": "test_cron_secret_xyz"},
    )
    assert valid.status_code == 200


def test_wallet_debug_endpoints_require_superadmin(client, db):
    user = _create_user(db, "wallet_user")
    country_admin = _create_user(db, "wallet_cadmin", is_admin=True, admin_role="country_admin", admin_country="Colombia")

    for actor in (user, country_admin):
        assert client.get("/api/wallet/check-duplicates?key=dummy", headers=_auth_header(actor)).status_code == 403
        assert client.post("/api/wallet/debug-fix-currency", headers=_auth_header(actor)).status_code == 403


# ==============================================================================
# 3. Negative / Zero / Extreme Quantities & Shipping OOM Prevention
# ==============================================================================


def test_negative_zero_and_extreme_quantities_rejected(client, db):
    user = _create_user(db, "shopper")
    merchant_owner = _create_user(db, "merch_owner")
    merchant = Merchant(
        name="Tienda Test",
        user_id=merchant_owner.id,
        is_virtual_store=True,
        is_approved_virtual_store=True,
        store_slug="tienda-test",
        status="active",
    )
    db.add(merchant)
    db.commit()
    db.refresh(merchant)

    mp = MerchantProduct(merchant_id=merchant.id, name="Camisa", price_cop=50000.0, stock=10, active=True)
    db.add(mp)
    db.commit()
    db.refresh(mp)

    headers = _auth_header(user)

    # Shipping OOM defense
    ship_res = client.post(
        "/api/shipping/calculate",
        json={"divipola_destino": "11001000", "items": [{"product_id": 1, "quantity": 100000000}]},
    )
    assert ship_res.status_code == 422

    # Order negative quantity defense
    order_res = client.post(
        "/api/orders/",
        json={"items": [{"product_id": 1, "quantity": -1}], "shipping_address": "Calle 1"},
        headers=headers,
    )
    assert order_res.status_code == 422

    # Store checkout zero / negative quantity defense
    for bad_qty in (0, -5):
        store_res = client.post(
            "/api/stores/tienda-test/checkout",
            json={"items": [{"product_id": mp.id, "quantity": bad_qty}], "payment_mode": "wallet"},
            headers=headers,
        )
        assert store_res.status_code == 422


# ==============================================================================
# 4. Payment Amount Integrity, Webhook Anti-Tamper & Idempotency
# ==============================================================================


def test_payment_amount_comes_from_order_and_webhook_checks_amount_and_idempotency(client, db):
    buyer = _create_user(db, "buyer_pay", country="Colombia")
    stranger = _create_user(db, "stranger_pay", country="Colombia")

    order = Order(
        user_id=buyer.id,
        total_cop=50000.0,
        total_usd=11.11,
        total_pv=5,
        status="pendiente",
        shipping_address="Calle 10 # 20-30",
        shipping_type="delivery",
    )
    db.add(order)
    db.commit()
    db.refresh(order)

    # Stranger cannot create payment or read Bre-B QR for buyer's order
    stranger_pay = client.post(
        "/api/payments/create",
        json={"order_id": order.id, "amount": 1.0, "currency": "COP", "provider": "wompi"},
        headers=_auth_header(stranger),
    )
    assert stranger_pay.status_code == 403
    assert client.get(f"/api/payments/breb/qr/{order.id}").status_code == 401
    assert client.get(f"/api/payments/breb/qr/{order.id}", headers=_auth_header(stranger)).status_code == 403

    # Client-supplied amount=1.0 is ignored in favor of authoritative order.total_cop=50000.0
    create_res = client.post(
        "/api/payments/create",
        json={"order_id": order.id, "amount": 1.0, "currency": "COP", "provider": "wompi"},
        headers=_auth_header(buyer),
    )
    assert create_res.status_code == 200
    body = create_res.json()
    assert body["provider_session"]["amount_in_cents"] == 5000000
    tx = db.query(PaymentTransaction).filter(PaymentTransaction.id == body["payment_id"]).first()
    assert tx is not None
    assert tx.amount == 50000.0

    # Webhook with tampered lower amount_in_cents=100 is rejected without confirming order
    with patch("backend.routers.payments.verify_wompi_signature", return_value=True), patch(
        "backend.mlm.services.payment_service.process_successful_payment"
    ) as mock_process:
        webhook_payload = {
            "event": "transaction.updated",
            "data": {
                "transaction": {
                    "id": "wompi-tamper-1",
                    "status": "APPROVED",
                    "amount_in_cents": 100,
                    "reference": f"TEI-{tx.id}",
                }
            },
            "timestamp": 1700000000,
            "signature": {"checksum": "abc", "properties": ["transaction.id", "transaction.status", "transaction.amount_in_cents"]},
        }
        wh_res = client.post("/api/payments/webhook", json=webhook_payload)
        assert wh_res.status_code == 200
        assert wh_res.json() == {"status": "rejected", "reason": "amount_mismatch"}
        mock_process.assert_not_called()

    # process_successful_payment is strictly idempotent
    with patch("backend.mlm.services.payment_service.emit_siigo_invoice"), patch(
        "backend.mlm.services.payment_service.notify_order_event"
    ), patch("backend.mlm.services.payment_service.generar_guia_interrapidisimo"):
        first_call = process_successful_payment(db, order.id, tx.id)
        assert first_call is True
        db.refresh(order)
        assert order.payment_confirmed_at is not None

        second_call = process_successful_payment(db, order.id, tx.id)
        assert second_call is False


# ==============================================================================
# 5. Upgrade "external" Payment Bypass Blocked
# ==============================================================================


def test_upgrade_external_payment_does_not_activate_package_immediately(client, db):
    user = _create_user(db, "upgrader", status="active", package_level=1)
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

    res = client.post(
        "/api/upgrade/purchase",
        json={"target_level": 2, "payment_method": "external"},
        headers=_auth_header(user),
    )
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "reservado"
    assert "order_id" in data

    db.refresh(user)
    assert user.package_level == 1

    created_order = db.query(Order).filter(Order.id == data["order_id"]).first()
    assert created_order is not None
    assert created_order.status == "reservado"


# ==============================================================================
# 6. Admin Privilege Escalation, Short-lived Impersonation & JWT exp
# ==============================================================================


def test_admin_privilege_boundaries_impersonation_and_jwt_exp(client, db):
    superadmin = _create_user(db, "boss_super", is_admin=True, admin_role="superadmin", country="Colombia")
    country_admin = _create_user(
        db, "col_admin", is_admin=True, admin_role="country_admin", admin_country="Colombia", country="Colombia"
    )
    target = _create_user(db, "normal_target", country="Colombia")

    # country_admin cannot reset superadmin password or transaction PIN
    pwd_res = client.put(
        f"/api/admin/users/{superadmin.id}/reset-password",
        json={"new_password": "hackedpassword123"},
        headers=_auth_header(country_admin),
    )
    assert pwd_res.status_code == 403

    pin_res = client.put(
        f"/api/admin/users/{superadmin.id}/reset-transaction-pin",
        json={"new_pin": "654321"},
        headers=_auth_header(country_admin),
    )
    assert pin_res.status_code == 403

    # Impersonation issues short-lived token (<= 35 min) with impersonated_by claim
    imp_res = client.post(
        f"/api/admin/users/{target.id}/impersonate",
        headers=_auth_header(superadmin),
    )
    assert imp_res.status_code == 200
    imp_token = imp_res.json()["access_token"]
    claims = jwt.decode(imp_token, SECRET_KEY, algorithms=[ALGORITHM])
    assert claims["impersonated_by"] == superadmin.id
    assert claims["user_id"] == target.id
    assert "exp" in claims
    assert claims["exp"] <= time.time() + 35 * 60

    # JWT missing exp is rejected with 401
    token_no_exp = _make_token(target, include_exp=False)
    me_res = client.get("/auth/me", headers={"Authorization": f"Bearer {token_no_exp}"})
    assert me_res.status_code == 401


# ==============================================================================
# 7. TEI RIDE Security Controls
# ==============================================================================


def test_tei_ride_price_counteroffer_cancel_rating_and_cash_credit(client, db):
    passenger = _create_user(db, "rider_p")
    driver = _create_user(db, "rider_d")
    vehicle = Vehicle(
        user_id=driver.id,
        type=VehicleType.MOTO,
        brand="Yamaha",
        model="FZ",
        year=2023,
        color="Negra",
        license_plate="XYZ99A",
        status=VehicleStatus.APPROVED,
        is_active=True,
    )
    db.add(vehicle)
    db.commit()
    db.refresh(vehicle)

    # Normal user cannot approve vehicles
    assert (
        client.post(
            f"/api/transport/admin/vehicle/{vehicle.id}/approve?action=approve",
            headers=_auth_header(passenger),
        ).status_code
        == 403
    )

    # Negative proposed_price rejected with 422
    neg_trip = client.post(
        "/api/transport/trip",
        json={
            "vehicle_type_requested": "moto",
            "origin_lat": 4.6,
            "origin_lon": -74.08,
            "origin_address": "Origen",
            "destination_lat": 4.65,
            "destination_lon": -74.06,
            "destination_address": "Destino",
            "distance_km": 5.0,
            "proposed_price": -1000.0,
            "payment_method": "cash",
        },
        headers=_auth_header(passenger),
    )
    assert neg_trip.status_code == 422

    # accept_trip rejects counter_offer
    searching_trip = Trip(
        passenger_id=passenger.id,
        vehicle_type_requested=VehicleType.MOTO,
        origin_lat=4.6,
        origin_lon=-74.08,
        origin_address="A",
        destination_lat=4.65,
        destination_lon=-74.06,
        destination_address="B",
        distance_km=5.0,
        proposed_price=15000.0,
        payment_method="cash",
        status=TripStatus.SEARCHING,
    )
    db.add(searching_trip)
    db.commit()
    db.refresh(searching_trip)

    fake_fb = MagicMock()
    with patch("backend.routers.transport.firebase_db", fake_fb):
        counter_res = client.post(
            "/api/transport/trip/accept",
            json={"trip_id": searching_trip.id, "counter_offer": 25000.0},
            headers=_auth_header(driver),
        )
        assert counter_res.status_code == 400

    # Passenger cannot cancel IN_PROGRESS trip
    in_prog_trip = Trip(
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
        proposed_price=15000.0,
        final_price=15000.0,
        platform_fee=1500.0,
        driver_earnings=13500.0,
        payment_method="cash",
        status=TripStatus.IN_PROGRESS,
    )
    db.add(in_prog_trip)
    db.commit()
    db.refresh(in_prog_trip)

    with patch("backend.routers.transport.firebase_db", fake_fb):
        cancel_in_prog = client.post(
            f"/api/transport/trip/{in_prog_trip.id}/cancel",
            headers=_auth_header(passenger),
        )
        assert cancel_in_prog.status_code == 400

    # Duplicate rating blocked
    done_trip = Trip(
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
        proposed_price=15000.0,
        final_price=15000.0,
        platform_fee=1500.0,
        driver_earnings=13500.0,
        payment_method="cash",
        status=TripStatus.COMPLETED,
    )
    db.add(done_trip)
    db.commit()
    db.refresh(done_trip)

    r1 = client.post(
        f"/api/transport/trip/{done_trip.id}/rate",
        json={"stars": 5, "comment": "Excelente"},
        headers=_auth_header(passenger),
    )
    assert r1.status_code == 200
    r2 = client.post(
        f"/api/transport/trip/{done_trip.id}/rate",
        json={"stars": 5, "comment": "Otra vez"},
        headers=_auth_header(passenger),
    )
    assert r2.status_code == 400

    # Cash trip cancel by driver reverts DriverCredit.used_commission_cop instead of inflating available_balance
    driver.available_balance = 0.0
    credit = DriverCredit(
        driver_id=driver.id,
        credit_type="startup_50k",
        principal_cop=50000.0,
        principal_usd=12.5,
        status="active",
        used_commission_cop=2000.0,
    )
    cash_trip = Trip(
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
        proposed_price=20000.0,
        final_price=20000.0,
        platform_fee=2000.0,
        driver_earnings=18000.0,
        payment_method="cash",
        status=TripStatus.ASSIGNED,
    )
    db.add(credit)
    db.add(cash_trip)
    db.commit()
    db.refresh(credit)
    db.refresh(cash_trip)

    with patch("backend.routers.transport.firebase_db", fake_fb):
        cancel_cash = client.post(
            f"/api/transport/trip/{cash_trip.id}/cancel",
            headers=_auth_header(driver),
        )
        assert cancel_cash.status_code == 200

    db.refresh(credit)
    db.refresh(driver)
    assert credit.used_commission_cop == 0.0
    assert (driver.available_balance or 0.0) == 0.0


# ==============================================================================
# 8. KYC Upload Validation, Expiring Signed URLs, CSP Headers & Self-Approval
# ==============================================================================


def test_kyc_magic_bytes_signed_url_expiry_headers_and_self_approval_block(client, db):
    country_admin = _create_user(
        db, "kyc_cadmin", is_admin=True, admin_role="country_admin", admin_country="Colombia", country="Colombia"
    )
    applicant = _create_user(db, "kyc_applicant", country="Colombia")

    # HTML disguised as PDF must be rejected with 400
    valid_img = b"\xff\xd8\xff\xe0" + b"0" * 32
    html_payload = b"<html><script>alert(1)</script></html>"
    upload_res = client.post(
        "/api/kyc/validate",
        headers=_auth_header(applicant),
        data={"compliance_data": '{"country": "Colombia"}'},
        files={
            "rut": ("rut.pdf", html_payload, "application/pdf"),
            "cedula": ("cedula.jpg", valid_img, "image/jpeg"),
            "bank_certificate": ("bank.pdf", b"%PDF-1.4 mock", "application/pdf"),
            "profile_photo": ("photo.jpg", valid_img, "image/jpeg"),
        },
    )
    assert upload_res.status_code == 400

    # Create ComplianceRecord for signed document serving and self-approval check
    record = ComplianceRecord(
        user_id=country_admin.id,
        country="Colombia",
        status="pending",
        rut_file_bytes=b"%PDF-1.4 valid pdf content",
        rut_filename='rut_"evil".pdf',
        rut_mime_type="application/pdf",
    )
    db.add(record)
    db.commit()
    db.refresh(record)

    # Expired signed link -> 403
    expired_exp = int(time.time()) - 60
    expired_sig = _sign_kyc_doc(record.id, "rut", expired_exp)
    expired_res = client.get(f"/api/kyc/document/{record.id}/rut?exp={expired_exp}&sig={expired_sig}")
    assert expired_res.status_code == 403

    # Valid signed link -> 200 + strict sandbox CSP and nosniff
    valid_exp = int(time.time()) + 300
    valid_sig = _sign_kyc_doc(record.id, "rut", valid_exp)
    doc_res = client.get(f"/api/kyc/document/{record.id}/rut?exp={valid_exp}&sig={valid_sig}")
    assert doc_res.status_code == 200
    assert doc_res.headers.get("content-security-policy") == "default-src 'none'; frame-ancestors 'none'; sandbox"
    assert doc_res.headers.get("x-content-type-options") == "nosniff"
    assert doc_res.headers.get("content-type") == "application/pdf"

    # country_admin cannot approve own KYC record
    self_approve_res = client.post(
        f"/api/kyc/admin/approve/{record.id}",
        headers=_auth_header(country_admin),
        json={
            "full_name_cedula": "Admin Self",
            "document_id_rut": "123456789",
            "address": "Calle 1",
            "department": "Cundinamarca",
            "city": "Bogota",
            "bank_name": "Bancolombia",
            "bank_account_type": "Ahorros",
            "bank_account_number": "1234567890",
            "apply_retefuente": True,
            "retefuente_rate": 6.0,
            "apply_reteica": False,
            "reteica_rate": 0.0,
        },
    )
    assert self_approve_res.status_code == 403


# ==============================================================================
# 9. Firebase Initialization from Secret Manager JSON Environment Variable
# ==============================================================================


def test_firebase_init_uses_env_json_secret(monkeypatch):
    from backend.utils import firebase_init

    dummy_creds = '{"type": "service_account", "project_id": "test-proj"}'
    monkeypatch.setenv("FIREBASE_CREDENTIALS_JSON", dummy_creds)

    mock_cert = MagicMock(return_value="mock-cred-obj")
    mock_init = MagicMock()

    with patch.object(firebase_init.firebase_admin, "_apps", {}), patch.object(
        firebase_init.credentials, "Certificate", mock_cert
    ), patch.object(firebase_init.firebase_admin, "initialize_app", mock_init):
        assert firebase_init.init_firebase_app() is True

    mock_cert.assert_called_once_with({"type": "service_account", "project_id": "test-proj"})
    mock_init.assert_called_once_with(
        "mock-cred-obj",
        options={"databaseURL": firebase_init.FIREBASE_DATABASE_URL},
    )


# ==============================================================================
# 10. KYC Gemini 4 Hydrogen -> Neon Fallback, Header Auth & Thinking Config
# ==============================================================================


def test_kyc_gemini_model_order_headers_and_fallback(monkeypatch):
    from backend.services import kyc_ai_service

    monkeypatch.setenv("GEMINI_API_KEY", "dummy_test_gemini_key")
    monkeypatch.delenv("GEMINI_KYC_MODELS", raising=False)

    calls = []

    class FakeResponse:
        def __init__(self, status_code, body):
            self.status_code = status_code
            self._body = body
            self.text = str(body)

        def json(self):
            return self._body

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def post(self, url, json=None, headers=None):
            calls.append((url, json, headers))
            if len(calls) == 1:
                return FakeResponse(429, {"error": {"code": 429, "message": "Rate limit"}})
            return FakeResponse(
                200,
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"thought": True, "text": "thinking..."},
                                    {"text": '{"valid": true, "details": {"rut_nit": "123"}, "reason": "OK"}'},
                                ]
                            }
                        }
                    ]
                },
            )

    with patch.object(kyc_ai_service.httpx, "Client", FakeClient):
        result = kyc_ai_service.validate_documents_with_gemini(
            (b"%PDF-1.4", "application/pdf"),
            (b"\xff\xd8\xff", "image/jpeg"),
            (b"%PDF-1.4", "application/pdf"),
            {},
        )

    assert result["valid"] is True
    assert result["details"]["rut_nit"] == "123"
    assert len(calls) == 2

    first_url, first_json, first_headers = calls[0]
    second_url, second_json, second_headers = calls[1]
    assert first_url.endswith("/models/gemini-4-hydrogen:generateContent")
    assert "?key=" not in first_url
    assert second_url.endswith("/models/gemini-4-neon:generateContent")
    assert "?key=" not in second_url
    assert first_headers.get("x-goog-api-key") == "dummy_test_gemini_key"
    assert second_headers.get("x-goog-api-key") == "dummy_test_gemini_key"
    assert first_json["generationConfig"]["responseMimeType"] == "application/json"
    assert first_json["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "LOW"
    assert second_json["generationConfig"]["responseMimeType"] == "application/json"
    assert second_json["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "LOW"
