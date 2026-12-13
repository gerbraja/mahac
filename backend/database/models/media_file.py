from sqlalchemy import Column, Integer, String, LargeBinary, DateTime
from sqlalchemy.orm import deferred
from datetime import datetime
from ..connection import Base
from backend.utils.timezone import utc_now


class MediaFile(Base):
    __tablename__ = "media_files"

    id = Column(Integer, primary_key=True, index=True)
    filename = Column(String(255), nullable=True)
    mime_type = Column(String(100), default="image/jpeg")
    file_bytes = deferred(Column(LargeBinary, nullable=True))
    gcs_bucket = Column(String(128), nullable=True)
    gcs_object_name = Column(String(512), nullable=True)
    size_bytes = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=utc_now)
