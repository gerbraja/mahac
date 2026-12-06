import os
import time
from datetime import datetime
from decimal import Decimal

os.environ["TESTING"] = "true"
os.environ["SECRET_KEY"] = "test_secret_key_for_phase1_security_suite_123456"
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["CRON_SECRET"] = "test_cron_secret_xyz"

import pytest
from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy import create_engine
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateTable

from backend.database.connection import Base, get_db
import backend.database.models  # noqa: F401
from backend.database.models.binary import BinaryCommission
from backend.database.models.binary_global import BinaryGlobalCommission
from backend.database.models.global_pool import (
    GlobalPool,
    GlobalPoolDistribution,
    GlobalPoolPayout,
)
from backend.database.models.matrix import MatrixCommission
from backend.database.models.merchant import Merchant, MerchantStatus
from backend.database.models.merchant_order import MerchantOrder, MerchantOrderItem
from backend.database.models.merchant_product import MerchantProduct
from backend.database.models.order import Order
from backend.database.models.payment_request import PaymentRequest
from backend.database.models.payment_transaction import PaymentTransaction
from backend.database.models.qualified_rank import QualifiedRank, UserQualifiedRank
from backend.database.models.sponsorship import SponsorshipCommission
from backend.database.models.unilevel import UnilevelCommission, UnilevelMember
from backend.database.models.user import User
from backend.database.models.wallet import WalletHistory
from backend.database.models.wallet_ledger import (
    LedgerImmutabilityError,
    WalletLedgerEntry,
)
from backend.database.models.wallet_transfer import WalletTransfer
from backend.database.models.withdrawal import WithdrawalRequest
from backend.database.models.withholding import WithholdingRecord
from backend.main import app
from backend.mlm.services.closing_service import (
    process_global_pool,
    process_monthly_closing,
)
from backend.routers.auth import pwd_context
from backend.services.wallet_ledger_service import (
    InsufficientFundsError,
    LedgerBalanceError,
    LedgerLeg,
    WalletLedgerService,
)
from backend.utils.auth import ALGORITHM, SECRET_KEY
from backend.utils.money import ZERO, to_decimal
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
    available_balance: float = 0.0,
    bank_balance: float = 0.0,
    verified_balance: float = 0.0,
    purchase_balance: float = 0.0,
    is_kyc_verified: bool = True,
    country: str = "Colombia",
) -> User:
    u = User(
        name=username.title(),
        username=username,
        email=f"{username}@example.com",
        password=pwd_context.hash("Secret123!"),
        transaction_pin=PIN_HASH,
        is_admin=is_admin,
        admin_role=admin_role,
        country=country,
        status="active",
        document_id=f"doc-{username}",
        referral_code=username,
        available_balance=available_balance,
        bank_balance=bank_balance,
        verified_balance=verified_balance,
        purchase_balance=purchase_balance,
        is_kyc_verified=is_kyc_verified,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def test_money_decimal_precision_and_numeric_18_4_ddl():
    assert to_decimal("0.1") + to_decimal("0.2") == Decimal("0.3000")
    assert to_decimal("10.12345") == Decimal("10.1235")
    assert to_decimal(None) == ZERO

    for bad in ("NaN", "Infinity", "-Infinity", "not-a-number", True):
        with pytest.raises(ValueError):
            to_decimal(bad)

    pg_dialect = postgresql.dialect()
    expected_numeric_cols = {
        User: ("available_balance", "bank_balance", "verified_balance", "purchase_balance", "crypto_balance"),
        WalletHistory: ("amount",),
        WalletTransfer: ("amount",),
        WithdrawalRequest: ("amount",),
        PaymentRequest: ("amount",),
        WithholdingRecord: ("gross_amount", "retefuente_amount", "reteica_amount", "total_withheld", "net_amount"),
        Order: ("total_usd", "total_cop", "total_pv", "shipping_cost_base", "shipping_tax_amount"),
        PaymentTransaction: ("amount",),
        MerchantOrder: ("total_amount_cop", "shipping_cost_cop", "commission_amount_cop"),
        MerchantOrderItem: ("unit_price_cop",),
        GlobalPool: ("total_accumulated", "current_balance"),
        GlobalPoolDistribution: ("total_distributed", "amount_per_user"),
        GlobalPoolPayout: ("amount",),
        UnilevelCommission: ("sale_amount", "commission_amount"),
        BinaryCommission: ("sale_amount", "commission_amount"),
        BinaryGlobalCommission: ("commission_amount",),
        MatrixCommission: ("amount",),
        SponsorshipCommission: ("package_amount", "commission_amount"),
        WalletLedgerEntry: ("amount", "signed_amount", "balance_before", "balance_after"),
    }

    for model, cols in expected_numeric_cols.items():
        ddl = str(CreateTable(model.__table__).compile(dialect=pg_dialect))
        for col in cols:
            assert f"{col} NUMERIC(18, 4)" in ddl, f"Missing NUMERIC(18, 4) for {model.__tablename__}.{col}"


def test_ledger_double_entry_immutability_idempotency_and_reversal(db):
    user = _create_user(db, "ledger_core_user", available_balance=50.0)

    # 1. Unbalanced journal is rejected
    with pytest.raises(LedgerBalanceError):
        WalletLedgerService.post_journal(
            db,
            event_type="bad_journal",
            legs=[
                LedgerLeg(account_code="user_available", signed_amount="10.0000", user=user),
                LedgerLeg(account_code="system_treasury", signed_amount="-9.9999"),
            ],
        )
    assert db.query(WalletLedgerEntry).count() == 0

    # 2. Overdraft rejected without mutating any balance
    with pytest.raises(InsufficientFundsError):
        WalletLedgerService.record_movement(
            db,
            user=user,
            account_code="user_available",
            delta="-50.0001",
            event_type="overdraft_attempt",
        )
    db.refresh(user)
    assert user.available_balance == 50.0
    assert db.query(WalletLedgerEntry).count() == 0

    # 3. Idempotent execution applies movement exactly once
    first_entries = WalletLedgerService.record_movement(
        db,
        user=user,
        account_code="user_available",
        delta="25.1250",
        event_type="commission_credit",
        idempotency_key="idem:credit:1",
        description="Crédito inicial exacto",
    )
    second_entries = WalletLedgerService.record_movement(
        db,
        user=user,
        account_code="user_available",
        delta="25.1250",
        event_type="commission_credit",
        idempotency_key="idem:credit:1",
        description="Reintento duplicado",
    )
    db.commit()
    db.refresh(user)

    assert [e.id for e in first_entries] == [e.id for e in second_entries]
    assert to_decimal(user.available_balance) == Decimal("75.1250")
    assert first_entries[0].balance_before == Decimal("50.0000")
    assert first_entries[0].balance_after == Decimal("75.1250")

    # 4. Append-only immutability blocks ORM UPDATE and DELETE
    target_entry = first_entries[0]
    target_entry.description = "tampered"
    with pytest.raises(LedgerImmutabilityError):
        db.flush()
    db.rollback()

    target_entry = db.query(WalletLedgerEntry).filter(WalletLedgerEntry.id == first_entries[0].id).first()
    db.delete(target_entry)
    with pytest.raises(LedgerImmutabilityError):
        db.flush()
    db.rollback()

    # 5. Balanced reversal restores balance
    journal_id = first_entries[0].journal_id
    rev_entries = WalletLedgerService.post_reversal(
        db,
        journal_id=journal_id,
        reason="Corrección contable aprobada",
        actor_user_id=user.id,
    )
    db.commit()
    db.refresh(user)

    assert len(rev_entries) == 2
    assert rev_entries[0].event_type == "reversal:commission_credit"
    assert to_decimal(user.available_balance) == Decimal("50.0000")

    audit = WalletLedgerService.verify_journal_integrity(db)
    assert audit["is_balanced"] is True
    assert audit["global_net_sum"] == "0.0000"
    assert audit["total_journals"] == 2


def test_wallet_core_flows_and_withdrawal_rejection_post_balanced_journals(client, db, monkeypatch):
    # Pin Bogota time to day 1 (release window) and then day 14 (withdrawal window)
    cutoff_day_1 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=BOGOTA_TZ)
    withdraw_day_14 = datetime(2026, 12, 14, 10, 0, 0, tzinfo=BOGOTA_TZ)

    admin = _create_user(db, "w_super", is_admin=True, admin_role="superadmin")
    alice = _create_user(
        db,
        "w_alice",
        available_balance=100.0,
        bank_balance=0.0,
        verified_balance=0.0,
        country="Panama",  # non-Colombia simplifies expected net after transfer-to-bank
    )
    bob = _create_user(db, "w_bob", available_balance=0.0, verified_balance=0.0, purchase_balance=0.0)
    merchant_user = _create_user(db, "w_merch", available_balance=0.0, country="Panama")

    db.add(
        UnilevelCommission(
            user_id=alice.id,
            sale_amount=200.0,
            commission_amount=60.0,
            level=2,
            type="unilevel",
            created_at=datetime(2026, 11, 20, 12, 0, 0),
        )
    )
    db.add(Merchant(user_id=merchant_user.id, name="Tienda Ledger", commission_margin=10.0))
    db.commit()

    # 1. Release day 1 -> moves 60.0 from available to vault (bank_balance)
    monkeypatch.setattr("backend.routers.wallet_modules.common.now_bogota", lambda: cutoff_day_1)
    r_rel = client.post("/api/wallet/release", json={"confirm": True}, headers=_auth_header(alice))
    assert r_rel.status_code == 200

    # 2. Transfer from vault to verified_balance (Banco)
    monkeypatch.setattr("backend.routers.wallet_modules.balances.now_bogota", lambda: cutoff_day_1)
    r_bank = client.post("/api/wallet/transfer-to-bank", headers=_auth_header(alice))
    assert r_bank.status_code == 200
    assert r_bank.json()["net_transferred"] == pytest.approx(60.0, rel=1e-4)

    # 3. P2P bank transfer Alice -> Bob ($20 USD) + consumption P2P ($10 USD)
    r_p2p_bank = client.post(
        "/api/wallet/transfer",
        json={
            "recipient_identifier": bob.username,
            "amount": 20.0,
            "pin": "123456",
            "source_wallet": "bank",
        },
        headers=_auth_header(alice),
    )
    assert r_p2p_bank.status_code == 200

    r_p2p_cons = client.post(
        "/api/wallet/transfer",
        json={
            "recipient_identifier": bob.username,
            "amount": 10.0,
            "pin": "123456",
            "source_wallet": "consumption",
        },
        headers=_auth_header(alice),
    )
    assert r_p2p_cons.status_code == 200

    # 4. POS request & approval (Alice available_balance -> Merchant + system_fees)
    pos_req = PaymentRequest(merchant_id=merchant_user.id, customer_id=alice.id, amount=15.0, status="pending")
    db.add(pos_req)
    db.commit()
    db.refresh(pos_req)

    r_pos = client.post(
        f"/api/wallet/pos/approve/{pos_req.id}",
        json={"pin": "123456"},
        headers=_auth_header(alice),
    )
    assert r_pos.status_code == 200

    # 5. Withdrawal request on day 14 & admin reject -> single refund to verified_balance only!
    monkeypatch.setattr("backend.routers.wallet_modules.balances.now_bogota", lambda: withdraw_day_14)
    r_wd = client.post(
        "/api/wallet/withdraw",
        json={"amount": 20.0, "payment_info": "Bancolombia 123", "pin": "123456"},
        headers=_auth_header(alice),
    )
    assert r_wd.status_code == 200
    wd_row = db.query(WithdrawalRequest).filter(WithdrawalRequest.user_id == alice.id).first()
    assert wd_row is not None

    db.refresh(alice)
    avail_before_reject = alice.available_balance
    bank_before_reject = alice.bank_balance
    verified_before_reject = alice.verified_balance

    r_reject = client.post(
        f"/api/admin/withdrawals/{wd_row.id}/reject",
        json={"reason": "Cuenta bancaria errónea"},
        headers=_auth_header(admin),
    )
    assert r_reject.status_code == 200

    db.refresh(alice)
    # Bug fix check: rejecting withdrawal refunds verified_balance once, without double-crediting vault + available!
    assert alice.available_balance == pytest.approx(avail_before_reject, rel=1e-4)
    assert alice.bank_balance == pytest.approx(bank_before_reject, rel=1e-4)
    assert alice.verified_balance == pytest.approx(verified_before_reject + wd_row.amount, rel=1e-4)

    audit = WalletLedgerService.verify_journal_integrity(db)
    assert audit["is_balanced"] is True
    assert audit["global_net_sum"] == "0.0000"
    assert audit["total_journals"] >= 6

    for u in (alice, bob, merchant_user):
        rec = WalletLedgerService.reconcile_user_balances(db, u.id)
        assert rec is not None
        assert rec["all_buckets_in_sync"] is True


