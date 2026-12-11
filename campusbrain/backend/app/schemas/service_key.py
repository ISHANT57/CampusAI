from datetime import datetime

# pyrefly: ignore [missing-import]
from pydantic import BaseModel, ConfigDict, Field


class ServiceKeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    scopes: list[str] = Field(min_length=1, max_length=10)


class ServiceKeyRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    prefix: str
    scopes: list[str]
    created_at: datetime
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None


class ServiceKeyCreated(ServiceKeyRead):
    # Shown exactly once. Only its hash is stored.
    key: str
    # False while the org's chat is not public: a service key reads only
    # public orgs (M-06), so this key will get 403 until that changes.
    usable: bool


class ServiceKeyList(BaseModel):
    keys: list[ServiceKeyRead]


class ServiceKeyIdentity(BaseModel):
    """What a key resolves to. Lets a consumer (the agent) check at startup
    that it holds the key for the org it thinks it does."""

    org_id: int
    org_slug: str
    name: str
    prefix: str
    scopes: list[str]
