import os

os.environ.setdefault("TESTING", "true")
os.environ.setdefault("SECRET_KEY", "test_secret_key_for_phase1_security_suite_123456")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database.connection import Base
import backend.database.models  # noqa: F401
from backend.database.models.binary_global import BinaryGlobalMember
from backend.database.models.binary_millionaire import BinaryMillionaireMember
from backend.database.models.matrix import MatrixMember
from backend.database.models.product import Product
from backend.database.models.sponsorship import SponsorshipCommission
from backend.database.models.unilevel import UnilevelMember
from backend.database.models.user import User
from backend.mlm.services.payment_service import process_post_payment_commissions

TEST_ENGINE = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=TEST_ENGINE)


@pytest.fixture(scope="function")
def db():
    Base.metadata.create_all(bind=TEST_ENGINE)
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=TEST_ENGINE)


def create_user(db, email: str, sponsor_id: int | None = None) -> User:
    username = email.split("@")[0]
    user = User(
        name=username.replace("_", " ").title(),
        email=email,
        username=username,
        status="pre-affiliate",
        referred_by_id=sponsor_id,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    # Ensure sponsor is registered in Unilevel/Millionaire if exists
    if sponsor_id:
        if not db.query(UnilevelMember).filter_by(user_id=sponsor_id).first():
            db.add(UnilevelMember(user_id=sponsor_id, level=1))
        if not db.query(BinaryMillionaireMember).filter_by(user_id=sponsor_id).first():
            db.add(
                BinaryMillionaireMember(
                    user_id=sponsor_id,
                    position="left",
                    global_position=1,
                    is_active=True,
                )
            )
        db.commit()
    return user


def test_consumer_activation_generic_purchase(db):
    """
    Scenario: User buys a generic product (non-activation).
    Expectation:
    1. Status -> active
    2. Registered in Unilevel and Millionaire
    3. NOT in Matrix
    4. NOT active in Global Binary (only pre-registered with is_active=False)
    5. NO Sponsorship Bonus when total_direct_bonus_pv == 0
    """
    sponsor = create_user(db, "sponsor_gen@test.com")
    user = create_user(db, "consumer_gen@test.com", sponsor.id)

    product = Product(
        name="Toothpaste",
        category="general",
        price_usd=10.0,
        pv=5,
        is_activation=False,
    )
    db.add(product)
    db.commit()

    process_post_payment_commissions(
        db,
        user_id=user.id,
        total_pv=5,
        is_activation=False,
        total_cop=45000.0,
    )

    db.refresh(user)
    assert user.status == "active", "User should be active after generic purchase"

    uni = db.query(UnilevelMember).filter_by(user_id=user.id).first()
    assert uni is not None, "Should be in Unilevel"

    mill = db.query(BinaryMillionaireMember).filter_by(user_id=user.id).first()
    assert mill is not None, "Should be in Millionaire"

    matrix = db.query(MatrixMember).filter_by(user_id=user.id).first()
    assert matrix is None, "Should NOT be in Matrix for generic purchase"

    globe = db.query(BinaryGlobalMember).filter_by(user_id=user.id).first()
    assert globe is None or globe.is_active is False, (
        "Should NOT be active in Global Binary for generic purchase"
    )

    spon_comm = db.query(SponsorshipCommission).filter_by(new_member_id=user.id).first()
    assert spon_comm is None, "Should NOT get Sponsorship Bonus for generic purchase"


def test_full_activation_package_purchase(db):
    """
    Scenario: User buys Activation Package with direct sponsor bonus.
    Expectation:
    1. Status -> active
    2. Registered in Unilevel & Millionaire
    3. Registered in Matrix
    4. Active in Global Binary (is_active=True)
    5. Sponsorship Bonus Generated ($9.7) and credited to sponsor via WalletLedgerService
    """
    sponsor = create_user(db, "sponsor_act@test.com")
    sponsor.status = "active"
    db.add(sponsor)
    db.commit()

    user = create_user(db, "affiliate_act@test.com", sponsor.id)

    product = Product(
        name="Activation Kit",
        category="packages",
        price_usd=147.0,
        pv=3,
        is_activation=True,
    )
    db.add(product)
    db.commit()

    process_post_payment_commissions(
        db,
        user_id=user.id,
        total_pv=3,
        is_activation=True,
        total_cop=600000.0,
        total_direct_bonus_pv=9.7,
        package_level=1,
    )

    db.refresh(user)
    db.refresh(sponsor)
    assert user.status == "active"

    matrix = db.query(MatrixMember).filter_by(user_id=user.id).first()
    assert matrix is not None, "Should be in Matrix after activation package"

    globe = db.query(BinaryGlobalMember).filter_by(user_id=user.id).first()
    assert globe is not None and globe.is_active is True, (
        "Should be active in Global Binary after activation package"
    )

    spon_comm = db.query(SponsorshipCommission).filter_by(new_member_id=user.id).first()
    assert spon_comm is not None, "Should get Sponsorship Bonus"
    assert float(spon_comm.commission_amount) == pytest.approx(9.7)
    assert float(sponsor.available_balance or 0) == pytest.approx(9.7)