def test_store_checkout_escrow_release_and_closings_post_balanced_journals(client, db):
    buyer = _create_user(db, "st_buyer", purchase_balance=200.0)
    seller = _create_user(db, "st_seller", available_balance=0.0)
    sponsor = _create_user(db, "cl_sponsor", available_balance=0.0)
    member = _create_user(db, "cl_member", available_balance=0.0)
    diamond = _create_user(db, "cl_diamond", available_balance=0.0)

    store = Merchant(
        user_id=seller.id,
        name="Tienda Ledger Virtual",
        store_slug="tienda-ledger-virtual",
        is_virtual_store=True,
        is_approved_virtual_store=True,
        status=MerchantStatus.active,
        commission_margin=10.0,
    )
    db.add(store)
    db.commit()
    db.refresh(store)

    prod = MerchantProduct(
        merchant_id=store.id,
        name="Producto Ledger",
        price_cop=90000.0,
        stock=10,
        active=True,
    )
    db.add(prod)
    db.commit()
    db.refresh(prod)

    # 1. Virtual store checkout (escrow) -> debits buyer, credits system_escrow
    res_co = client.post(
        f"/api/stores/{store.store_slug}/checkout",
        json={
            "items": [{"product_id": prod.id, "quantity": 1}],
            "payment_mode": "escrow",
            "pin": "123456",
        },
        headers=_auth_header(buyer),
    )
    assert res_co.status_code == 200
    m_order_id = res_co.json()["order_id"]

    # Fast-forward MerchantOrder to delivered_pending_release with past release_at and trigger cron
    m_order = db.query(MerchantOrder).filter(MerchantOrder.id == m_order_id).first()
    m_order.status = "delivered_pending_release"
    m_order.release_at = datetime(2020, 1, 1, 0, 0, 0)
    db.commit()

    res_escrow = client.post(
        "/api/store/orders/cron/release-escrow",
        headers={"X-Cron-Secret": "test_cron_secret_xyz"},
    )
    assert res_escrow.status_code == 200
    assert "1 pedidos liberados" in res_escrow.json()["message"]

    # 2. Monthly closing & Global pool
    s_node = UnilevelMember(user_id=sponsor.id, level=0)
    db.add(s_node)
    db.commit()
    db.refresh(s_node)
    db.add(UnilevelMember(user_id=member.id, sponsor_id=s_node.id, level=1))
    db.add(
        UnilevelCommission(
            user_id=member.id,
            sale_amount=1000.0,
            commission_amount=80.0,
            level=1,
            type="unilevel",
            created_at=datetime(2026, 11, 15, 12, 0, 0),
        )
    )
    rank = QualifiedRank(name="Diamante", matrix_id_required=100000, reward_amount=0.0)
    db.add(rank)
    db.commit()
    db.refresh(rank)
    db.add(UserQualifiedRank(user_id=diamond.id, rank_id=rank.id))
    db.add(
        Order(
            user_id=diamond.id,
            total_usd=1000.0,
            total_cop=4500000.0,
            total_pv=1000.0,
            status="paid",
            created_at=datetime(2026, 11, 10, 12, 0, 0),
        )
    )
    db.add(GlobalPool(name="Master Pool", total_accumulated=500.0, current_balance=500.0))
    db.commit()

    closing_res = process_monthly_closing(db, period="2026-11")
    assert len(closing_res) == 1
    pool_res = process_global_pool(db, period="2026-11")
    assert len(pool_res["distributions"]) == 1
    assert pool_res["distributions"][0]["count"] == 1

    audit = WalletLedgerService.verify_journal_integrity(db)
    assert audit["is_balanced"] is True
    assert audit["global_net_sum"] == "0.0000"

    for u in (buyer, seller, sponsor, diamond):
        rec = WalletLedgerService.reconcile_user_balances(db, u.id)
        assert rec is not None
        assert rec["all_buckets_in_sync"] is True


