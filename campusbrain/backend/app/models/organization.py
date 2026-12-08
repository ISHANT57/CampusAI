# pyrefly: ignore [missing-import]
from sqlalchemy import Column, DateTime, Integer, String
# pyrefly: ignore [missing-import]
from sqlalchemy.sql import func

from app.core.database import Base


class Organization(Base):
    __tablename__ = "organizations"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    slug = Column(String, nullable=False, unique=True)
    # 'public' | 'authenticated' (migration 6c2adbe47a0e). Private by default:
    # an org is only anonymously answerable when someone decided it should be.
    chat_visibility = Column(String(16), nullable=False, server_default="authenticated")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
