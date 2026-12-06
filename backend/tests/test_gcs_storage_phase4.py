import os
import time
from types import SimpleNamespace
from unittest.mock import patch

os.environ["TESTING"] = "true"
os.environ["SECRET_KEY"] = "test_secret_key_for_phase1_security_suite_123456"
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["CRON_SECRET"] = "test_cron_secret_xyz"

import pytest
from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database.connection import Base, get_db
import backend.database.models  # noqa: F401
from backend.database.models.compliance_record import ComplianceRecord
from backend.database.models.media_file import MediaFile
from backend.database.models.user import User
from backend.main import app
from backend.routers.auth import pwd_context
from backend.routers.kyc import _sign_kyc_doc
from backend.services.storage_service import (
    get_kyc_bucket,
    reset_storage_client,
    set_storage_client,
)
from backend.utils.auth import ALGORITHM, SECRET_KEY
from backend.utils.rate_limit import limiter, reset_rate_limiter

TEST_ENGINE = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=TEST_ENGINE)

PIN_HASH = pwd_context.hash("123456")

VALID_PNG = b"\x89PNG\r\n\x1a\n" + b"png-data-block"
VALID_JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-data-block"
VALID_PDF = b"%PDF-1.4\n%fake-pdf-payload\n%%EOF"


class FakeBlob:
    def __init__(self, bucket_store: dict, name: str):
        self._store = bucket_store
        self.name = name
        self.cache_control = None
        self.content_type = None
        self.size = None

    def upload_from_string(self, content: bytes, content_type: str = "application/octet-stream"):
        data = bytes(content)
        self._store[self.name] = {
            "data": data,
            "content_type": content_type,
            "cache_control": self.cache_control,
        }
        self.size = len(data)
        self.content_type = content_type

    def download_as_bytes(self) -> bytes:
        entry = self._store.get(self.name)
        if entry is None:
            raise FileNotFoundError(self.name)
        return entry["data"]

    def reload(self):
        entry = self._store.get(self.name)
        if entry is None:
            raise FileNotFoundError(self.name)
        self.size = len(entry["data"])

    def delete(self):
        if self.name not in self._store:
            raise FileNotFoundError(self.name)
        del self._store[self.name]


class FakeBucket:
    def __init__(self, bucket_store: dict, name: str):
        self._store = bucket_store
        self.name = name

    def blob(self, object_name: str) -> FakeBlob:
        return FakeBlob(self._store, object_name)


class FakeGCSClient:
    def __init__(self):
        self.buckets: dict[str, dict[str, dict]] = {}

    def bucket(self, bucket_name: str) -> FakeBucket:
        store = self.buckets.setdefault(bucket_name, {})
        return FakeBucket(store, bucket_name)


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
        reset_storage_client()
        app.dependency_overrides.clear()


@pytest.fixture()
def fake_gcs(monkeypatch):
    fake_client = FakeGCSClient()
    set_storage_client(fake_client)
    monkeypatch.setenv("GCS_STORAGE_ENABLED", "true")
    monkeypatch.setenv("GCS_MEDIA_BUCKET", "tuempresainternacional-assets")
    monkeypatch.setenv("GCS_KYC_BUCKET", "tei-mlm-prod-kyc-private")
    try:
        yield fake_client
    finally:
        reset_storage_client()