def test_ledger_endpoints_rbac_pagination_audit_and_superadmin_reversal(client, db):
    superadmin = _create_user(db, "lg_super", is_admin=True, admin_role="superadmin")
    country_admin = _create_user(db, "lg_cadmin", is_admin=True, admin_role="country_admin")
    member = _create_user(db, "lg_member", available_balance=10.0)
    other = _create_user(db, "lg_other", available_balance=10.0)

    e1 = WalletLedgerService.record_movement(
        db,
        user=member,
        account_code="user_available",
        delta="15.0000",
        event_type="bonus_a",
        description="Bono A",
    )
    WalletLedgerService.record_movement(
        db,
        user=other,
        account_code="user_available",
        delta="25.0000",
        event_type="bonus_b",
        description="Bono B",
    )
    db.commit()

    # 1. Member sees only own entries
    my_res = client.get("/api/ledger/my-entries?limit=10&offset=0", headers=_auth_header(member))
    assert my_res.status_code == 200
    my_data = my_res.json()
    assert my_data["total"] == 1
    assert my_data["entries"][0]["user_id"] == member.id
    assert my_data["entries"][0]["signed_amount"] == "15.0000"
    assert my_data["entries"][0]["balance_after"] == "25.0000"

    # 2. RBAC blocks non-superadmin (member & country_admin) on admin audit/reconcile/reverse
    jid = e1[0].journal_id
    for actor in (member, country_admin):
        assert client.get("/api/ledger/admin/audit", headers=_auth_header(actor)).status_code == 403
        assert (
            client.get(f"/api/ledger/admin/reconcile/{member.id}", headers=_auth_header(actor)).status_code
            == 403
        )
        assert (
            client.post(
                f"/api/ledger/admin/reverse/{jid}",
                json={"reason": "Unauthorized"},
                headers=_auth_header(actor),
            ).status_code
            == 403
        )

    # 3. Superadmin audit & reconcile
    audit_res = client.get("/api/ledger/admin/audit", headers=_auth_header(superadmin))
    assert audit_res.status_code == 200
    assert audit_res.json()["is_balanced"] is True
    assert audit_res.json()["global_net_sum"] == "0.0000"

    rec_res = client.get(f"/api/ledger/admin/reconcile/{member.id}", headers=_auth_header(superadmin))
    assert rec_res.status_code == 200
    assert rec_res.json()["all_buckets_in_sync"] is True

    # 4. Superadmin reversal & idempotent repeat
    rev1 = client.post(
        f"/api/ledger/admin/reverse/{jid}",
        json={"reason": "Ajuste administrativo"},
        headers=_auth_header(superadmin),
    )
    assert rev1.status_code == 200
    rev2 = client.post(
        f"/api/ledger/admin/reverse/{jid}",
        json={"reason": "Reintento de ajuste"},
        headers=_auth_header(superadmin),
    )
    assert rev2.status_code == 200
    assert rev1.json()["reversal_journal_id"] == rev2.json()["reversal_journal_id"]

    db.refresh(member)
    assert to_decimal(member.available_balance) == Decimal("10.0000")

    audit_after = client.get("/api/ledger/admin/audit", headers=_auth_header(superadmin))
    assert audit_after.status_code == 200
    assert audit_after.json()["is_balanced"] is True
    assert audit_after.json()["global_net_sum"] == "0.0000"
