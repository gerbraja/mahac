from sqlalchemy import Column, Integer, String, Float, DateTime, JSON, ForeignKey, func
from sqlalchemy.orm import relationship
from backend.database.connection import Base
from backend.utils.money import MoneyNumeric


class PaymentTransaction(Base):
    __tablename__ = "payment_transactions"

    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=True, index=True)
    provider = Column(String(100), nullable=False, default="wompi")
    provider_payment_id = Column(String(255), nullable=True, index=True)
    amount = Column(MoneyNumeric(), nullable=False, default=0.0)
    currency = Column(String(10), nullable=False, default="COP")
    status = Column(String(50), default="pending")  # pending, success, failed
    idempotency_key = Column(String(255), nullable=True)
    # avoid using attribute name `metadata` because SQLAlchemy reserves it on declarative
    # classes; keep DB column name as 'metadata' for compatibility with existing migrations
    metadata_json = Column('metadata', JSON, nullable=True)
    raw_payload = Column(JSON, nullable=True)
    processed_event_id = Column(String(255), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    # Relationship to Order (optional)
    order = relationship("Order", back_populates="transactions")