def _auth_header(user: User) -> dict:
    token = jwt.encode(
        {
            "user_id": user.id,
            "sub": user.username or user.email,
            "is_admin": bool(user.is_admin),
            "admin_role": user.admin_role,
            "exp": time.time() + 3600,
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
    admin_country: str | None = None,
    document_id: str | None = "1020304050",
) -> User:
    u = User(
        name=username.title(),
        username=username,
        email=f"{username}@example.com",
        password=pwd_context.hash("Secret123!"),
        transaction_pin=PIN_HASH,
        is_admin=is_admin,
        admin_role=admin_role,
        admin_country=admin_country,
        country="Colombia",
        status="active",
        document_id=document_id,
        referral_code=username,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def test_media_upload_and_read_via_gcs(client, db, fake_gcs):
    user = _create_user(db, "media_gcs_user")

    res = client.post(
        "/api/media/upload",
        headers=_auth_header(user),
        files={"file": ("logo.png", VALID_PNG, "image/png")},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["storage"] == "gcs"
    assert body["size_bytes"] == len(VALID_PNG)
    assert body["url"] == f"/api/media/{body['id']}"

    raw_bytes_in_db = (
        db.query(MediaFile.file_bytes).filter(MediaFile.id == body["id"]).scalar()
    )
    assert raw_bytes_in_db is None

    media = db.query(MediaFile).filter(MediaFile.id == body["id"]).first()
    assert media.gcs_bucket == "tuempresainternacional-assets"
    assert media.gcs_object_name.startswith("media/")
    assert media.gcs_object_name.endswith(".png")
    assert media.size_bytes == len(VALID_PNG)

    media_store = fake_gcs.buckets["tuempresainternacional-assets"]
    assert media.gcs_object_name in media_store
    assert media_store[media.gcs_object_name]["data"] == VALID_PNG

    get_res = client.get(body["url"])
    assert get_res.status_code == 200
    assert get_res.content == VALID_PNG
    assert get_res.headers.get("etag") == f'"media-{body["id"]}"'
    assert get_res.headers.get("content-security-policy") == "default-src 'none'; sandbox"
    assert get_res.headers.get("x-content-type-options") == "nosniff"

    not_mod = client.get(body["url"], headers={"If-None-Match": f'"media-{body["id"]}"'})
    assert not_mod.status_code == 304


def test_media_upload_db_failure_cleans_orphan_gcs_blob(client, db, fake_gcs, monkeypatch):
    user = _create_user(db, "media_rollback_user")

    def boom_commit():
        raise RuntimeError("Simulated DB commit failure")

    monkeypatch.setattr(db, "commit", boom_commit)

    res = client.post(
        "/api/media/upload",
        headers=_auth_header(user),
        files={"file": ("broken.png", VALID_PNG, "image/png")},
    )
    assert res.status_code == 500
    assert fake_gcs.buckets.get("tuempresainternacional-assets", {}) == {}


def test_media_legacy_db_fallback_read(client, db, fake_gcs):
    legacy = MediaFile(
        filename="legacy.jpg",
        mime_type="image/jpeg",
        file_bytes=VALID_JPEG,
        gcs_bucket=None,
        gcs_object_name=None,
    )
    db.add(legacy)
    db.commit()
    db.refresh(legacy)

    res = client.get(f"/api/media/{legacy.id}")
    assert res.status_code == 200
    assert res.content == VALID_JPEG
    assert res.headers.get("content-type") == "image/jpeg"


def test_kyc_bucket_security_guard_rejects_public_buckets(monkeypatch):
    for bad_bucket in ("tuempresainternacional-assets", "tuempresainternacional-frontend"):
        monkeypatch.setenv("GCS_KYC_BUCKET", bad_bucket)
        with pytest.raises(ValueError):
            get_kyc_bucket()

    monkeypatch.setenv("GCS_MEDIA_BUCKET", "custom-public-media")
    monkeypatch.setenv("GCS_KYC_BUCKET", "custom-public-media")
    with pytest.raises(ValueError):
        get_kyc_bucket()


def test_kyc_upload_to_private_bucket_read_and_resubmit_cleanup(client, db, fake_gcs):
    applicant = _create_user(db, "kyc_gcs_user", document_id="1020304050")
    compliance_payload = (
        '{"country": "Colombia", "input_full_name_cedula": "Kyc Gcs User", '
        '"input_document_id_rut": "1020304050", "input_address": "Cra 1 # 2-3", '
        '"input_department": "Cundinamarca", "input_city": "Bogota", '
        '"input_bank_name": "Bancolombia", "input_bank_account_type": "Ahorros", '
        '"input_bank_account_number": "1234567890", "accepted_data_policy": true, '
        '"accepted_commercial_contract": true, "accepted_sagrilaft": true}'
    )
    gemini_ok = {
        "valid": True,
        "details": {
            "bank_name": "Bancolombia",
            "bank_account_number": "1234567890",
            "bank_account_type": "Ahorros",
            "rut_nit": "1020304050",
            "extracted_id_cedula": "1020304050",
            "rut_city": "Bogota",
            "rut_regime": "Regimen Simple",
        },
    }

    with patch("backend.routers.kyc.validate_documents_with_gemini", return_value=gemini_ok):
        res1 = client.post(
            "/api/kyc/validate",
            headers=_auth_header(applicant),
            data={"compliance_data": compliance_payload},
            files={
                "rut": ("rut.pdf", VALID_PDF, "application/pdf"),
                "cedula": ("cedula.jpg", VALID_JPEG, "image/jpeg"),
                "bank_certificate": ("bank.pdf", VALID_PDF + b"\n%v1", "application/pdf"),
                "profile_photo": ("photo.png", VALID_PNG, "image/png"),
            },
        )
    assert res1.status_code == 200
    assert res1.json()["ai_validation_status"] == "passed"

    record = db.query(ComplianceRecord).filter(ComplianceRecord.user_id == applicant.id).first()
    assert record is not None

    raw_tuple = (
        db.query(
            ComplianceRecord.rut_file_bytes,
            ComplianceRecord.cedula_file_bytes,
            ComplianceRecord.bank_file_bytes,
            ComplianceRecord.profile_photo_file_bytes,
        )
        .filter(ComplianceRecord.id == record.id)
        .first()
    )
    assert raw_tuple == (None, None, None, None)

    first_paths = {
        "rut": record.rut_gcs_path,
        "cedula": record.cedula_gcs_path,
        "bank": record.bank_gcs_path,
        "photo": record.profile_photo_gcs_path,
    }
    for doc_key, gcs_path in first_paths.items():
        assert gcs_path is not None
        assert gcs_path.startswith(f"kyc/{applicant.id}/{record.id}/{doc_key}_")

    private_store = fake_gcs.buckets["tei-mlm-prod-kyc-private"]
    assert set(private_store.keys()) == set(first_paths.values())
    assert fake_gcs.buckets.get("tuempresainternacional-assets", {}) == {}

    exp = int(time.time()) + 300
    expected_payloads = {
        "rut": VALID_PDF,
        "cedula": VALID_JPEG,
        "bank": VALID_PDF + b"\n%v1",
        "photo": VALID_PNG,
    }
    for doc_key, expected_bytes in expected_payloads.items():
        sig = _sign_kyc_doc(record.id, doc_key, exp)
        doc_res = client.get(f"/api/kyc/document/{record.id}/{doc_key}?exp={exp}&sig={sig}")
        assert doc_res.status_code == 200
        assert doc_res.content == expected_bytes
        assert doc_res.headers.get("cache-control") == "private, no-store"
        assert (
            doc_res.headers.get("content-security-policy")
            == "default-src 'none'; frame-ancestors 'none'; sandbox"
        )
        assert doc_res.headers.get("x-content-type-options") == "nosniff"

    # Re-submit replaces objects in GCS and deletes the old private PII blobs
    new_rut = VALID_PDF + b"\n%v2"
    with patch("backend.routers.kyc.validate_documents_with_gemini", return_value=gemini_ok):
        res2 = client.post(
            "/api/kyc/validate",
            headers=_auth_header(applicant),
            data={"compliance_data": compliance_payload},
            files={
                "rut": ("rut2.pdf", new_rut, "application/pdf"),
                "cedula": ("cedula2.jpg", VALID_JPEG, "image/jpeg"),
                "bank_certificate": ("bank2.pdf", VALID_PDF, "application/pdf"),
                "profile_photo": ("photo2.png", VALID_PNG, "image/png"),
            },
        )
    assert res2.status_code == 200
    db.refresh(record)

    second_paths = {
        record.rut_gcs_path,
        record.cedula_gcs_path,
        record.bank_gcs_path,
        record.profile_photo_gcs_path,
    }
    assert len(second_paths) == 4
    assert second_paths.isdisjoint(set(first_paths.values()))
    assert set(private_store.keys()) == second_paths


def test_kyc_legacy_db_fallback_and_admin_list_defers_bytea(client, db, fake_gcs):
    admin = _create_user(db, "kyc_super_reader", is_admin=True, admin_role="superadmin")
    holder = _create_user(db, "kyc_legacy_holder", document_id="900100200")

    legacy_rut = b"%PDF-1.4\n%legacy-rut-only\n%%EOF"
    record = ComplianceRecord(
        user_id=holder.id,
        country="Colombia",
        status="pending",
        rut_file_bytes=legacy_rut,
        rut_filename="legacy_rut.pdf",
        rut_mime_type="application/pdf",
    )
    db.add(record)
    db.commit()
    db.refresh(record)

    doc_res = client.get(f"/api/kyc/document/{record.id}/rut", headers=_auth_header(admin))
    assert doc_res.status_code == 200
    assert doc_res.content == legacy_rut

    executed_sql: list[str] = []

    def capture_sql(conn, cursor, statement, parameters, context, executemany):
        executed_sql.append(statement)

    event.listen(TEST_ENGINE, "before_cursor_execute", capture_sql)
    try:
        list_res = client.get("/api/kyc/admin/records", headers=_auth_header(admin))
    finally:
        event.remove(TEST_ENGINE, "before_cursor_execute", capture_sql)

    assert list_res.status_code == 200
    records_json = list_res.json()
    assert len(records_json) == 1
    assert "/api/kyc/document/" in records_json[0]["rut_url"]

    compliance_selects = [s for s in executed_sql if "FROM compliance_records" in s]
    assert compliance_selects
    for stmt in compliance_selects:
        for col in (
            "rut_file_bytes",
            "cedula_file_bytes",
            "bank_file_bytes",
            "profile_photo_file_bytes",
        ):
            assert col not in stmt


def test_blob_migration_endpoint_rbac_dry_run_verify_and_execute(
    client, db, fake_gcs, monkeypatch
):
    normal_admin = _create_user(
        db, "country_admin_mig", is_admin=True, admin_role="country_admin", admin_country="Colombia"
    )
    holder = _create_user(db, "legacy_blob_holder", document_id="777888999")

    media_1_bytes = VALID_PNG + b"-one"
    media_2_bytes = VALID_JPEG + b"-two"
    m1 = MediaFile(filename="m1.png", mime_type="image/png", file_bytes=media_1_bytes)
    m2 = MediaFile(filename="m2.jpg", mime_type="image/jpeg", file_bytes=media_2_bytes)
    db.add_all([m1, m2])

    kyc_rut = b"%PDF-1.4\n%rut-mig\n%%EOF"
    kyc_ced = VALID_JPEG + b"-ced-mig"
    kyc_bank = b"%PDF-1.4\n%bank-mig\n%%EOF"
    kyc_photo = VALID_PNG + b"-photo-mig"
    rec = ComplianceRecord(
        user_id=holder.id,
        country="Colombia",
        status="approved",
        rut_file_bytes=kyc_rut,
        rut_filename="rut.pdf",
        rut_mime_type="application/pdf",
        cedula_file_bytes=kyc_ced,
        cedula_filename="ced.jpg",
        cedula_mime_type="image/jpeg",
        bank_file_bytes=kyc_bank,
        bank_filename="bank.pdf",
        bank_mime_type="application/pdf",
        profile_photo_file_bytes=kyc_photo,
        profile_photo_filename="photo.png",
        profile_photo_mime_type="image/png",
    )
    db.add(rec)
    db.commit()
    db.refresh(m1)
    db.refresh(m2)
    db.refresh(rec)

    # 1. RBAC checks
    unauth = client.post("/api/cron/migrate-blobs-to-gcs", json={"dry_run": True})
    assert unauth.status_code == 403

    forbidden = client.post(
        "/api/cron/migrate-blobs-to-gcs",
        headers=_auth_header(normal_admin),
        json={"dry_run": True},
    )
    assert forbidden.status_code == 403

    # 2. Dry-run with CRON_SECRET does not modify DB or GCS
    cron_headers = {"X-Cron-Secret": "test_cron_secret_xyz"}
    dry_res = client.post(
        "/api/cron/migrate-blobs-to-gcs",
        headers=cron_headers,
        json={"batch_size": 10, "dry_run": True},
    )
    assert dry_res.status_code == 200
    dry_data = dry_res.json()
    assert dry_data["dry_run"] is True
    assert dry_data["media"]["scanned"] == 2
    assert dry_data["media"]["migrated"] == 0
    assert dry_data["media"]["bytes_freed"] == len(media_1_bytes) + len(media_2_bytes)
    assert dry_data["kyc"]["records_scanned"] == 1
    assert dry_data["kyc"]["documents_migrated"] == 0
    assert dry_data["kyc"]["bytes_freed"] == (
        len(kyc_rut) + len(kyc_ced) + len(kyc_bank) + len(kyc_photo)
    )
    assert fake_gcs.buckets == {}

    # 3. Verification failure must preserve DB bytes without data loss
    with patch(
        "backend.services.blob_migration_service.blob_exists_with_size", return_value=False
    ):
        fail_res = client.post(
            "/api/cron/migrate-blobs-to-gcs",
            headers=cron_headers,
            json={"batch_size": 10, "dry_run": False},
        )
    assert fail_res.status_code == 200
    fail_data = fail_res.json()
    assert len(fail_data["media"]["errors"]) == 2
    assert len(fail_data["kyc"]["errors"]) == 4
    assert fail_data["media"]["remaining_in_db"] == 2
    assert fail_data["kyc"]["remaining_records_in_db"] == 1

    assert db.query(MediaFile.file_bytes).filter(MediaFile.id == m1.id).scalar() == media_1_bytes
    assert db.query(ComplianceRecord.rut_file_bytes).filter(ComplianceRecord.id == rec.id).scalar() == kyc_rut

    # 4. Real execution migrates all blobs, nulls DB BYTEA, and preserves endpoint reads
    exec_res = client.post(
        "/api/cron/migrate-blobs-to-gcs",
        headers=cron_headers,
        json={"batch_size": 10, "dry_run": False},
    )
    assert exec_res.status_code == 200
    exec_data = exec_res.json()
    assert exec_data["dry_run"] is False
    assert exec_data["media"]["migrated"] == 2
    assert exec_data["media"]["remaining_in_db"] == 0
    assert exec_data["media"]["errors"] == []
    assert exec_data["kyc"]["documents_migrated"] == 4
    assert exec_data["kyc"]["remaining_records_in_db"] == 0
    assert exec_data["kyc"]["errors"] == []

    assert db.query(MediaFile.file_bytes).filter(MediaFile.id == m1.id).scalar() is None
    assert db.query(MediaFile.file_bytes).filter(MediaFile.id == m2.id).scalar() is None
    assert (
        db.query(
            ComplianceRecord.rut_file_bytes,
            ComplianceRecord.cedula_file_bytes,
            ComplianceRecord.bank_file_bytes,
            ComplianceRecord.profile_photo_file_bytes,
        )
        .filter(ComplianceRecord.id == rec.id)
        .first()
        == (None, None, None, None)
    )

    assert len(fake_gcs.buckets["tuempresainternacional-assets"]) == 2
    assert len(fake_gcs.buckets["tei-mlm-prod-kyc-private"]) == 4

    # Reads via HTTP endpoints transparently serve from GCS after migration
    assert client.get(f"/api/media/{m1.id}").content == media_1_bytes
    assert client.get(f"/api/media/{m2.id}").content == media_2_bytes

    owner_headers = _auth_header(holder)
    assert client.get(f"/api/kyc/document/{rec.id}/rut", headers=owner_headers).content == kyc_rut
    assert client.get(f"/api/kyc/document/{rec.id}/cedula", headers=owner_headers).content == kyc_ced
    assert client.get(f"/api/kyc/document/{rec.id}/bank", headers=owner_headers).content == kyc_bank
    assert client.get(f"/api/kyc/document/{rec.id}/photo", headers=owner_headers).content == kyc_photo
