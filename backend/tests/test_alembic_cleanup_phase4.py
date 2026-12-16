from datetime import datetime, timedelta
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from unittest.mock import patch

os.environ.setdefault("TESTING", "true")
os.environ.setdefault("SECRET_KEY", "test_secret_key_for_phase4_cleanup_suite_123456")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database import schema_patches
from backend.database.connection import Base, get_db
from backend.database.models.merchant import Merchant, MerchantStatus
from backend.database.models.merchant_order import MerchantOrder, MerchantOrderStatus
from backend.database.models.physical_transaction import PhysicalTransaction
from backend.database.models.user import User
from backend.main import app
from backend.utils.auth import ALGORITHM, SECRET_KEY
from backend.utils.timezone import utc_now

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"


def _superadmin_headers(db) -> dict:
    admin = User(
        name="Cleanup Superadmin",
        username="cleanup_super",
        email="cleanup_super@example.com",
        password="hashed_placeholder_password",
        is_admin=True,
        admin_role="superadmin",
        country="Colombia",
        status="active",
        package_level=1,
    )
    db.add(admin)
    db.commit()
    db.refresh(admin)
    token = jwt.encode(
        {
            "user_id": admin.id,
            "sub": admin.username,
            "tv": int(getattr(admin, "token_version", 1) or 1),
            "exp": utc_now() + timedelta(minutes=30),
        },
        SECRET_KEY,
        algorithm=ALGORITHM,
    )
    return {"Authorization": f"Bearer {token}"}


