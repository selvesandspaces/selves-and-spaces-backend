import logging
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from app.audit import service as audit
from app.auth.deps import CurrentUser, get_active_customer, require_roles
from app.auth.roles import CLINICIAN_ROLES, Role
from app.config import get_settings
from app.supabase_client import get_supabase, new_publishable_client
from app.users import service
from app.users.schemas import PasswordChange, RoleChange, StaffInvite, UserOut, UserUpdate

logger = logging.getLogger("audit")

router = APIRouter(prefix="/users", tags=["users"])

SuperAdmin = Annotated[CurrentUser, Depends(require_roles(Role.ADMIN))]
# Any staff account (admin, coordinator, consultant, specialist, fellow), for managing their own sign-in.
AnyStaff = Annotated[CurrentUser, Depends(require_roles(Role.ADMIN, Role.COORDINATOR, *CLINICIAN_ROLES))]

Customer = Annotated[CurrentUser, Depends(get_active_customer)]

# Supabase has no "disable user" flag; a very long ban is the documented way.
RATE_LIMIT_MESSAGE = "Email sending limit reached. Wait about an hour, or configure SMTP in Supabase."
DEACTIVATE_FOR = "876000h"  # ~100 years


@router.patch("/me")
def update_me(data: UserUpdate, user: Customer) -> UserOut:
    changes = data.model_dump(exclude_unset=True, exclude_none=True)
    current_password = changes.pop("current_password", None)
    if not changes:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Send at least one field to update")
    is_super = Role.ADMIN in user.roles
    if "email" in changes and get_settings().require_confirmed_email and not is_super:
        # The admin API would switch the login email with no verification step.
        # (The super admin is exempt: they are the operator and have no one to confirm with.)
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Change your email from the sign-in client so a confirmation is sent",
        )
    db = get_supabase()
    admin = db.auth.admin
    current = admin.get_user_by_id(user.id).user
    if "email" in changes and is_super:
        # The admin login is switched with no confirmation mail, so a stolen token alone must not be enough.
        if not current_password:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "current_password is required to change the admin email")
        if not get_settings().supabase_publishable_key:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Email change is not configured")
        try:
            service.verify_password(new_publishable_client(), current.email, current_password)
        except service.WrongPasswordError:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Current password is incorrect") from None
    attributes: dict = {"user_metadata": {**(current.user_metadata or {}), **{k: v for k, v in changes.items() if k != "email"}}}
    if "email" in changes:
        attributes["email"] = changes["email"]
        if is_super:
            attributes["email_confirm"] = True
    updated = admin.update_user_by_id(user.id, attributes).user
    service.invalidate_users()
    logger.info("user.update actor=%s fields=%s", user.id, ",".join(sorted(changes)))
    if "email" in changes:
        audit.record(db, user, "user.email_change", "user", user.id)
    return UserOut.from_supabase(updated)


@router.post("/me/password", status_code=status.HTTP_204_NO_CONTENT)
def change_my_password(data: PasswordChange, current: AnyStaff) -> Response:
    if not get_settings().supabase_publishable_key:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Password change is not configured")
    admin = get_supabase().auth.admin
    # Fresh email, not the token's: the token's can be stale right after an email change.
    email = admin.get_user_by_id(current.id).user.email
    if not email:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Account has no email")
    if data.new_password == data.current_password:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "New password must differ from the current one")
    try:
        service.change_password(
            admin, new_publishable_client(), current.id, email, data.current_password, data.new_password,
        )
    except service.WrongPasswordError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Current password is incorrect") from None
    logger.info("user.password_change actor=%s", current.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("")
def list_users(
    _: SuperAdmin,
    page: Annotated[int, Query(ge=1)] = 1,
    per_page: Annotated[int, Query(ge=1, le=100)] = 50,
    role: Role | None = None,
) -> list[UserOut]:
    users = service.list_users(get_supabase().auth.admin, page, per_page, role)
    return [UserOut.from_supabase(u) for u in users]


@router.post("/invite", status_code=status.HTTP_201_CREATED)
def invite_user(data: StaffInvite, current: SuperAdmin, response: Response) -> UserOut:
    """New email: invite (201). Existing customer: upgrade their role, no email (200)."""
    db = get_supabase()
    try:
        user, promoted = service.invite_or_promote_staff(db.auth.admin, data.email, Role(data.role), data.name, data.phone)
    except service.SuperAdminTargetError:
        raise HTTPException(status.HTTP_409_CONFLICT, "That account is the super admin") from None
    except service.AlreadyStaffError:
        raise HTTPException(status.HTTP_409_CONFLICT, "That user is already staff; change their role with PATCH /users/{id}/role") from None
    except service.InviteRateLimitedError:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, RATE_LIMIT_MESSAGE) from None
    except service.DeactivatedUserError:
        raise HTTPException(status.HTTP_409_CONFLICT, "That account is deactivated; activate it first") from None
    service.invalidate_users()
    if promoted:
        response.status_code = status.HTTP_200_OK
    logger.info("user.invite actor=%s target=%s role=%s promoted=%s", current.id, user.id, data.role, promoted)
    audit.record(db, current, "user.invite", "user", user.id, role=data.role, promoted=promoted)
    return UserOut.from_supabase(user)


@router.patch("/{user_id}/role")
def change_role(user_id: UUID, data: RoleChange, current: SuperAdmin) -> UserOut:
    db = get_supabase()
    admin = db.auth.admin
    target = admin.get_user_by_id(str(user_id)).user
    roles = service.user_roles(target)
    if target.id == current.id or Role.ADMIN in roles:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The super admin's role cannot be changed")
    if not any(r in roles for r in (Role.COORDINATOR, *CLINICIAN_ROLES)):
        # Customers aren't promoted here: staff join through an invitation.
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Only staff roles can be changed")
    # Merge, so anything else kept in app_metadata survives the role change.
    updated = admin.update_user_by_id(target.id, {"app_metadata": {**(target.app_metadata or {}), "roles": [data.role]}}).user
    service.invalidate_users()
    logger.info("user.role_change actor=%s target=%s role=%s", current.id, target.id, data.role)
    audit.record(db, current, "user.role_change", "user", target.id, old=roles, new=data.role)
    return UserOut.from_supabase(updated)


@router.get("/{user_id}")
def get_user(user_id: UUID, _: SuperAdmin) -> UserOut:
    user = get_supabase().auth.admin.get_user_by_id(str(user_id)).user
    return UserOut.from_supabase(user)


@router.post("/{user_id}/deactivate")
def deactivate_user(user_id: UUID, current: SuperAdmin) -> UserOut:
    admin = get_supabase().auth.admin
    target = admin.get_user_by_id(str(user_id)).user
    if target.id == current.id or Role.ADMIN in service.user_roles(target):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The super admin cannot be deactivated")
    updated = admin.update_user_by_id(target.id, {"ban_duration": DEACTIVATE_FOR}).user
    service.invalidate_users()
    logger.info("user.deactivate actor=%s target=%s", current.id, target.id)
    audit.record(get_supabase(), current, "user.deactivate", "user", target.id)
    return UserOut.from_supabase(updated)


@router.post("/{user_id}/activate")
def activate_user(user_id: UUID, current: SuperAdmin) -> UserOut:
    admin = get_supabase().auth.admin
    updated = admin.update_user_by_id(str(user_id), {"ban_duration": "none"}).user
    service.invalidate_users()
    logger.info("user.activate actor=%s target=%s", current.id, user_id)
    audit.record(get_supabase(), current, "user.activate", "user", str(user_id))
    return UserOut.from_supabase(updated)
