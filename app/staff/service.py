from datetime import datetime, timezone

from app.auth.roles import STAFF_ROLES, Role
from app.crm.service import NotFoundError
from app.users.service import cached_users, effective_roles, is_banned

ROLES = {r.value for r in (Role.ADMIN, *STAFF_ROLES)}


def _staff_role(user) -> str | None:
    return next((r for r in effective_roles(user) if r in ROLES), None)


def _profiles(db, ids: list[str]) -> dict[str, dict]:
    if not ids:
        return {}
    rows = db.table("staff_profiles").select("*").in_("user_id", ids).execute().data
    return {r["user_id"]: r for r in rows}


def _metrics(db, ids: list[str]) -> dict[str, dict]:
    out = {i: {"active_clients": 0, "referrals_received": 0} for i in ids}
    for r in db.table("therapist_assignments").select("therapist_id").eq("status", "active").execute().data:
        if r["therapist_id"] in out:
            out[r["therapist_id"]]["active_clients"] += 1
    for r in db.table("contacts").select("referred_to_id").execute().data:
        if r.get("referred_to_id") in out:
            out[r["referred_to_id"]]["referrals_received"] += 1
    return out


def _build(user, profile: dict | None, metrics: dict) -> dict:
    meta = user.user_metadata or {}
    profile = profile or {}
    return {
        "id": user.id, "email": user.email, "name": meta.get("name"), "role": _staff_role(user),
        "deactivated": is_banned(user), "metrics": metrics,
        **{k: v for k, v in profile.items() if k != "user_id"},
    }


def list_staff(db, auth_admin, limit: int, offset: int, role: str | None) -> list[dict]:
    staff = [u for u in cached_users(auth_admin) if _staff_role(u) and (role is None or _staff_role(u) == role)]
    page = staff[offset : offset + limit]
    ids = [u.id for u in page]
    profiles, metrics = _profiles(db, ids), _metrics(db, ids)
    return [_build(u, profiles.get(u.id), metrics[u.id]) for u in page]


def get_staff(db, auth_admin, user_id: str) -> dict:
    try:
        user = auth_admin.get_user_by_id(user_id).user
    except Exception as e:
        raise NotFoundError(user_id) from e
    if not _staff_role(user):
        raise NotFoundError(user_id)  # customers aren't staff
    return _build(user, _profiles(db, [user_id]).get(user_id), _metrics(db, [user_id])[user_id])


def update_profile(db, user_id: str, changes: dict) -> None:
    changes = {**changes, "user_id": user_id, "updated_at": datetime.now(timezone.utc).isoformat()}
    db.table("staff_profiles").upsert(changes).execute()
