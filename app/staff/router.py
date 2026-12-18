import logging
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.audit import service as audit
from app.auth.deps import CurrentUser, require_roles
from app.auth.roles import CLINICIAN_ROLES, CONSULTANT_ROLES, Role
from app.crm.service import InvalidStaffError, NotFoundError, check_staff
from app.staff import service
from app.staff.schemas import StaffOut, StaffSelfUpdate, StaffUpdate
from app.supabase_client import get_supabase
from app.users.service import cached_users, effective_roles, is_banned

logger = logging.getLogger("audit")

router = APIRouter(prefix="/staff", tags=["staff"])

Ops = Annotated[CurrentUser, Depends(require_roles(Role.ADMIN, Role.COORDINATOR))]
SuperAdmin = Annotated[CurrentUser, Depends(require_roles(Role.ADMIN))]
AnyStaff = Annotated[
    CurrentUser, Depends(require_roles(Role.ADMIN, Role.COORDINATOR, *CLINICIAN_ROLES))
]


def _not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "Not found")


def _apply(db, actor: CurrentUser, user_id: str, changes: dict) -> StaffOut:
    if not changes:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Send at least one field to update")
    if changes.get("supervisor_id"):
        if changes["supervisor_id"] == user_id:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Someone can't supervise themselves")
        try:
            check_staff(db.auth.admin, changes["supervisor_id"])
        except InvalidStaffError:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "supervisor_id must be an active staff member") from None
    try:
        service.get_staff(db, db.auth.admin, user_id)  # 404 for unknown users and customers
    except NotFoundError:
        raise _not_found() from None
    service.update_profile(db, user_id, changes)
    # Field names only: licence numbers and emergency contacts don't belong in the log.
    audit.record(db, actor, "staff.profile_update", "user", user_id, fields=sorted(changes))
    return StaffOut(**service.get_staff(db, db.auth.admin, user_id))


@router.get("")
def list_staff(
    _: SuperAdmin,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    role: Literal["admin", "coordinator", "consultant", "specialist", "fellow"] | None = None,
) -> list[StaffOut]:
    db = get_supabase()
    return [StaffOut(**s) for s in service.list_staff(db, db.auth.admin, limit, offset, role)]


@router.get("/billers")
def list_billers(_: Ops) -> list[dict]:
    """Active consultants and the admin: who an assessment can be billed under. Names only, for the pickers."""
    admin = get_supabase().auth.admin
    allowed = {r.value for r in CONSULTANT_ROLES}
    out = [
        {"id": u.id, "name": (u.user_metadata or {}).get("name") or u.email}
        for u in cached_users(admin) if allowed & set(effective_roles(u)) and not is_banned(u)
    ]
    return sorted(out, key=lambda b: (b["name"] or "").lower())


@router.get("/me")
def get_me(current: AnyStaff) -> StaffOut:
    db = get_supabase()
    return StaffOut(**service.get_staff(db, db.auth.admin, current.id))


@router.patch("/me")
def update_me(data: StaffSelfUpdate, current: AnyStaff) -> StaffOut:
    return _apply(get_supabase(), current, current.id, data.model_dump(mode="json", exclude_unset=True))


@router.get("/{user_id}")
def get_staff(user_id: UUID, _: SuperAdmin) -> StaffOut:
    db = get_supabase()
    try:
        return StaffOut(**service.get_staff(db, db.auth.admin, str(user_id)))
    except NotFoundError:
        raise _not_found() from None


@router.patch("/{user_id}")
def update_staff(user_id: UUID, data: StaffUpdate, current: SuperAdmin) -> StaffOut:
    return _apply(get_supabase(), current, str(user_id), data.model_dump(mode="json", exclude_unset=True))
