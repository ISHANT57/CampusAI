# pyrefly: ignore [missing-import]
from sqlalchemy import Column, DateTime, ForeignKey, Integer, String
# pyrefly: ignore [missing-import]
from sqlalchemy.sql import func

from app.core.database import Base


class ServiceKey(Base):
    """A machine credential belonging to ONE organization (M-24).

    Replaces the single global SERVICE_API_KEY, which mapped every machine
    caller to one org (SERVICE_API_KEY_ORG_ID) with every read right. Each
    key here names its org and the scopes it was granted, can be revoked on
    its own, and is stored only as a SHA-256 hash: the plaintext is shown
    once, at creation.

    SHA-256 rather than bcrypt: the secret is 256 random bits, not a human
    password, so there is nothing to brute-force and a slow hash would only
    add latency to every machine request.
    """

    __tablename__ = "service_keys"

    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(100), nullable=False)
    # The public part of the key ("cbk_<prefix>_<secret>"): finds the row
    # without scanning hashes, and identifies a key in logs and the admin list.
    prefix = Column(String(16), nullable=False, unique=True)
    key_hash = Column(String(64), nullable=False)
    # Comma-separated, from app.core.service_keys.SCOPES.
    scopes = Column(String(200), nullable=False)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_used_at = Column(DateTime(timezone=True), nullable=True)
    revoked_at = Column(DateTime(timezone=True), nullable=True)

    @property
    def scope_list(self) -> list[str]:
        return [s for s in (self.scopes or "").split(",") if s]
