from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from app.audit import service
from app.auth.deps import CurrentUser, require_roles
from app.auth.roles import Role
from app.supabase_client import get_supabase

router = APIRouter(prefix="/admin/audit-log", tags=["audit"])

SuperAdmin = Annotated[CurrentUser, Depends(require_roles(Role.ADMIN))]


class AuditEntryOut(BaseModel):
    id: int
    actor_id: str | None
    actor_role: str | None
    action: str
    entity_type: str
    entity_id: str | None
    metadata: dict[str, Any]
    created_at: datetime


@router.get("")
def list_audit_log(
    _: SuperAdmin,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    action: Annotated[str | None, Query(max_length=100)] = None,
    actor_id: UUID | None = None,
    entity_type: Annotated[str | None, Query(max_length=50)] = None,
    entity_id: Annotated[str | None, Query(max_length=64)] = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[AuditEntryOut]:
    rows = service.list_entries(get_supabase(), limit, offset, action, str(actor_id) if actor_id else None, entity_type, entity_id,
                                since.isoformat() if since else None, until.isoformat() if until else None)
    return [AuditEntryOut(**r) for r in rows]
