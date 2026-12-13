import base64
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("TESTING", "true")
os.environ.setdefault("SECRET_KEY", "test_secret_key_for_phase4_cloud_tasks_123456")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from fastapi.testclient import TestClient
from jose import jwt
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database.connection import Base, get_db
from backend.database.models.async_task_job import AsyncTaskJob
from backend.database.models.compliance_record import ComplianceRecord
from backend.database.models.order import Order
from backend.database.models.order_item import OrderItem
from backend.database.models.product import Product
from backend.database.models.user import User
from backend.main import app
from backend.mlm.services.payment_service import process_successful_payment
from backend.services import cloud_tasks_service
from backend.services.siigo_service import SiigoAPIError
from backend.utils.auth import ALGORITHM, SECRET_KEY
from backend.utils.logging_config import request_id_ctx
from backend.utils.rate_limit import reset_rate_limiter
from backend.utils.timezone import utc_now

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def isolated_db():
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
    reset_rate_limiter()
    try:
        yield db
    finally:
        app.dependency_overrides.clear()
        db.close()
        Base.metadata.drop_all(bind=engine)


def _auth_header(user: User) -> dict:
    token = jwt.encode(
        {
            "user_id": user.id,
            "sub": user.username,
            "tv": int(getattr(user, "token_version", 1) or 1),
            "exp": utc_now() + timedelta(minutes=30),
        },
        SECRET_KEY,
        algorithm=ALGORITHM,
    )
    return {"Authorization": f"Bearer {token}"}


def _make_user(db, *, username: str, email: str, is_admin: bool = False, admin_role: str = "user", country: str = "Colombia", doc_id: str = "10203040") -> User:
    u = User(
        name=username.title(),
        first_name=username.title(),
        last_name="Test",
        username=username,
        email=email,
        password="hashed_password_placeholder",
        is_admin=is_admin,
        admin_role=admin_role,
        country=country,
        document_id=doc_id,
        status="active",
        package_level=1,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _make_order_and_product(db, buyer: User) -> tuple[Order, Product]:
    prod = Product(
        name="Franquicia Digital",
        description="Test prod",
        category="Activacion",
        price_usd=100.0,
        price_local=450000.0,
        pv=100,
        direct_bonus_pv=10,
        stock=20,
        is_activation=True,
        package_level=1,
        active=True,
    )
    db.add(prod)
    db.commit()
    db.refresh(prod)

    order = Order(
        user_id=buyer.id,
        total_usd=100.0,
        total_cop=450000.0,
        total_pv=100,
        status="reservado",
        shipping_type="delivery",
        shipping_address="Calle 100 # 10-20, Bogota",
    )
    db.add(order)
    db.flush()
    db.add(
        OrderItem(
            order_id=order.id,
            product_id=prod.id,
            product_name=prod.name,
            quantity=1,
            subtotal_usd=100.0,
            subtotal_cop=450000.0,
            subtotal_pv=100,
        )
    )
    db.commit()
    db.refresh(order)
    return order, prod


def test_enqueue_http_task_rest_payload_dedup_and_409_handling(isolated_db, monkeypatch):
    monkeypatch.setenv("TASKS_SECRET", "super_secret_tasks_key_123")
    monkeypatch.setenv("TASKS_TARGET_BASE_URL", "https://api.tuempresainternacional.com")
    monkeypatch.setenv("CLOUD_TASKS_OIDC_SERVICE_ACCOUNT", "svc@tei-mlm-prod.iam.gserviceaccount.com")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "tei-mlm-prod")
    monkeypatch.setenv("CLOUD_TASKS_LOCATION", "us-central1")

    posted_calls = []

    def fake_adc_default(scopes=None):
        return SimpleNamespace(valid=True, token="fake_gcp_access_token", refresh=lambda req: None), "tei-mlm-prod"

    def fake_httpx_post(url, json=None, headers=None, timeout=None):
        posted_calls.append({"url": url, "json": json, "headers": headers})
        return SimpleNamespace(status_code=200, content=b'{"name":"projects/tei/tasks/ok"}', json=lambda: {"name": json["task"]["name"]}, text="ok")

    tok = request_id_ctx.set("req-trace-tasks-01")
    try:
        with patch("backend.services.cloud_tasks_service.google.auth.default", side_effect=fake_adc_default), patch(
            "backend.services.cloud_tasks_service.httpx.post", side_effect=fake_httpx_post
        ):
            res1 = cloud_tasks_service.enqueue_siigo_invoice_task(isolated_db, 42)
            assert res1["enqueued"] is True
            assert res1["deduplicated"] is False
            assert len(posted_calls) == 1

            call_json = posted_calls[0]["json"]["task"]
            http_req = call_json["httpRequest"]
            assert http_req["httpMethod"] == "POST"
            assert http_req["url"] == "https://api.tuempresainternacional.com/api/tasks/siigo-invoice"
            assert http_req["headers"]["X-Tasks-Secret"] == "super_secret_tasks_key_123"
            assert http_req["headers"]["X-Request-ID"] == "req-trace-tasks-01"
            assert http_req["oidcToken"]["serviceAccountEmail"] == "svc@tei-mlm-prod.iam.gserviceaccount.com"
            decoded_body = json.loads(base64.b64decode(http_req["body"]).decode("utf-8"))
            assert decoded_body["order_id"] == 42
            assert decoded_body["_job_id"] == res1["job_id"]
            assert decoded_body["_task_key"] == "siigo_invoice:order:42"

            # Second enqueue while in-flight is deduplicated at DB level
            res2 = cloud_tasks_service.enqueue_siigo_invoice_task(isolated_db, 42)
            assert res2["enqueued"] is False
            assert res2["reason"] == "already_in_flight"
            assert len(posted_calls) == 1

            # Completed job is also skipped unless force_requeue=True
            job = isolated_db.query(AsyncTaskJob).filter_by(id=res1["job_id"]).first()
            job.status = "completed"
            isolated_db.commit()
            res3 = cloud_tasks_service.enqueue_siigo_invoice_task(isolated_db, 42)
            assert res3["enqueued"] is False
            assert res3["reason"] == "already_completed"

            # Force requeue uses retry suffix & handles HTTP 409 ALREADY_EXISTS gracefully
            def fake_post_409(url, json=None, headers=None, timeout=None):
                posted_calls.append({"url": url, "json": json})
                return SimpleNamespace(status_code=409, content=b"", text="ALREADY_EXISTS")

            with patch("backend.services.cloud_tasks_service.httpx.post", side_effect=fake_post_409):
                res4 = cloud_tasks_service.enqueue_http_task(
                    isolated_db,
                    queue_name=cloud_tasks_service.QUEUE_BILLING,
                    task_type="siigo_invoice",
                    endpoint_path="/api/tasks/siigo-invoice",
                    payload={"order_id": 42},
                    task_key="siigo_invoice:order:42",
                    force_requeue=True,
                )
                assert res4["enqueued"] is True
                assert res4["deduplicated"] is True
                assert "-r1" in posted_calls[-1]["json"]["task"]["name"]
    finally:
        request_id_ctx.reset(tok)


