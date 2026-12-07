import json
import os
import time
from datetime import datetime, timedelta

os.environ["TESTING"] = "true"
os.environ["SECRET_KEY"] = "test_secret_key_for_phase1_security_suite_123456"
os.environ["DATABASE_URL"] = "sqlite:///:memory:"

import pytest
from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database.connection import Base, get_db
import backend.database.models  # noqa: F401
from backend.database.models.compliance_record import ComplianceRecord
from backend.database.models.order import Order
from backend.database.models.order_item import OrderItem
from backend.database.models.product import Product
from backend.database.models.sponsorship import SponsorshipCommission
from backend.database.models.user import User
from backend.database.models.wallet_transfer import WalletTransfer
from backend.database.models.withholding import WithholdingRecord
from backend.main import app
from backend.routers.auth import pwd_context
from backend.services.wallet_ledger_service import LedgerLeg, WalletLedgerService
from backend.utils.auth import ALGORITHM, SECRET_KEY
from backend.utils.rate_limit import limiter, reset_rate_limiter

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
    limiter.enabled = False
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
    name: str | None = None,
    country: str = "Colombia",
    status: str = "active",
    document_id: str | None = None,
    is_admin: bool = False,
    admin_role: str | None = None,
    admin_country: str | None = None,
) -> User:
    u = User(
        name=name or username.replace("_", " ").title(),
        username=username,
        email=f"{username}@example.com",
        password=pwd_context.hash("Secret123!"),
        transaction_pin=PIN_HASH,
        is_admin=is_admin,
        admin_role=admin_role,
        admin_country=admin_country,
        country=country,
        status=status,
        document_id=document_id or f"DOC-{username}",
        referral_code=username,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _capture_sql(fn):
    executed_sql: list[str] = []

    def listener(conn, cursor, statement, parameters, context, executemany):
        executed_sql.append(statement)

    event.listen(TEST_ENGINE, "before_cursor_execute", listener)
    try:
        result = fn()
    finally:
        event.remove(TEST_ENGINE, "before_cursor_execute", listener)
    return result, executed_sql


def test_admin_users_pagination_search_status_and_country_isolation(client, db):
    superadmin = _create_user(
        db, "page_superadmin", is_admin=True, admin_role="superadmin", document_id="100000"
    )
    col_admin = _create_user(
        db,
        "page_col_admin",
        is_admin=True,
        admin_role="country_admin",
        admin_country="Colombia",
        document_id="100001",
    )
    empty_country_admin = _create_user(
        db,
        "page_empty_admin",
        is_admin=True,
        admin_role="country_admin",
        admin_country="",
        document_id="100002",
    )

    m1 = _create_user(
        db, "member_alpha", name="Ana Alvarez", country="Colombia", status="active", document_id="99887701"
    )
    m2 = _create_user(
        db, "member_beta", name="Beto Benitez", country="Colombia", status="pre-affiliate", document_id="99887702"
    )
    m3 = _create_user(
        db, "member_gamma", name="Carlos Castro", country="Panama", status="active", document_id="99887703"
    )
    assert m1 and m2 and m3

    # Legacy mode returns plain list + pagination headers
    legacy_res = client.get("/api/admin/users", headers=_auth_header(superadmin))
    assert legacy_res.status_code == 200
    legacy_data = legacy_res.json()
    assert isinstance(legacy_data, list)
    assert len(legacy_data) == 6
    assert legacy_res.headers["X-Total-Count"] == "6"
    assert legacy_res.headers["X-Has-More"] == "false"

    # Paginated slices cover all 6 records with zero overlap/omissions
    seen_ids: list[int] = []
    for offset_val, expected_len, expected_more in [(0, 2, True), (2, 2, True), (4, 2, False)]:
        page_res = client.get(
            f"/api/admin/users?paginated=true&limit=2&offset={offset_val}",
            headers=_auth_header(superadmin),
        )
        assert page_res.status_code == 200
        body = page_res.json()
        assert body["total"] == 6
        assert body["limit"] == 2
        assert body["offset"] == offset_val
        assert body["has_more"] is expected_more
        assert len(body["items"]) == expected_len
        assert page_res.headers["X-Total-Count"] == "6"
        assert page_res.headers["X-Has-More"] == ("true" if expected_more else "false")
        seen_ids.extend(item["id"] for item in body["items"])

    assert len(set(seen_ids)) == 6

    # Search by document_id + name + status filter
    doc_res = client.get(
        "/api/admin/users?paginated=true&search=99887702",
        headers=_auth_header(superadmin),
    )
    assert doc_res.status_code == 200
    assert doc_res.json()["total"] == 1
    assert doc_res.json()["items"][0]["username"] == "member_beta"

    pre_res = client.get(
        "/api/admin/users?paginated=true&status=pre-affiliate",
        headers=_auth_header(superadmin),
    )
    assert pre_res.status_code == 200
    assert pre_res.json()["total"] == 1
    assert pre_res.json()["items"][0]["username"] == "member_beta"

    # Country admin sees only Colombia users even if asking for Panama
    col_res = client.get(
        "/api/admin/users?paginated=true&country=Panama",
        headers=_auth_header(col_admin),
    )
    assert col_res.status_code == 200
    col_body = col_res.json()
    assert col_body["total"] == 5
    assert all(u["country"] == "Colombia" for u in col_body["items"])

    # Country admin with no assigned country gets empty result
    empty_res = client.get(
        "/api/admin/users?paginated=true",
        headers=_auth_header(empty_country_admin),
    )
    assert empty_res.status_code == 200
    assert empty_res.json()["total"] == 0
    assert empty_res.json()["items"] == []


def test_orders_pagination_search_status_counts_and_no_n_plus_one(client, db):
    admin = _create_user(db, "ord_superadmin", is_admin=True, admin_role="superadmin")
    product_a = Product(name="Franquicia Gold Pack", category="packages", price_usd=100.0)
    product_b = Product(name="Cafe Organico TEI", category="products", price_usd=25.0)
    db.add_all([product_a, product_b])
    db.commit()
    db.refresh(product_a)
    db.refresh(product_b)

    base_time = datetime(2026, 6, 1, 10, 0, 0)
    distinct_users: list[User] = []
    created_orders: list[Order] = []

    for i in range(12):
        buyer = _create_user(
            db,
            f"ord_buyer_{i}",
            name=f"Comprador Numero {i}",
            country="Colombia" if i % 2 == 0 else "Panama",
        )
        distinct_users.append(buyer)
        st = "completado" if i < 5 else ("enviado" if i < 8 else "reservado")
        order = Order(
            user_id=buyer.id,
            total_usd=100.0 + i,
            total_cop=450000.0 + i * 1000,
            total_pv=50.0,
            status=st,
            shipping_type="delivery",
            tracking_number=f"TRK-{1000 + i}" if st == "enviado" else None,
            created_at=base_time + timedelta(minutes=i),
        )
        db.add(order)
        db.flush()
        db.add(
            OrderItem(
                order_id=order.id,
                product_id=product_a.id if i % 2 == 0 else product_b.id,
                product_name=product_a.name if i % 2 == 0 else product_b.name,
                quantity=1,
                subtotal_usd=100.0,
                subtotal_cop=450000.0,
                subtotal_pv=50.0,
            )
        )
        # Add a second item with matching product_name on order 0 to verify EXISTS doesn't duplicate row
        if i == 0:
            db.add(
                OrderItem(
                    order_id=order.id,
                    product_id=product_a.id,
                    product_name="Franquicia Gold Extra",
                    quantity=1,
                    subtotal_usd=50.0,
                    subtotal_cop=225000.0,
                    subtotal_pv=25.0,
                )
            )
        created_orders.append(order)

    # Guest order (user_id=None)
    guest_order = Order(
        user_id=None,
        guest_info=json.dumps({"name": "Invitado Especial", "email": "guest_vip@example.com"}),
        total_usd=25.0,
        total_cop=112500.0,
        total_pv=10.0,
        status="completado",
        shipping_type="delivery",
        created_at=base_time + timedelta(minutes=20),
    )
    db.add(guest_order)
    db.flush()
    db.add(
        OrderItem(
            order_id=guest_order.id,
            product_id=product_b.id,
            product_name=product_b.name,
            quantity=1,
            subtotal_usd=25.0,
            subtotal_cop=112500.0,
            subtotal_pv=10.0,
        )
    )
    db.commit()

    # Legacy mode returns full plain list + X-Total-Count
    legacy_res = client.get("/api/orders/", headers=_auth_header(admin))
    assert legacy_res.status_code == 200
    assert isinstance(legacy_res.json(), list)
    assert len(legacy_res.json()) == 13
    assert legacy_res.headers["X-Total-Count"] == "13"

    # Paginated + status filter returns global status_counts before status filter
    comp_res = client.get(
        "/api/orders/?paginated=true&status=completado&limit=2&offset=0",
        headers=_auth_header(admin),
    )
    assert comp_res.status_code == 200
    comp_body = comp_res.json()
    assert comp_body["total"] == 6  # 5 buyers + 1 guest
    assert comp_body["has_more"] is True
    assert len(comp_body["items"]) == 2
    assert all(o["status"] == "completado" for o in comp_body["items"])
    assert comp_body["status_counts"]["all"] == 13
    assert comp_body["status_counts"]["completado"] == 6
    assert comp_body["status_counts"]["enviado"] == 3
    assert comp_body["status_counts"]["reservado"] == 4

    # Search by #id, tracking_number, user.name, guest email, and product_name (no duplicate order 0)
    id_res = client.get(
        f"/api/orders/?paginated=true&search=%23{created_orders[3].id}",
        headers=_auth_header(admin),
    )
    assert id_res.status_code == 200
    assert id_res.json()["total"] == 1
    assert id_res.json()["items"][0]["id"] == created_orders[3].id

    trk_res = client.get(
        "/api/orders/?paginated=true&search=TRK-1006",
        headers=_auth_header(admin),
    )
    assert trk_res.status_code == 200
    assert trk_res.json()["total"] == 1

    guest_res = client.get(
        "/api/orders/?paginated=true&search=guest_vip",
        headers=_auth_header(admin),
    )
    assert guest_res.status_code == 200
    assert guest_res.json()["total"] == 1
    assert guest_res.json()["items"][0]["id"] == guest_order.id

    prod_res = client.get(
        "/api/orders/?paginated=true&search=Franquicia%20Gold&limit=50",
        headers=_auth_header(admin),
    )
    assert prod_res.status_code == 200
    prod_ids = [o["id"] for o in prod_res.json()["items"]]
    assert len(prod_ids) == 6  # even indices 0,2,4,6,8,10 -> order 0 returned once!
    assert len(set(prod_ids)) == 6

    # Anti-N+1 verification over 13 orders from 12 distinct users
    full_page_res, sql_list = _capture_sql(
        lambda: client.get("/api/orders/?paginated=true&limit=50&offset=0", headers=_auth_header(admin))
    )
    assert full_page_res.status_code == 200
    assert len(full_page_res.json()["items"]) == 13
    # Verify joined user data is hydrated
    buyer_orders_in_resp = [o for o in full_page_res.json()["items"] if o["user_id"] is not None]
    assert all(o["user"] and o["user"]["name"].startswith("Comprador Numero") for o in buyer_orders_in_resp)
    # Bounded SQL statements: auth + status_counts + count + orders(LEFT OUTER JOIN users) + selectinload(items)
    assert len(sql_list) <= 6, f"Expected <=6 SQL queries (no N+1), got {len(sql_list)}: {sql_list}"

    # /api/orders/my pagination
    first_buyer = distinct_users[0]
    for extra in range(3):
        extra_ord = Order(
            user_id=first_buyer.id,
            total_usd=10.0 + extra,
            total_cop=45000.0,
            total_pv=5.0,
            status="completado",
            shipping_type="delivery",
            created_at=base_time + timedelta(hours=extra + 1),
        )
        db.add(extra_ord)
    db.commit()

    my_res = client.get(
        "/api/orders/my?paginated=true&limit=2&offset=0",
        headers=_auth_header(first_buyer),
    )
    assert my_res.status_code == 200
    my_body = my_res.json()
    assert my_body["total"] == 4
    assert my_body["has_more"] is True
    assert len(my_body["items"]) == 2


def test_kyc_admin_records_pagination_search_status_no_n_plus_one_and_deferred_bytea(client, db):
    admin = _create_user(db, "kyc_super_page", is_admin=True, admin_role="superadmin")
    base_time = datetime(2026, 7, 1, 8, 0, 0)

    for i in range(10):
        holder = _create_user(
            db,
            f"kyc_holder_{i}",
            name=f"Titular KYC {i}",
            country="Colombia",
            document_id=f"5500{i}",
        )
        st = None if i == 0 else ("pending" if i < 4 else ("approved" if i < 8 else "rejected"))
        rec = ComplianceRecord(
            user_id=holder.id,
            country="Colombia",
            status=st,
            rut_nit=f"9005500{i}-1",
            rut_file_bytes=b"%PDF-1.4\n%legacy\n%%EOF" if i == 0 else None,
            rut_filename="rut.pdf" if i == 0 else None,
            rut_mime_type="application/pdf" if i == 0 else None,
            created_at=base_time + timedelta(minutes=i),
        )
        db.add(rec)
    db.commit()

    # Legacy plain list
    legacy_res = client.get("/api/kyc/admin/records", headers=_auth_header(admin))
    assert legacy_res.status_code == 200
    assert isinstance(legacy_res.json(), list)
    assert len(legacy_res.json()) == 10
    assert legacy_res.headers["X-Total-Count"] == "10"

    # Paginated status=pending includes NULL status row
    pend_res = client.get(
        "/api/kyc/admin/records?paginated=true&status=pending&limit=2&offset=0",
        headers=_auth_header(admin),
    )
    assert pend_res.status_code == 200
    pend_body = pend_res.json()
    assert pend_body["total"] == 4
    assert pend_body["has_more"] is True
    assert pend_body["status_counts"] == {"pending": 4, "approved": 4, "rejected": 2, "all": 10}

    # Search by rut_nit
    search_res = client.get(
        "/api/kyc/admin/records?paginated=true&search=90055007",
        headers=_auth_header(admin),
    )
    assert search_res.status_code == 200
    assert search_res.json()["total"] == 1
    assert search_res.json()["items"][0]["user_document"] == "55007"

    # Anti-N+1 AND deferred BYTEA columns verification
    page_res, sql_list = _capture_sql(
        lambda: client.get(
            "/api/kyc/admin/records?paginated=true&limit=50&offset=0",
            headers=_auth_header(admin),
        )
    )
    assert page_res.status_code == 200
    assert len(page_res.json()["items"]) == 10
    assert len(sql_list) <= 6, f"Expected <=6 SQL queries (no N+1 on users), got {len(sql_list)}: {sql_list}"
    for stmt in sql_list:
        for col in (
            "rut_file_bytes",
            "cedula_file_bytes",
            "bank_file_bytes",
            "profile_photo_file_bytes",
        ):
            assert col not in stmt


def test_wallet_transfers_withholding_summary_and_ledger_pagination_no_n_plus_one(client, db):
    main_user = _create_user(db, "wallet_owner", name="Dueño Billetera")
    base_time = datetime(2026, 8, 1, 9, 0, 0)

    # 1. Create 15 transfers to 15 distinct counterparties
    peers: list[User] = []
    for i in range(15):
        peer = _create_user(db, f"peer_user_{i}", name=f"Amigo {i}")
        peers.append(peer)
        tx = WalletTransfer(
            sender_id=main_user.id if i % 2 == 0 else peer.id,
            recipient_id=peer.id if i % 2 == 0 else main_user.id,
            amount=12.50 + i,
            status="completed",
            transfer_type="p2p",
            created_at=base_time + timedelta(minutes=i),
        )
        db.add(tx)

    # 2. Create 5 WithholdingRecord entries across 2025 & 2026
    for i in range(5):
        wh = WithholdingRecord(
            user_id=main_user.id,
            country="Colombia",
            city="Bogotá",
            fiscal_year=2025 if i < 2 else 2026,
            release_type="general",
            gross_amount=100.0,
            retefuente_pct=6.0,
            retefuente_amount=6.0,
            reteica_pct=0.966,
            reteica_amount=0.97,
            total_withheld=6.97,
            net_amount=93.03,
            created_at=base_time + timedelta(minutes=i),
        )
        db.add(wh)

    # 3. Create 6 SponsorshipCommission entries for 6 distinct direct referrals
    for i in range(6):
        ref_user = peers[i]
        sc = SponsorshipCommission(
            sponsor_id=main_user.id,
            new_member_id=ref_user.id,
            package_amount=100.0,
            commission_amount=9.7,
            status="paid",
            created_at=base_time + timedelta(minutes=i),
        )
        db.add(sc)
    db.commit()

    # Transfers legacy list
    tx_legacy = client.get("/api/wallet/transfers/history", headers=_auth_header(main_user))
    assert tx_legacy.status_code == 200
    assert isinstance(tx_legacy.json(), list)
    assert len(tx_legacy.json()) == 15
    assert tx_legacy.headers["X-Total-Count"] == "15"

    # Transfers paginated page 2
    tx_page2 = client.get(
        "/api/wallet/transfers/history?paginated=true&limit=5&offset=5",
        headers=_auth_header(main_user),
    )
    assert tx_page2.status_code == 200
    tx_body = tx_page2.json()
    assert tx_body["total"] == 15
    assert tx_body["limit"] == 5
    assert tx_body["offset"] == 5
    assert tx_body["has_more"] is True
    assert len(tx_body["items"]) == 5
    assert all(item["counterparty"].startswith("peer_user_") for item in tx_body["items"])

    # Anti-N+1 on /api/wallet/transfers/history for 15 distinct counterparties
    tx_all, tx_sql = _capture_sql(
        lambda: client.get(
            "/api/wallet/transfers/history?paginated=true&limit=50&offset=0",
            headers=_auth_header(main_user),
        )
    )
    assert tx_all.status_code == 200
    assert len(tx_all.json()["items"]) == 15
    # Auth query + count query + transfers query + 1 batch IN (...) users query = <= 5
    assert len(tx_sql) <= 5, f"Expected <=5 SQL queries (no N+1), got {len(tx_sql)}: {tx_sql}"

    # Withholding history pagination + year filter
    wh_legacy = client.get("/api/wallet/withholding/history", headers=_auth_header(main_user))
    assert wh_legacy.status_code == 200
    assert len(wh_legacy.json()) == 5

    wh_page = client.get(
        "/api/wallet/withholding/history?paginated=true&year=2026&limit=2&offset=0",
        headers=_auth_header(main_user),
    )
    assert wh_page.status_code == 200
    wh_body = wh_page.json()
    assert wh_body["total"] == 3
    assert wh_body["has_more"] is True
    assert len(wh_body["items"]) == 2
    assert all(item["fiscal_year"] == 2026 for item in wh_body["items"])

    # Wallet summary tx_limit/tx_offset + no N+1 on sponsorship referrals
    sum_res, sum_sql = _capture_sql(
        lambda: client.get(
            "/api/wallet/summary?tx_limit=2&tx_offset=0",
            headers=_auth_header(main_user),
        )
    )
    assert sum_res.status_code == 200
    sum_body = sum_res.json()
    sponsorship = sum_body["earnings_by_source"]["sponsorship"]
    assert sponsorship["count"] == 6
    assert sponsorship["total"] == pytest.approx(6 * 9.7)
    assert len(sponsorship["transactions"]) == 2
    assert sponsorship["has_more"] is True
    assert sum_body["pagination"] == {"tx_limit": 2, "tx_offset": 0}
    user_selects = [s for s in sum_sql if "FROM users" in s]
    # 1 auth SELECT + 1 batch IN (...) for sponsorship members = 2 total (NOT 7)
    assert len(user_selects) <= 2, f"Expected <=2 user SELECTs in summary, got {len(user_selects)}: {user_selects}"

    # Ledger entries pagination + headers + account_code filter
    for idx in range(3):
        WalletLedgerService.post_journal(
            db,
            event_type="commission_credit",
            reference_type="test",
            reference_id=f"j_{idx}",
            idempotency_key=f"test_page_ledger_{idx}",
            description=f"Movimiento {idx}",
            legs=[
                LedgerLeg(account_code="user_verified", signed_amount="25.0000", user=main_user),
                LedgerLeg(account_code="system_treasury", signed_amount="-25.0000"),
            ],
        )
    db.commit()

    ledger_res = client.get(
        "/api/ledger/my-entries?limit=2&offset=0&account_code=user_verified",
        headers=_auth_header(main_user),
    )
    assert ledger_res.status_code == 200
    ledger_body = ledger_res.json()
    assert ledger_body["total"] == 3
    assert ledger_body["limit"] == 2
    assert ledger_body["offset"] == 0
    assert ledger_body["has_more"] is True
    assert len(ledger_body["entries"]) == 2
    assert ledger_res.headers["X-Total-Count"] == "3"
    assert ledger_res.headers["X-Has-More"] == "true"
