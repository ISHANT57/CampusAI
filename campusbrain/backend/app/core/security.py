from datetime import datetime, timedelta, timezone

# pyrefly: ignore [missing-import]
import bcrypt
import jwt
from jwt import InvalidTokenError

__all__ = ["InvalidTokenError", "create_access_token", "decode_access_token",
           "hash_password", "verify_password"]

from app.core.config import settings


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))


def create_access_token(*, user_id: int, org_id: int, role: str) -> str:
    expire = datetime.now(timezone.utc) + timedelta(minutes=settings.jwt_expire_minutes)
    payload = {"sub": str(user_id), "org_id": org_id, "role": role, "exp": expire}
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> dict:
    # PyJWT, not python-jose (P1-13: jose 3.3.0 is unmaintained, with open
    # CVEs). Raises jwt.InvalidTokenError (bad signature, expired, malformed,
    # missing claim) -- the caller's job to catch. `algorithms` is a fixed
    # list so a token cannot choose its own (alg=none, or RS/HS confusion),
    # and the claims the app relies on are required, not assumed.
    return jwt.decode(
        token, settings.jwt_secret_key, algorithms=[settings.jwt_algorithm],
        options={"require": ["exp", "sub"]},
    )
