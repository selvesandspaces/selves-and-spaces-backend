from collections.abc import Iterator
from datetime import datetime, timezone

import logging
import threading
import time

from supabase_auth.errors import AuthApiError
from supabase_auth.types import User

from app.auth.roles import CLINICIAN_ROLES, Role, roles_from_app_metadata

logger = logging.getLogger("audit")

PER_PAGE = 50
RATE_LIMIT_CODES = {"over_email_send_rate_limit", "over_request_rate_limit"}


def is_rate_limited(e: AuthApiError) -> bool:
    return e.status == 429 or e.code in RATE_LIMIT_CODES


class InviteRateLimitedError(Exception):
    """Supabase refused to send another email for now (its built-in email service allows only a few per hour)."""


class SuperAdminExistsError(Exception):
    def __init__(self, existing: User):
        super().__init__(f"A super admin already exists: {existing.email}")
        self.existing = existing


def user_roles(user: User) -> list[str]:
    return user.app_metadata.get("roles") or []


def effective_roles(user: User) -> list[str]:
    """Roles as the API sees them: users with no explicit role are customers."""
    return [r.value for r in roles_from_app_metadata(user.app_metadata)]


def is_banned(user: User) -> bool:
    """True while the user's ban is in effect (an expired ban no longer counts)."""
    until = user.banned_until
    if not until:
        return False
    if isinstance(until, str):
        until = datetime.fromisoformat(until.replace("Z", "+00:00"))
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return until > datetime.now(timezone.utc)


def list_users(admin, page: int, per_page: int, role: Role | None = None) -> list[User]:
    if role is None:
        return admin.list_users(page=page, per_page=per_page)
    # Supabase can't filter by role, so filter everything (from the short-lived user cache) and slice the page ourselves.
    matching = [u for u in cached_users(admin) if role in effective_roles(u)]
    start = (page - 1) * per_page
    return matching[start : start + per_page]


# Staff names, roles and bans live only in Supabase Auth, and many screens list them, so the full user list is reused
# for a short while instead of being fetched (page by page) on every request. Anything that changes a user calls
# invalidate_users(); other instances pick changes up within the TTL. 0 turns the cache off.
USER_CACHE_SECONDS = 60
_user_cache: dict = {"admin": None, "at": 0.0, "users": []}
_user_cache_lock = threading.Lock()


def cached_users(admin) -> list[User]:
    if USER_CACHE_SECONDS <= 0:
        return list(iter_users(admin))
    with _user_cache_lock:
        fresh = _user_cache["admin"] is admin and time.monotonic() - _user_cache["at"] < USER_CACHE_SECONDS
        if fresh:
            return list(_user_cache["users"])
    users = list(iter_users(admin))
    with _user_cache_lock:
        _user_cache.update(admin=admin, at=time.monotonic(), users=users)
    return list(users)


def invalidate_users() -> None:
    with _user_cache_lock:
        _user_cache.update(admin=None, at=0.0, users=[])


def iter_users(admin) -> Iterator[User]:
    """Yield every user, paging through the Supabase admin API."""
    page = 1
    while True:
        users = admin.list_users(page=page, per_page=PER_PAGE)
        yield from users
        if len(users) < PER_PAGE:
            return
        page += 1


def find_super_admin(admin) -> User | None:
    return next((u for u in iter_users(admin) if Role.ADMIN in user_roles(u)), None)


def find_user_by_email(admin, email: str) -> User | None:
    email = email.lower()
    return next((u for u in iter_users(admin) if (u.email or "").lower() == email), None)


def ensure_single_super_admin(admin, email: str, password: str | None = None) -> User:
    """Make `email` the super admin, creating the account if needed.

    Raises SuperAdminExistsError if any super admin already exists, so there can only ever be one.
    `password` is only needed when the account doesn't exist yet.
    """
    existing = find_super_admin(admin)
    if existing:
        raise SuperAdminExistsError(existing)

    app_metadata = {"roles": [Role.ADMIN.value]}
    user = find_user_by_email(admin, email)
    if user:
        return admin.update_user_by_id(user.id, {"app_metadata": app_metadata}).user

    if not password:
        raise ValueError("A password is required to create a new super admin account")
    return admin.create_user(
        {
            "email": email,
            "password": password,
            "email_confirm": True,
            "app_metadata": app_metadata,
        }
    ).user


class WrongPasswordError(Exception):
    pass


def verify_password(publishable_client, email: str, password: str) -> None:
    """Check `password` by signing in with the public key. Raises WrongPasswordError if it is wrong."""
    from supabase_auth.errors import AuthApiError

    try:
        publishable_client.auth.sign_in_with_password({"email": email, "password": password})
    except AuthApiError as e:
        if e.status in (400, 401, 422):
            raise WrongPasswordError from e
        raise


def change_password(admin, publishable_client, user_id: str, email: str, current: str, new: str) -> None:
    """Verify `current` by signing in with the public key, then set `new` through the admin API."""
    verify_password(publishable_client, email, current)
    admin.update_user_by_id(user_id, {"password": new})


class SuperAdminTargetError(Exception):
    pass


class AlreadyStaffError(Exception):
    pass


class DeactivatedUserError(Exception):
    pass


def invitation_status(user: User) -> str | None:
    """None for users who were never invited; otherwise pending until they accept."""
    if not getattr(user, "invited_at", None):
        return None
    accepted = getattr(user, "confirmed_at", None) or getattr(user, "email_confirmed_at", None)
    return "accepted" if accepted else "pending"


def invite_or_promote_staff(
    admin, email: str, role: Role, name: str | None = None, phone: str | None = None
) -> tuple[User, bool]:
    """Give `email` a staff role. Returns (user, promoted).

    New email: send Supabase's standard invite, then grant the role (only the secret key can).
    Existing customer: no email (they already have a login); just upgrade the role. Buying is not
    role-gated, so staff keep the ability to purchase.
    """
    existing = find_user_by_email(admin, email)
    if existing is None:
        data = {k: v for k, v in {"name": name, "phone": phone}.items() if v}
        try:
            user = admin.invite_user_by_email(email, {"data": data}).user
        except AuthApiError as e:
            if is_rate_limited(e):
                raise InviteRateLimitedError(email) from e
            raise
        try:
            return admin.update_user_by_id(user.id, {"app_metadata": {"roles": [role.value]}}).user, False
        except AuthApiError:
            # The account exists without its role: inviting the same email again promotes it (no email is sent).
            logger.error("user.invite_role_grant_failed target=%s role=%s", user.id, role.value)
            raise

    roles = set(user_roles(existing))
    if Role.ADMIN in roles:
        raise SuperAdminTargetError(email)
    if roles & {Role.COORDINATOR, *CLINICIAN_ROLES}:
        raise AlreadyStaffError(email)
    if is_banned(existing):
        raise DeactivatedUserError(email)

    attributes: dict = {"app_metadata": {**(existing.app_metadata or {}), "roles": [role.value]}}
    # Fill gaps in their profile, but never overwrite what they set themselves.
    meta = dict(existing.user_metadata or {})
    filled = {k: v for k, v in {"name": name, "phone": phone}.items() if v and not meta.get(k)}
    if filled:
        attributes["user_metadata"] = {**meta, **filled}
    return admin.update_user_by_id(existing.id, attributes).user, True