def test_worker_authentication_boundaries(isolated_db, monkeypatch):
    monkeypatch.setenv("TASKS_SECRET", "real_tasks_secret_abc")
    regular = _make_user(isolated_db, username="normuser", email="norm@example.com", is_admin=False)
    admin = _make_user(isolated_db, username="countryadm", email="cadmin@example.com", is_admin=True, admin_role="country_admin")
    superadm = _make_user(isolated_db, username="supadm", email="sup@example.com", is_admin=True, admin_role="superadmin")

    with TestClient(app) as client:
        # Spoofed Cloud Tasks headers without secret must return 403
        r_spoof = client.post(
            "/api/tasks/siigo-invoice",
            json={"order_id": 999},
            headers={
                "X-CloudTasks-QueueName": "tei-billing",
                "X-CloudTasks-TaskName": "fake-task",
            },
        )
        assert r_spoof.status_code == 403

        # Regular or country_admin users must be rejected
        assert client.post("/api/tasks/siigo-invoice", json={"order_id": 999}, headers=_auth_header(regular)).status_code == 403
        assert client.post("/api/tasks/siigo-invoice", json={"order_id": 999}, headers=_auth_header(admin)).status_code == 403

        # Wrong secret rejected
        assert client.post("/api/tasks/siigo-invoice", json={"order_id": 999}, headers={"X-Tasks-Secret": "wrong"}).status_code == 403

        # Valid X-Tasks-Secret or superadmin allowed (missing order moves to dead_letter with 200)
        r_secret = client.post(
            "/api/tasks/siigo-invoice",
            json={"order_id": 99991},
            headers={"X-Tasks-Secret": "real_tasks_secret_abc"},
        )
        assert r_secret.status_code == 200
        assert r_secret.json()["status"] == "dead_letter"

        r_super = client.post(
            "/api/tasks/siigo-invoice",
            json={"order_id": 99992},
            headers=_auth_header(superadm),
        )
        assert r_super.status_code == 200
        assert r_super.json()["status"] == "dead_letter"


