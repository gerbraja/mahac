from datetime import datetime
from sqlalchemy import Column, DateTime, Float, ForeignKey, Integer, String

from backend.database.connection import Base
from backend.utils.timezone import utc_now


class ExchangeRateConfig(Base):
    """Persistent USD <-> COP exchange-rate configuration (internal TEI rate and market TRM)."""

    __tablename__ = "exchange_rate_configs"

    id = Column(Integer, primary_key=True, index=True)
    rate_key = Column(String(50), unique=True, nullable=False, index=True)
    rate_value = Column(Float, nullable=False)
    source = Column(String(50), nullable=False, default="default")
    updated_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now)
