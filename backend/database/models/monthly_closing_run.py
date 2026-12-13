from datetime import datetime
from sqlalchemy import Column, DateTime, Float, Integer, String, UniqueConstraint

from backend.database.connection import Base
from backend.utils.timezone import utc_now


class MonthlyClosingRun(Base):
    """Idempotency ledger guaranteeing each closing type runs at most once per YYYY-MM period."""

    __tablename__ = "monthly_closing_runs"
    __table_args__ = (
        UniqueConstraint("closing_type", "period", name="uq_monthly_closing_type_period"),
    )

    id = Column(Integer, primary_key=True, index=True)
    closing_type = Column(String(50), nullable=False)
    period = Column(String(7), nullable=False)
    status = Column(String(30), nullable=False, default="completed")
    processed_count = Column(Integer, nullable=False, default=0)
    total_distributed_usd = Column(Float, nullable=False, default=0.0)
    executed_at = Column(DateTime, default=utc_now)
