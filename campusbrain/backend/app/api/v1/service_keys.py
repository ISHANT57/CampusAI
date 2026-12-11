"""Per-organization service keys (M-24).

An org admin creates, lists and revokes the keys that machines (the agent)
use to read that org's knowledge base. A key belongs to the admin's own org:
there is no way to create a key for another tenant.
"""

from datetime import UTC, datetime

# pyrefly: ignore [missing-import]
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
# pyrefly: ignore [missing-import]
from sqlalchemy.orm import Session

from app.core import service_keys
from app.core.database import get_db
from app.core.dependencies import CHAT_PUBLIC, require_role
from app.core.rate_limit import limiter
from app.models.organization import Organization
from app.models.service_key import ServiceKey
from app.models.user import User, UserRole
from app.schemas.service_key import (
    ServiceKeyCreate,
    ServiceKeyCreated,
    ServiceKeyIdentity,
    ServiceKeyList,
    ServiceKeyRead,
)
from app.services import audit_service

router = APIRouter(prefix="/service-keys", tags=["service-keys"])

_admin = require_role(UserRole.ADMIN, UserRole.SUPER_ADMIN)


def _read(key: ServiceKey) -> ServiceKeyRead:
    return ServiceKeyRead(id=key.id, name=key.name, prefix=key.prefix, scopes=key.scope_list,
                          created_at=key.created_at, last_used_at=key.last_used_at,
                          revoked_at=key.revoked_at)


@router.post("", response_model=ServiceKeyCreated, status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
def create_service_key(
    request: Request,
    payload: ServiceKeyCreate,
    current_user: User = Depends(_admin),
    db: Session = Depends(get_db),
):
    try:
        scopes = service_keys.normalise_scopes(payload.scopes)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)) from e

    raw, prefix, key_hash = service_keys.generate()
    key = ServiceKey(org_id=current_user.org_id, name=payload.name.strip(), prefix=prefix,
                     key_hash=key_hash, scopes=scopes, created_by=current_user.id)
    db.add(key)
    db.flush()
    audit_service.record(
        db, org_id=current_user.org_id, user_id=current_user.id, action="service_key.create",
        resource_type="service_key", resource_id=key.id,
        detail={"name": key.name, "prefix": prefix, "scopes": key.scope_list},
    )
    db.commit()
    db.refresh(key)
    org = db.get(Organization, current_user.org_id)
    return ServiceKeyCreated(**_read(key).model_dump(), key=raw,
                             usable=bool(org and org.chat_visibility == CHAT_PUBLIC))


@router.get("", response_model=ServiceKeyList)
def list_service_keys(current_user: User = Depends(_admin), db: Session = Depends(get_db)):
    keys = (db.query(ServiceKey).filter(ServiceKey.org_id == current_user.org_id)
            .order_by(ServiceKey.id).all())
    return ServiceKeyList(keys=[_read(k) for k in keys])


@router.get("/me", response_model=ServiceKeyIdentity)
@limiter.limit("30/minute")
def who_am_i(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    db: Session = Depends(get_db),
):
    """The org and scopes a per-org key resolves to. Answers even for a key
    whose org is not public, so a misconfiguration can be diagnosed; it
    reveals nothing the key's holder could not already be told."""
    key = service_keys.verify(db, x_api_key, touch=False)
    if key is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")
    org = db.get(Organization, key.org_id)
    return ServiceKeyIdentity(org_id=key.org_id, org_slug=org.slug if org else "", name=key.name,
                              prefix=key.prefix, scopes=key.scope_list)


@router.delete("/{key_id}", response_model=ServiceKeyRead)
def revoke_service_key(key_id: int, current_user: User = Depends(_admin), db: Session = Depends(get_db)):
    """Revoke a key. It stops working on the next request. The row is kept
    (revoked_at set) so the audit trail still names it."""
    key = db.get(ServiceKey, key_id)
    if key is None or key.org_id != current_user.org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Service key not found")
    if key.revoked_at is None:
        key.revoked_at = datetime.now(UTC)
        audit_service.record(
            db, org_id=current_user.org_id, user_id=current_user.id, action="service_key.revoke",
            resource_type="service_key", resource_id=key.id, detail={"prefix": key.prefix},
        )
        db.commit()
        db.refresh(key)
    return _read(key)
