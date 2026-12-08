import secrets
from dataclasses import dataclass

# pyrefly: ignore [missing-import]
from fastapi import Depends, Header, HTTPException, status
# pyrefly: ignore [missing-import]
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
# pyrefly: ignore [missing-import]
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.observability import tenant_id_var, user_id_var
from app.core.security import InvalidTokenError, decode_access_token
from app.models.organization import Organization
from app.models.user import User, UserRole

_bearer_scheme = HTTPBearer(auto_error=False)
bearer_scheme = _bearer_scheme  # public name for routers that need optional auth

CHAT_PUBLIC = "public"
CHAT_AUTHENTICATED = "authenticated"


def optional_user(
    credentials: HTTPAuthorizationCredentials | None, db: Session
) -> User | None:
    """The signed-in user, or None when no bearer token was sent.

    A token that IS sent but is invalid or expired still raises 401: a client
    that thinks it is logged in should be told it is not, rather than silently
    downgraded to anonymous.
    """
    if credentials is None:
        return None
    return get_current_user(credentials, db)


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    if credentials is None:
        # HTTPBearer's own auto_error raises 403 for a missing header, which
        # conflates "not authenticated" with "authenticated but forbidden".
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    try:
        payload = decode_access_token(credentials.credentials)
    except InvalidTokenError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token")

    user = db.get(User, int(payload["sub"]))
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    # Ambient, for the http_request log line only (Phase 7) -- see
    # observability.py. Set here rather than in each endpoint because this is
    # the single place a JWT caller is resolved.
    tenant_id_var.set(user.org_id)
    user_id_var.set(user.id)
    return user


def require_role(*allowed_roles: UserRole):
    def dependency(current_user: User = Depends(get_current_user)) -> User:
        if current_user.role not in allowed_roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient permissions")
        return current_user

    return dependency


@dataclass(frozen=True)
class SearchPrincipal:
    """Who require_search_access let through. user_id is None for a service
    API key -- there is no user row to attribute a machine call to, and that
    absence has to survive all the way to an audit log, not get turned into
    a fake user id along the way."""

    org_id: int
    user_id: int | None


def require_search_access(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    db: Session = Depends(get_db),
) -> SearchPrincipal:
    """Return who is permitted to search. Accepts EITHER credential.

    Two callers with genuinely different needs:

      admin JWT  — a human inspecting the knowledge base through the admin UI.
                   Unchanged; this path behaves exactly as it did before.
      X-API-Key  — a machine (currently the agent runtime) doing read-only
                   retrieval. No password to store, no hourly re-login, and
                   crucially NO upload rights: this dependency is wired only to
                   /search, so the key cannot reach POST /documents.

    Returns a SearchPrincipal rather than a bare org_id (its shape before
    Phase 8) so a caller that wants to audit who searched can, without a
    second lookup: the pre-Phase-8 endpoints only ever used `.org_id`;
    /search now also reads `.user_id` to record that.

    Order matters: the API key is checked first so a machine caller never
    touches the users table.
    """
    if x_api_key and settings.service_api_key:
        # Constant-time. A plain `==` leaks key material through timing —
        # comparison stops at the first differing byte, so response latency
        # correlates with how many leading characters are correct.
        if secrets.compare_digest(x_api_key, settings.service_api_key):
            org_id = settings.service_api_key_org_id
            # M-06: the service key is used by the agent on behalf of
            # ANONYMOUS end users. It can therefore only be a public-surface
            # credential: it reads an org's corpus only if that org has chosen
            # to be publicly answerable. Without this, making an org private
            # would close /chat but leave the same documents readable through
            # the agent. Enforced here, not in the agent, so no caller can
            # opt out of it.
            org = db.get(Organization, org_id)
            if org is None or org.chat_visibility != CHAT_PUBLIC:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="The service API key can only read organizations whose chat is public",
                )
            tenant_id_var.set(org_id)  # user_id stays None: a machine caller has no user row
            return SearchPrincipal(org_id=org_id, user_id=None)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")

    user = get_current_user(credentials, db)
    if user.role not in (UserRole.ADMIN, UserRole.SUPER_ADMIN):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient permissions")
    return SearchPrincipal(org_id=user.org_id, user_id=user.id)
