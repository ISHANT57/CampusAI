"""Per-organization, scoped service keys (M-24).

Format: ``cbk_<prefix>_<secret>``. The prefix (8 hex characters) is stored in
clear to find the row; the whole key is stored only as a SHA-256 hash.
"""

import hashlib
import re
import secrets
from datetime import UTC, datetime, timedelta

# pyrefly: ignore [missing-import]
from sqlalchemy.orm import Session

from app.models.service_key import ServiceKey

SEARCH = "search"                 # POST /search
DOCUMENTS_READ = "documents:read"  # list documents, read metadata and text
SCOPES = (SEARCH, DOCUMENTS_READ)

KEY_PREFIX = "cbk_"
_FORMAT = re.compile(r"^cbk_([0-9a-f]{8})_([A-Za-z0-9_-]{40,})$")

# last_used_at is written at most this often per key, so a busy agent does
# not turn every read into a write.
_TOUCH_EVERY = timedelta(minutes=5)


def looks_like_service_key(raw: str | None) -> bool:
    return bool(raw) and raw.startswith(KEY_PREFIX)


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def generate() -> tuple[str, str, str]:
    """A new key: (plaintext, prefix, hash). The plaintext is never stored."""
    prefix = secrets.token_hex(4)
    raw = f"{KEY_PREFIX}{prefix}_{secrets.token_urlsafe(32)}"
    return raw, prefix, hash_key(raw)


def normalise_scopes(scopes: list[str]) -> str:
    unknown = sorted(set(scopes) - set(SCOPES))
    if unknown:
        raise ValueError(f"unknown scope(s): {', '.join(unknown)}; known: {', '.join(SCOPES)}")
    if not scopes:
        raise ValueError("a service key needs at least one scope")
    return ",".join(s for s in SCOPES if s in scopes)


def verify(db: Session, raw: str | None, *, touch: bool = True) -> ServiceKey | None:
    """The active key matching `raw`, or None. Constant-time hash compare.

    Always reads the database, never a cache: a revoked key must stop working
    on the next request."""
    if not raw:
        return None
    match = _FORMAT.match(raw)
    if match is None:
        return None
    key = db.query(ServiceKey).filter(ServiceKey.prefix == match.group(1)).first()
    if key is None or key.revoked_at is not None:
        return None
    if not secrets.compare_digest(key.key_hash, hash_key(raw)):
        return None
    if touch:
        now = datetime.now(UTC)
        if key.last_used_at is None or now - key.last_used_at > _TOUCH_EVERY:
            key.last_used_at = now
            db.commit()
    return key
