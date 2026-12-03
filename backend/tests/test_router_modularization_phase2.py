import os
import warnings
from datetime import datetime, timedelta

os.environ.setdefault("TESTING", "true")
os.environ.setdefault("SECRET_KEY", "test_secret_key_for_phase1_security_suite_123456")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import pytest
from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database.connection import Base, get_db
from backend.database.models.user import User
from backend.main import app
from backend.utils.auth import ALGORITHM, SECRET_KEY

EXPECTED_ADMIN_ROUTES = {
    (("POST",), "/api/admin/activate-user"),
    (("POST",), "/api/admin/approve-payment/{payment_id}"),
    (("GET",), "/api/admin/crm/clean-test-orders"),
    (("POST",), "/api/admin/crm/clean-test-orders"),
    (("GET",), "/api/admin/crm/data"),
    (("GET",), "/api/admin/dashboard-stats"),
    (("GET",), "/api/admin/expenses"),
    (("POST",), "/api/admin/expenses"),
    (("DELETE",), "/api/admin/expenses/{expense_id}"),
    (("POST",), "/api/admin/fiscal-closing/execute"),
    (("GET",), "/api/admin/fiscal-closing/preview"),
    (("POST",), "/api/admin/fix-balance"),
    (("POST",), "/api/admin/fix-matrix-positioning"),
    (("POST",), "/api/admin/fix-millionaire-pv"),
    (("GET",), "/api/admin/honor-ranks"),
    (("POST",), "/api/admin/honor-ranks"),
    (("GET",), "/api/admin/honor-ranks/users"),
    (("DELETE",), "/api/admin/honor-ranks/{rank_id}"),
    (("PUT",), "/api/admin/honor-ranks/{rank_id}"),
    (("POST",), "/api/admin/manual-bonus"),
    (("GET",), "/api/admin/merchants-directory/"),
    (("POST",), "/api/admin/merchants-directory/"),
    (("GET",), "/api/admin/merchants-directory/applications"),
    (("DELETE",), "/api/admin/merchants-directory/{merchant_id}"),
    (("PUT",), "/api/admin/merchants-directory/{merchant_id}"),
    (("POST",), "/api/admin/merchants-directory/{merchant_id}/approve"),
    (("POST",), "/api/admin/merchants-directory/{merchant_id}/approve-virtual-store"),
    (("POST",), "/api/admin/merchants-directory/{merchant_id}/generate-token"),
    (("POST",), "/api/admin/merchants-directory/{merchant_id}/reject-virtual-store"),
    (("GET",), "/api/admin/merchants/invoices"),
    (("POST",), "/api/admin/merchants/invoices/pay_period"),
    (("POST",), "/api/admin/migrate-matrix-registrations"),
    (("GET",), "/api/admin/pending-payments"),
    (("GET",), "/api/admin/qualified-ranks"),
    (("POST",), "/api/admin/qualified-ranks"),
    (("GET",), "/api/admin/qualified-ranks/users"),
    (("DELETE",), "/api/admin/qualified-ranks/{rank_id}"),
    (("PUT",), "/api/admin/qualified-ranks/{rank_id}"),
    (("DELETE",), "/api/admin/reject-payment/{payment_id}"),
    (("GET",), "/api/admin/reports/accounting"),
    (("GET",), "/api/admin/reports/active-packages"),
    (("GET",), "/api/admin/reports/country-ranking"),
    (("GET",), "/api/admin/reports/country-stats"),
    (("GET",), "/api/admin/reports/dashboard-stats"),
    (("GET",), "/api/admin/reports/dashboard-stats-legacy"),
    (("GET",), "/api/admin/reports/income-local-vs-intl"),
    (("GET",), "/api/admin/reports/income-vs-commissions"),
    (("GET",), "/api/admin/reports/monthly-earnings"),
    (("GET",), "/api/admin/reports/network-growth"),
    (("GET",), "/api/admin/reports/taxes"),
    (("GET",), "/api/admin/reports/top-products"),
    (("GET",), "/api/admin/reports/withholdings"),
    (("POST",), "/api/admin/reports/withholdings/clean-october-tests"),
    (("DELETE",), "/api/admin/reports/withholdings/{record_id}"),
    (("POST",), "/api/admin/schema-update-emergency"),
    (("POST",), "/api/admin/schema-update-orders-2026"),
    (("GET",), "/api/admin/sponsorship-commissions"),
    (("PUT",), "/api/admin/sponsorship-commissions/{commission_id}/status"),
    (("GET",), "/api/admin/supplier-orders"),
    (("POST",), "/api/admin/supplier-orders/archive"),
    (("POST",), "/api/admin/trigger-global-pool"),
    (("POST",), "/api/admin/trigger-monthly-closing"),
    (("GET",), "/api/admin/users"),
    (("GET",), "/api/admin/users/stats/countries"),
    (("DELETE",), "/api/admin/users/{user_id}"),
    (("PUT",), "/api/admin/users/{user_id}"),
    (("POST",), "/api/admin/users/{user_id}/impersonate"),
    (("PUT",), "/api/admin/users/{user_id}/kyc"),
    (("PUT",), "/api/admin/users/{user_id}/reset-password"),
    (("PUT",), "/api/admin/users/{user_id}/reset-transaction-pin"),
    (("GET",), "/api/admin/withdrawals"),
    (("POST",), "/api/admin/withdrawals/batch-approve"),
    (("POST",), "/api/admin/withdrawals/{request_id}/approve"),
    (("POST",), "/api/admin/withdrawals/{request_id}/reject"),
}