def test_siigo_invoice_worker_success_idempotency_retry_and_dlq(isolated_db, monkeypatch):
    monkeypatch.setenv("TASKS_SECRET", "worker_secret_siigo")
    buyer = _make_user(isolated_db, username="siigobuyer", email="siigobuyer@example.com")
    order, _ = _make_order_and_product(isolated_db, buyer)
    headers = {"X-Tasks-Secret": "worker_secret_siigo"}

    with TestClient(app) as client:
        # 1. Transient Siigo failure schedules retry via HTTP 503
        with patch("backend.routers.tasks.emit_siigo_invoice", side_effect=SiigoAPIError("Siigo timeout password=leaked")):
            r_err = client.post("/api/tasks/siigo-invoice", json={"order_id": order.id}, headers=headers)
            assert r_err.status_code == 503

        job = isolated_db.query(AsyncTaskJob).filter_by(task_key=f"siigo_invoice:order:{order.id}").first()
        assert job is not None
        assert job.status == "retry_scheduled"
        assert job.attempts == 1
        assert "leaked" not in (job.last_error or "")

        # 2. Successful retry marks completed and sets siigo_invoice_id
        def fake_emit(ord_obj, usr_obj, db):
            ord_obj.siigo_invoice_id = "INV-1001"
            ord_obj.siigo_status = "emitida"
            db.commit()
            return {"id": "INV-1001"}

        with patch("backend.routers.tasks.emit_siigo_invoice", side_effect=fake_emit) as emit_mock:
            r_ok = client.post("/api/tasks/siigo-invoice", json={"order_id": order.id}, headers=headers)
            assert r_ok.status_code == 200
            assert r_ok.json()["status"] == "completed"
            assert emit_mock.call_count == 1

            # 3. Duplicate delivery does not call emit_siigo_invoice again
            r_dup = client.post("/api/tasks/siigo-invoice", json={"order_id": order.id}, headers=headers)
            assert r_dup.status_code == 200
            assert r_dup.json()["status"] == "already_completed"
            assert emit_mock.call_count == 1

        # 4. Exhausting max_attempts moves job into dead_letter with HTTP 200
        order2, _ = _make_order_and_product(isolated_db, buyer)
        with patch("backend.routers.tasks.emit_siigo_invoice", side_effect=SiigoAPIError("Permanent 502")):
            r_dlq = client.post(
                "/api/tasks/siigo-invoice",
                json={"order_id": order2.id},
                headers={**headers, "X-CloudTasks-TaskRetryCount": "4"},
            )
            assert r_dlq.status_code == 200
            assert r_dlq.json()["status"] == "dead_letter"
        dlq_job = isolated_db.query(AsyncTaskJob).filter_by(task_key=f"siigo_invoice:order:{order2.id}").first()
        assert dlq_job.status == "dead_letter"
        assert dlq_job.attempts == 5


def test_shipping_label_worker_chaining_idempotency_and_retry(isolated_db, monkeypatch):
    monkeypatch.setenv("TASKS_SECRET", "worker_secret_ship")
    monkeypatch.setenv("CLOUD_TASKS_ENABLED", "true")
    buyer = _make_user(isolated_db, username="shipbuyer", email="shipbuyer@example.com")
    order, _ = _make_order_and_product(isolated_db, buyer)
    headers = {"X-Tasks-Secret": "worker_secret_ship"}

    with TestClient(app) as client:
        with patch("backend.routers.tasks.generar_guia_interrapidisimo", return_value=None):
            r_fail = client.post("/api/tasks/shipping-label", json={"order_id": order.id}, headers=headers)
            assert r_fail.status_code == 503

        def fake_gen(ord_obj, db):
            ord_obj.tracking_number = "IR998877665"
            ord_obj.shipping_label_pdf_url = "https://storage.googleapis.com/tei/label.txt"
            db.commit()
            return "IR998877665"

        with patch("backend.routers.tasks.generar_guia_interrapidisimo", side_effect=fake_gen), patch(
            "backend.routers.tasks.enqueue_order_notification_task"
        ) as notif_q:
            r_ok = client.post("/api/tasks/shipping-label", json={"order_id": order.id}, headers=headers)
            assert r_ok.status_code == 200
            assert r_ok.json()["status"] == "completed"
            notif_q.assert_called_once()


