from datetime import datetime

from pydantic import BaseModel, ConfigDict


class AuditLogRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    # NULL for service-key callers (no user): P1-2. `int` made the whole
    # listing 500 as soon as one such row existed.
    user_id: int | None
    action: str
    resource_type: str
    resource_id: str | None
    detail: str | None
    created_at: datetime


class AuditLogListResponse(BaseModel):
    logs: list[AuditLogRead]
    total: int
