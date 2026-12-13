from datetime import datetime
from sqlalchemy import Column, DateTime, Integer, String, Text

from backend.database.connection import Base
from backend.utils.timezone import utc_now


class AsyncTaskJob(Base):
    """Durable tracking & dead-letter registry for asynchronous Cloud Tasks jobs."""

    __tablename__ = "async_task_jobs"

    id = Column(Integer, primary_key=True, index=True)
    task_key = Column(String(160), unique=True, nullable=False, index=True)
    queue_name = Column(String(64), nullable=False, index=True)
    task_type = Column(String(64), nullable=False, index=True)
    endpoint_path = Column(String(160), nullable=False)
    payload_json = Column(Text, nullable=False)
    status = Column(String(32), nullable=False, default="queued", index=True)
    attempts = Column(Integer, nullable=False, default=0)
    max_attempts = Column(Integer, nullable=False, default=5)
    last_error = Column(Text, nullable=True)
    cloud_task_name = Column(String(300), nullable=True)
    request_id = Column(String(64), nullable=True)
    created_at = Column(DateTime, nullable=False, default=utc_now, index=True)
    updated_at = Column(
        DateTime, nullable=False, default=utc_now, onupdate=utc_now
    )
    completed_at = Column(DateTime, nullable=True)