EXPECTED_WALLET_ROUTES = {
    (("GET",), "/api/wallet/check-duplicates"),
    (("POST",), "/api/wallet/cron/cleanup-history"),
    (("POST",), "/api/wallet/cron/process-releases"),
    (("POST",), "/api/wallet/debug-fix-currency"),
    (("GET",), "/api/wallet/debug-inspector"),
    (("POST",), "/api/wallet/debug-migrate-product"),
    (("GET",), "/api/wallet/fix-bank-zero"),
    (("GET",), "/api/wallet/fix-duplicates"),
    (("GET",), "/api/wallet/fix-millionaire-currency"),
    (("GET",), "/api/wallet/lookup_user"),
    (("POST",), "/api/wallet/pay-order"),
    (("POST",), "/api/wallet/pos/approve/{req_id}"),
    (("GET",), "/api/wallet/pos/pending"),
    (("POST",), "/api/wallet/pos/reject/{req_id}"),
    (("POST",), "/api/wallet/pos/request"),
    (("GET",), "/api/wallet/pos/status/{req_id}"),
    (("POST",), "/api/wallet/release"),
    (("GET",), "/api/wallet/release-status"),
    (("GET",), "/api/wallet/summary"),
    (("GET",), "/api/wallet/sync-balance"),
    (("POST",), "/api/wallet/transfer"),
    (("POST",), "/api/wallet/transfer-to-bank"),
    (("GET",), "/api/wallet/transfers/history"),
    (("POST",), "/api/wallet/withdraw"),
    (("GET",), "/api/wallet/withdrawal-status"),
    (("GET",), "/api/wallet/withholding/certificate/{year}"),
    (("GET",), "/api/wallet/withholding/history"),
}

EXPECTED_TRANSPORT_ROUTES = {
    (("GET",), "/api/transport/admin/drivers"),
    (("POST",), "/api/transport/admin/vehicle/{vehicle_id}/approve"),
    (("POST",), "/api/transport/admin/vehicle/{vehicle_id}/verify-audit"),
    (("GET",), "/api/transport/admin/vehicles"),
    (("POST",), "/api/transport/driver-credit/pay"),
    (("POST",), "/api/transport/driver-credit/request"),
    (("GET",), "/api/transport/driver-wallet"),
    (("POST",), "/api/transport/driver-wallet/recharge-internal"),
    (("POST",), "/api/transport/driver-wallet/revert-unverified-withdrawal"),
    (("POST",), "/api/transport/driver-wallet/transfer-to-bank"),
    (("POST",), "/api/transport/driver-wallet/withdraw"),
    (("POST",), "/api/transport/driver-wallet/withdraw/{withdrawal_id}/cancel"),
    (("GET",), "/api/transport/emergency-migrate"),
    (("GET",), "/api/transport/passenger-balance"),
    (("POST",), "/api/transport/recharge"),
    (("POST",), "/api/transport/trip"),
    (("POST",), "/api/transport/trip/accept"),
    (("POST",), "/api/transport/trip/counter-offer"),
    (("GET",), "/api/transport/trip/current"),
    (("POST",), "/api/transport/trip/passenger-accept-offer"),
    (("POST",), "/api/transport/trip/passenger-reject-offer"),
    (("POST",), "/api/transport/trip/{trip_id}/cancel"),
    (("POST",), "/api/transport/trip/{trip_id}/finish"),
    (("POST",), "/api/transport/trip/{trip_id}/rate"),
    (("POST",), "/api/transport/trip/{trip_id}/rate-passenger"),
    (("POST",), "/api/transport/trip/{trip_id}/start"),
    (("POST",), "/api/transport/trip/{trip_id}/withdraw-offer"),
    (("GET",), "/api/transport/trips/history"),
    (("POST",), "/api/transport/vehicle"),
    (("POST",), "/api/transport/vehicle/accept-terms"),
    (("GET",), "/api/transport/vehicle/me"),
    (("POST",), "/api/transport/vehicle/status"),
    (("GET",), "/api/transport/weather-multiplier"),
}