def test_startup_ddl_disabled_by_default_and_gated_by_env(monkeypatch):
    monkeypatch.delenv("RUN_STARTUP_DDL", raising=False)
    assert schema_patches.is_startup_ddl_enabled() is False

    monkeypatch.setenv("TESTING", "false")
    dummy_engine = object()

    with patch.object(schema_patches.Base.metadata, "create_all") as mock_create, patch.object(
        schema_patches, "apply_startup_schema_patches"
    ) as mock_patches, patch.object(
        schema_patches, "backfill_merchant_magic_tokens"
    ) as mock_backfill:
        schema_patches.run_startup_db_bootstrap(dummy_engine)
        assert mock_create.call_count == 0
        assert mock_patches.call_count == 0
        assert mock_backfill.call_count == 0

        monkeypatch.setenv("RUN_STARTUP_DDL", "true")
        assert schema_patches.is_startup_ddl_enabled() is True
        schema_patches.run_startup_db_bootstrap(dummy_engine)
        mock_create.assert_called_once_with(bind=dummy_engine)
        mock_patches.assert_called_once_with(dummy_engine)
        mock_backfill.assert_called_once_with(dummy_engine)

    dockerfile_text = (BACKEND_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "RUN_STARTUP_DDL=false" in dockerfile_text


def test_all_22_legacy_debug_fix_migrate_routes_removed():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    db = TestingSession()

    def override_get_db():
        try:
            yield db
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    try:
        headers = _superadmin_headers(db)
        removed_endpoints = [
            ("POST", "/api/admin/migrate-matrix-registrations"),
            ("POST", "/api/admin/fix-millionaire-pv"),
            ("POST", "/api/admin/fix-matrix-positioning?key=secure_fix_2025"),
            ("POST", "/api/admin/schema-update-emergency?key=TEI_SECURE_UPDATE_2025"),
            ("POST", "/api/admin/schema-update-orders-2026?key=TEI_ORDERS_FIX_2026"),
            ("POST", "/api/admin/fix-balance"),
            ("GET", "/api/wallet/check-duplicates?key=dummy"),
            ("GET", "/api/wallet/debug-inspector?key=dummy"),
            ("GET", "/api/wallet/fix-duplicates?key=dummy"),
            ("GET", "/api/wallet/fix-millionaire-currency?key=dummy"),
            ("GET", "/api/wallet/sync-balance"),
            ("GET", "/api/wallet/fix-bank-zero"),
            ("POST", "/api/wallet/debug-fix-currency"),
            ("POST", "/api/wallet/debug-migrate-product"),
            ("GET", "/api/transport/emergency-migrate"),
            ("GET", "/api/merchants/fix-db-virtual"),
            ("GET", "/api/orders/ping-delete"),
            ("GET", "/api/pickup-points/migrate"),
            ("GET", "/api/pickup-points/check"),
            ("POST", "/api/products/fix-images-batch"),
            ("GET", "/api/products/debug-reports"),
            ("POST", "/api/products/migrate-skus"),
        ]
        assert len(removed_endpoints) == 22

        registered_routes = {
            (method, r.path)
            for r in app.routes
            if hasattr(r, "methods")
            for method in r.methods
        }
        shadowed_by_method_mismatch = {
            ("GET", "/api/pickup-points/migrate"),
            ("GET", "/api/pickup-points/check"),
            ("POST", "/api/products/fix-images-batch"),
            ("POST", "/api/products/migrate-skus"),
        }

        with TestClient(app) as client:
            for method, path in removed_endpoints:
                base_path = path.split("?", 1)[0]
                assert (method, base_path) not in registered_routes, (
                    f"Legacy route still registered in FastAPI: {method} {base_path}"
                )
                r_anon = client.request(method, path)
                r_super = client.request(method, path, headers=headers)
                if (method, base_path) == ("GET", "/api/orders/ping-delete"):
                    assert r_anon.status_code in (401, 404, 422), (
                        f"Unexpected anon status {r_anon.status_code} on {method} {path}"
                    )
                    assert r_super.status_code in (404, 422), (
                        f"Unexpected superadmin status {r_super.status_code} on {method} {path}"
                    )
                elif (method, base_path) == ("GET", "/api/products/debug-reports"):
                    assert r_anon.status_code in (404, 422), (
                        f"Unexpected anon status {r_anon.status_code} on {method} {path}"
                    )
                    assert r_super.status_code in (404, 422), (
                        f"Unexpected superadmin status {r_super.status_code} on {method} {path}"
                    )
                elif (method, base_path) in shadowed_by_method_mismatch:
                    assert r_anon.status_code == 405, (
                        f"Expected 405 anon on {method} {path}, got {r_anon.status_code}"
                    )
                    assert r_super.status_code == 405, (
                        f"Expected 405 superadmin on {method} {path}, got {r_super.status_code}"
                    )
                else:
                    assert r_anon.status_code == 404, (
                        f"Expected 404 anon on {method} {path}, got {r_anon.status_code}"
                    )
                    assert r_super.status_code == 404, (
                        f"Expected 404 superadmin on {method} {path}, got {r_super.status_code}"
                    )
    finally:
        app.dependency_overrides.clear()
        db.close()
        Base.metadata.drop_all(bind=engine)

    routers_text = "\n".join(
        p.read_text(encoding="utf-8", errors="ignore")
        for p in (BACKEND_DIR / "routers").rglob("*.py")
    )
    for legacy_key in ("secure_fix_2025", "TEI_SECURE_UPDATE_2025", "TEI_ORDERS_FIX_2026"):
        assert legacy_key not in routers_text


def test_active_cron_and_admin_utility_routes_preserved():
    registered = {r.path for r in app.routes if hasattr(r, "methods")}
    for expected in (
        "/api/wallet/cron/process-releases",
        "/api/wallet/cron/cleanup-history",
        "/api/cron/migrate-blobs-to-gcs",
        "/api/admin/reports/withholdings/clean-october-tests",
        "/api/admin/crm/clean-test-orders",
        "/api/tasks/admin/jobs",
    ):
        assert expected in registered


def test_alembic_upgrade_0011_to_0012_with_wide_version_column(tmp_path):
    db_file = tmp_path / "alembic_wide_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"

    temp_engine = create_engine(db_url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=temp_engine)
    with temp_engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE IF EXISTS async_task_jobs")
    temp_engine.dispose()

    env = os.environ.copy()
    env["DATABASE_URL"] = db_url
    env["TESTING"] = "true"
    env.setdefault("SECRET_KEY", "test_secret_key_for_alembic_subprocess_123456")

    stamp_proc = subprocess.run(
        [sys.executable, "-m", "alembic", "stamp", "0011_auth_sessions_and_token_version"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert stamp_proc.returncode == 0, stamp_proc.stderr + stamp_proc.stdout

    upgrade_proc = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert upgrade_proc.returncode == 0, upgrade_proc.stderr + upgrade_proc.stdout

    con = sqlite3.connect(str(db_file))
    try:
        version_rows = con.execute("SELECT version_num FROM alembic_version").fetchall()
        assert version_rows == [("0013_schema_alignment_merchant_orders",)]
        tbl = con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='async_task_jobs'"
        ).fetchone()
        assert tbl is not None
        mo_cols = {row[1] for row in con.execute("PRAGMA table_info(merchant_orders)").fetchall()}
        assert "tracking_number" in mo_cols
    finally:
        con.close()


def test_alembic_prod_sync_script_dry_run():
    proc = subprocess.run(
        [sys.executable, str(BACKEND_DIR / "scripts" / "alembic_prod_sync.py"), "--dry-run"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "0013_schema_alignment_merchant_orders" in proc.stdout
    assert "tei-alembic-sync" in proc.stdout


def test_cron_release_escrow_releases_order_and_records_physical_tx(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    db = TestingSession()

    def override_get_db():
        try:
            yield db
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    monkeypatch.setenv("CRON_SECRET", "test-cron-secret-123")
    try:
        with TestClient(app) as client:
            r_empty = client.post(
                "/api/store/orders/cron/release-escrow",
                headers={"x-cron-secret": "test-cron-secret-123"},
            )
            assert r_empty.status_code == 200, r_empty.text
            assert "0 pedidos liberados" in r_empty.json()["message"]

            buyer = User(
                name="Escrow Buyer",
                username="escrow_buyer",
                email="escrow_buyer@example.com",
                password="hashed_placeholder_password",
                country="Colombia",
                status="active",
                package_level=1,
            )
            seller = User(
                name="Escrow Seller",
                username="escrow_seller",
                email="escrow_seller@example.com",
                password="hashed_placeholder_password",
                country="Colombia",
                status="active",
                package_level=1,
            )
            db.add_all([buyer, seller])
            db.commit()
            db.refresh(buyer)
            db.refresh(seller)

            merchant = Merchant(
                name="Tienda Escrow Test",
                user_id=seller.id,
                status=MerchantStatus.active,
                is_virtual_store=True,
                is_approved_virtual_store=True,
            )
            db.add(merchant)
            db.commit()
            db.refresh(merchant)

            order = MerchantOrder(
                user_id=buyer.id,
                merchant_id=merchant.id,
                payment_mode="escrow",
                total_amount_cop=100000,
                shipping_cost_cop=0,
                commission_amount_cop=10000,
                status=MerchantOrderStatus.delivered_pending_release,
                release_at=utc_now() - timedelta(minutes=5),
            )
            db.add(order)
            db.commit()
            db.refresh(order)

            r_release = client.post(
                "/api/store/orders/cron/release-escrow",
                headers={"x-cron-secret": "test-cron-secret-123"},
            )
            assert r_release.status_code == 200, r_release.text
            assert "1 pedidos liberados" in r_release.json()["message"]

            db.refresh(order)
            assert order.status == MerchantOrderStatus.delivered

            phys_tx = (
                db.query(PhysicalTransaction)
                .filter(
                    PhysicalTransaction.user_id == buyer.id,
                    PhysicalTransaction.merchant_id == merchant.id,
                )
                .first()
            )
            assert phys_tx is not None
            assert float(phys_tx.commission_amount) == 10000.0
    finally:
        app.dependency_overrides.clear()
        db.close()
        Base.metadata.drop_all(bind=engine)