def test_send_email_worker_and_no_reset_token_in_payload(isolated_db, monkeypatch):
    monkeypatch.setenv("TASKS_SECRET", "worker_secret_email")
    monkeypatch.setenv("MAILGUN_API_KEY", "test_mg_key")
    monkeypatch.setenv("MAILGUN_DOMAIN", "mg.example.com")
    user = _make_user(isolated_db, username="mailusr", email="mailusr@example.com")
    user.reset_token = "LIVE_SECRET_RESET_TOKEN_XYZ"
    user.reset_token_expires = utc_now() + timedelta(hours=1)
    isolated_db.commit()

    headers = {"X-Tasks-Secret": "worker_secret_email"}
    with TestClient(app) as client:
        with patch("backend.routers.tasks.send_password_reset_email", return_value=True) as mock_reset:
            r_pw = client.post(
                "/api/tasks/send-email",
                json={"email_type": "password_reset", "user_id": user.id},
                headers=headers,
            )
            assert r_pw.status_code == 200
            assert r_pw.json()["status"] == "completed"
            mock_reset.assert_called_once()
            assert "LIVE_SECRET_RESET_TOKEN_XYZ" in mock_reset.call_args.kwargs["reset_link"]

        job = isolated_db.query(AsyncTaskJob).filter_by(task_type="email_password_reset").first()
        assert "LIVE_SECRET_RESET_TOKEN_XYZ" not in job.payload_json

        # Failed transport triggers 503 retry when credentials are configured
        with patch("backend.routers.tasks.send_welcome_email", return_value=False):
            r_fail = client.post(
                "/api/tasks/send-email",
                json={
                    "email_type": "welcome",
                    "to_email": "new@example.com",
                    "username": "newu",
                    "full_name": "New User",
                    "referral_link": "https://example.com/u/newu",
                },
                headers=headers,
            )
            assert r_fail.status_code == 503


def test_kyc_ai_worker_and_admin_revalidate_endpoint(isolated_db, monkeypatch):
    monkeypatch.setenv("TASKS_SECRET", "worker_secret_kyc")
    admin = _make_user(isolated_db, username="kycadm", email="kycadm@example.com", is_admin=True, admin_role="superadmin")
    applicant = _make_user(isolated_db, username="kycapp", email="kycapp@example.com", doc_id="10203040")

    record = ComplianceRecord(
        user_id=applicant.id,
        country="Colombia",
        input_document_id_rut="10203040",
        input_city="Bogota",
        input_bank_account_number="1234567890",
        rut_file_bytes=b"%PDF-1.4 dummy rut",
        cedula_file_bytes=b"\xff\xd8\xff dummy cedula",
        bank_file_bytes=b"%PDF-1.4 dummy bank",
        status="pending",
        ai_validation_status="processing",
    )
    isolated_db.add(record)
    isolated_db.commit()
    isolated_db.refresh(record)

    headers = {"X-Tasks-Secret": "worker_secret_kyc"}
    with TestClient(app) as client:
        # Transient Gemini error -> 503 retry_scheduled
        with patch(
            "backend.routers.kyc.validate_documents_with_gemini",
            return_value={"valid": False, "reason": "System error during validation: 503"},
        ):
            r_retry = client.post("/api/tasks/kyc-ai-validate", json={"record_id": record.id}, headers=headers)
            assert r_retry.status_code == 503

        # Successful validation updates ComplianceRecord.ai_validation_status -> passed
        with patch(
            "backend.routers.kyc.validate_documents_with_gemini",
            return_value={
                "valid": True,
                "details": {
                    "bank_account_number": "1234567890",
                    "rut_nit": "10203040",
                    "extracted_id_cedula": "10203040",
                    "rut_city": "Bogota D.C.",
                    "bank_name": "Bancolombia",
                },
            },
        ):
            r_ok = client.post("/api/tasks/kyc-ai-validate", json={"record_id": record.id}, headers=headers)
            assert r_ok.status_code == 200
            assert r_ok.json()["status"] == "completed"
            isolated_db.refresh(record)
            assert record.ai_validation_status == "passed"

        # Admin revalidate-ai enqueues when CLOUD_TASKS_ENABLED=true
        monkeypatch.setenv("CLOUD_TASKS_ENABLED", "true")
        with patch("backend.services.cloud_tasks_service._dispatch_cloud_task", return_value={"name": "task/kyc-1", "deduplicated": False}):
            r_reval = client.post(
                f"/api/kyc/admin/records/{record.id}/revalidate-ai",
                headers=_auth_header(admin),
            )
            assert r_reval.status_code == 200
            assert r_reval.json()["status"] == "queued"