def _collect_routes(prefix: str) -> set[tuple[tuple[str, ...], str]]:
    found = set()
    for r in app.routes:
        if not hasattr(r, "methods"):
            continue
        p = r.path
        if p.startswith(prefix + "/") or p == prefix:
            methods = tuple(sorted(m for m in r.methods if m != "HEAD"))
            found.add((methods, p))
    return found


def test_modularized_routers_preserve_exact_route_parity():
    assert _collect_routes("/api/admin") == EXPECTED_ADMIN_ROUTES
    assert _collect_routes("/api/wallet") == EXPECTED_WALLET_ROUTES
    assert _collect_routes("/api/transport") == EXPECTED_TRANSPORT_ROUTES


def test_admin_openapi_has_no_duplicate_operation_id_warnings():
    app.openapi_schema = None
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        schema = app.openapi()
    assert schema is not None
    admin_dups = [
        str(w.message)
        for w in caught
        if "Duplicate Operation ID" in str(w.message)
        and ("admin.py" in str(w.message) or "admin_modules" in str(w.message))
    ]
    assert admin_dups == []


def test_backward_compatible_router_facade_exports():
    from backend.routers.admin import (
        router as admin_router,
        get_current_admin_user,
        get_superadmin_user,
        approve_payment,
        reject_payment,
        impersonate_user,
        reset_user_password,
        reset_user_transaction_pin,
    )
    from backend.routers.wallet import (
        router as wallet_router,
        _apply_withholding,
        _verify_cron_or_admin,
        _require_superadmin_debug_key,
    )
    from backend.routers.transport import (
        router as transport_router,
        firebase_db,
        _get_commission_rate,
        CARGO_VEHICLE_TYPES,
    )

    assert admin_router.prefix == "/api/admin"
    assert wallet_router.prefix == "/wallet"
    assert transport_router.prefix == "/transport"
    assert callable(get_current_admin_user)
    assert callable(get_superadmin_user)
    assert callable(approve_payment)
    assert callable(reject_payment)
    assert callable(impersonate_user)
    assert callable(reset_user_password)
    assert callable(reset_user_transaction_pin)
    assert callable(_apply_withholding)
    assert callable(_verify_cron_or_admin)
    assert callable(_require_superadmin_debug_key)
    assert callable(_get_commission_rate)
    assert firebase_db is not None
    assert len(CARGO_VEHICLE_TYPES) > 0


def test_admin_reports_filtered_endpoints_accept_period_and_country():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()

    admin_user = User(
        name="Report Admin",
        username="report_admin",
        email="report_admin@example.com",
        password="hashed_placeholder_password",
        is_admin=True,
        admin_role="superadmin",
        country="Colombia",
        status="active",
        package_level=1,
    )
    db.add(admin_user)
    db.commit()
    db.refresh(admin_user)

    token = jwt.encode(
        {
            "user_id": admin_user.id,
            "sub": admin_user.username,
            "is_admin": True,
            "admin_role": "superadmin",
            "exp": datetime.utcnow() + timedelta(minutes=30),
        },
        SECRET_KEY,
        algorithm=ALGORITHM,
    )
    headers = {"Authorization": f"Bearer {token}"}

    def override_get_db():
        try:
            yield db
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(app) as client:
            r_stats = client.get(
                "/api/admin/reports/dashboard-stats",
                params={"period": "30d", "country": "Colombia"},
                headers=headers,
            )
            assert r_stats.status_code == 200
            assert "gross_sales" in r_stats.json()

            r_income = client.get(
                "/api/admin/reports/income-vs-commissions",
                params={"period": "30d", "country": "Colombia"},
                headers=headers,
            )
            assert r_income.status_code == 200
            assert isinstance(r_income.json(), list)
            assert len(r_income.json()) == 6
            assert "ventas" in r_income.json()[0]

            r_pkgs = client.get(
                "/api/admin/reports/active-packages",
                params={"period": "30d", "country": "Colombia"},
                headers=headers,
            )
            assert r_pkgs.status_code == 200
            assert isinstance(r_pkgs.json(), list)

            r_top = client.get(
                "/api/admin/reports/top-products",
                params={"period": "30d", "country": "Colombia"},
                headers=headers,
            )
            assert r_top.status_code == 200
            assert isinstance(r_top.json(), list)

            r_growth = client.get(
                "/api/admin/reports/network-growth",
                params={"period": "30d", "country": "Colombia"},
                headers=headers,
            )
            assert r_growth.status_code == 200
            body_growth = r_growth.json()
            assert "networkGrowth" in body_growth
            assert len(body_growth["networkGrowth"]) == 6
    finally:
        app.dependency_overrides.clear()
        db.close()
        Base.metadata.drop_all(bind=engine)
