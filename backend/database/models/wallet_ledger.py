from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    event,
)
from backend.database.connection import Base
from backend.utils.money import StrictDecimalNumeric
from backend.utils.timezone import utc_now


class LedgerImmutabilityError(RuntimeError):
    """Raised when application code attempts to UPDATE or DELETE an immutable ledger row."""


class WalletLedgerEntry(Base):
    """
    Immutable append-only double-entry ledger line.
    Every journal (grouped by `journal_id`) must balance to exact 0.0000 in Decimal arithmetic.
    """

    __tablename__ = "wallet_ledger_entries"

    id = Column(Integer, primary_key=True, index=True)
    journal_id = Column(String(64), nullable=False, index=True)
    leg_index = Column(Integer, nullable=False, default=0)
    idempotency_key = Column(String(160), nullable=True, index=True)

    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    account_code = Column(String(50), nullable=False, index=True)
    entry_type = Column(String(10), nullable=False)  # "debit" | "credit"

    amount = Column(StrictDecimalNumeric(), nullable=False)
    signed_amount = Column(StrictDecimalNumeric(), nullable=False)
    currency = Column(String(10), nullable=False, default="USD")

    balance_before = Column(StrictDecimalNumeric(), nullable=True)
    balance_after = Column(StrictDecimalNumeric(), nullable=True)

    event_type = Column(String(60), nullable=False, index=True)
    reference_type = Column(String(50), nullable=True, index=True)
    reference_id = Column(String(100), nullable=True, index=True)
    description = Column(String(500), nullable=True)
    actor_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)

    created_at = Column(DateTime, default=utc_now, nullable=False, index=True)

    __table_args__ = (
        UniqueConstraint("journal_id", "leg_index", name="uq_wallet_ledger_journal_leg"),
        UniqueConstraint("idempotency_key", "leg_index", name="uq_wallet_ledger_idempotency_leg"),
        CheckConstraint("amount > 0", name="ck_wallet_ledger_amount_positive"),
        CheckConstraint("entry_type IN ('debit', 'credit')", name="ck_wallet_ledger_entry_type"),
    )


@event.listens_for(WalletLedgerEntry, "before_update")
def _prevent_ledger_entry_update(mapper, connection, target):
    raise LedgerImmutabilityError(
        "Los asientos de wallet_ledger_entries son inmutables y no pueden modificarse; usa un asiento de reverso."
    )


@event.listens_for(WalletLedgerEntry, "before_delete")
def _prevent_ledger_entry_delete(mapper, connection, target):
    raise LedgerImmutabilityError(
        "Los asientos de wallet_ledger_entries son inmutables y no pueden eliminarse; usa un asiento de reverso."
    )