def test_producers_enqueue_via_cloud_tasks_when_enabled(isolated_db, monkeypatch):
    monkeypatch.setenv("CLOUD_TASKS_ENABLED", "true")
    buyer = _make_user(isolated_db, username="prodbuyer", email="prodbuyer@example.com")
    order, _ = _make_order_and_product(isolated_db, buyer)

    dispatched = []

    def fake_dispatch(**kwargs):
        dispatched.append(kwargs)
        return {"name": f"projects/p/locations/l/queues/{kwargs['queue_name']}/tasks/{kwargs['task_id']}", "deduplicated": False}

    with patch("backend.services.cloud_tasks_service._dispatch_cloud_task", side_effect=fake_dispatch), patch(
        "backend.mlm.services.payment_service.emit_siigo_invoice"
    ) as sync_siigo, patch(
        "backend.mlm.services.payment_service.generar_guia_interrapidisimo"
    ) as sync_ship, patch(
        "backend.mlm.services.payment_service.notify_order_event"
    ) as sync_notif, patch(
        "backend.mlm.services.payment_service.process_post_payment_commissions"
    ):
        ok = process_successful_payment(isolated_db, order.id)
        assert ok is True
        assert sync_siigo.call_count == 0
        assert sync_ship.call_count == 0
        assert sync_notif.call_count == 0
        paths = [d["endpoint_path"] for d in dispatched]
        assert "/api/tasks/siigo-invoice" in paths
        assert "/api/tasks/order-notification" in paths
        assert "/api/tasks/shipping-label" in paths

    with TestClient(app) as client, patch(
        "backend.services.cloud_tasks_service._dispatch_cloud_task", side_effect=fake_dispatch
    ):
        r_forgot = client.post("/auth/forgot-password", json={"email": buyer.email})
        assert r_forgot.status_code == 200
        pw_job = isolated_db.query(AsyncTaskJob).filter_by(task_type="email_password_reset").first()
        assert pw_job is not None
        isolated_db.refresh(buyer)
        assert buyer.reset_token and buyer.reset_token not in pw_job.payload_json
        assert buyer.reset_token not in pw_job.task_key


def test_superadmin_dlq_endpoints_and_replay(isolated_db):
    normal = _make_user(isolated_db, username="dlqnorm", email="dlqnorm@example.com", is_admin=False)
    superadm = _make_user(isolated_db, username="dlqsuper", email="dlqsuper@example.com", is_admin=True, admin_role="superadmin")
    order, _ = _make_order_and_product(isolated_db, normal)

    dlq_job = AsyncTaskJob(
        task_key=f"siigo_invoice:order:{order.id}",
        queue_name="tei-billing",
        task_type="siigo_invoice",
        endpoint_path="/api/tasks/siigo-invoice",
        payload_json=json.dumps({"order_id": order.id}),
        status="dead_letter",
        attempts=5,
        max_attempts=5,
        last_error="Siigo temporary 502",
    )
    isolated_db.add(dlq_job)
    isolated_db.commit()
    isolated_db.refresh(dlq_job)

    with TestClient(app) as client:
        assert client.get("/api/tasks/admin/jobs").status_code == 401
        assert client.get("/api/tasks/admin/jobs", headers=_auth_header(normal)).status_code == 403

        r_list = client.get(
            "/api/tasks/admin/jobs",
            params={"status": "dead_letter", "limit": 10, "offset": 0},
            headers=_auth_header(superadm),
        )
        assert r_list.status_code == 200
        assert r_list.headers.get("X-Total-Count") == "1"
        body = r_list.json()
        assert body["total"] == 1
        assert body["summary"]["dead_letter"] == 1
        assert body["items"][0]["id"] == dlq_job.id

        with patch("backend.routers.tasks.emit_siigo_invoice", return_value={"id": "INV-REPLAY"}):
            r_retry = client.post(
                f"/api/tasks/admin/jobs/{dlq_job.id}/retry",
                headers=_auth_header(superadm),
            )
            assert r_retry.status_code == 200
            assert r_retry.json()["status"] == "completed"
            isolated_db.refresh(dlq_job)
            assert dlq_job.status == "completed"


def test_setup_cloud_tasks_dry_run_and_alembic_0012():
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "backend" / "scripts" / "setup_cloud_tasks.py"), "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    for q in ("tei-billing", "tei-logistics", "tei-notifications", "tei-kyc-ai"):
        assert q in proc.stdout

    mig = REPO_ROOT / "alembic" / "versions" / "0012_async_task_jobs.py"
    assert mig.exists()
    assert "async_task_jobs" in Base.metadata.tables
