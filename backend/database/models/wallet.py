from datetime import datetime
from sqlalchemy import Column, DateTime, ForeignKey, Integer, String

from backend.database.connection import Base
from backend.utils.money import MoneyNumeric
from backend.utils.timezone import utc_now


class WalletHistory(Base):
    __tablename__ = "wallet_history"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    amount = Column(MoneyNumeric(), nullable=False)
    transaction_type = Column(String(50), nullable=False)
    description = Column(String(500), nullable=True)
    reference_id = Column(String(100), nullable=True)
    created_at = Column(DateTime, default=utc_now, index=True)
