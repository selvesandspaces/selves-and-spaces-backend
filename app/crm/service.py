import re
from datetime import datetime, timezone

from postgrest.exceptions import APIError as PostgrestError

from app.auth.roles import CLINICIAN_VALUES, CONSULTANT_ROLES, Role
from app.users.service import cached_users, effective_roles, is_banned


class NotFoundError(Exception):
    pass


class LeadAlreadyConvertedError(Exception):
    pass


class LeadNotQualifiedError(Exception):
    pass


class AssignmentExistsError(Exception):
    pass


class InvalidTherapistError(Exception):
    pass


class InvalidStaffError(Exception):
    pass


def _clean(q: str) -> str:
    # Drop characters that are special in PostgREST's or() syntax and in ILIKE.
    return re.sub(r"[,()%*_\\]", " ", q).strip()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _search(query, q: str | None, *columns: str):
    term = _clean(q) if q else ""
    if term:
        query = query.or_(",".join(f"{c}.ilike.%{term}%" for c in columns))
    return query


# --- leads -------------------------------------------------------------------------------------


def list_leads(db, limit: int, offset: int, status: str | None, q: str | None, exclude_converted: bool = False) -> list[dict]:
    query = db.table("leads").select("*")
    if status:
        query = query.eq("qualification_status", status)
    if exclude_converted:
        query = query.neq("qualification_status", "converted")
    query = _search(query, q, "full_name", "email", "phone")
    return query.order("created_at", desc=True).order("id").range(offset, offset + limit - 1).execute().data


def get_lead(db, lead_id: str) -> dict:
    rows = db.table("leads").select("*").eq("id", lead_id).limit(1).execute().data
    if not rows:
        raise NotFoundError(lead_id)
    return rows[0]


def create_lead(db, data: dict, actor_id: str) -> dict:
    return db.table("leads").insert({**data, "created_by": actor_id}).execute().data[0]


def update_lead(db, lead_id: str, changes: dict) -> dict:
    for required in ("full_name", "qualification_status"):
        if changes.get(required, 0) is None:  # an explicit null can't clear a required field
            del changes[required]
    lead = get_lead(db, lead_id)
    if lead["converted_contact_id"] and "qualification_status" in changes:
        raise LeadAlreadyConvertedError(lead_id)
    status = changes.get("qualification_status")
    if status and status != "disqualified":
        changes.setdefault("disqualification_reason", None)
    changes["updated_at"] = _now()
    rows = db.table("leads").update(changes).eq("id", lead_id).execute().data
    return rows[0]


def convert_lead(db, lead_id: str, actor_id: str) -> dict:
    try:
        contact_id = db.rpc("convert_lead", {"lid": lead_id, "actor": actor_id}).execute().data
    except PostgrestError as e:
        if e.message == "lead_not_found":
            raise NotFoundError(lead_id) from e
        if e.message == "lead_already_converted":
            raise LeadAlreadyConvertedError(lead_id) from e
        if e.message == "lead_not_qualified":
            raise LeadNotQualifiedError(lead_id) from e
        raise
    return get_contact(db, contact_id)


# --- contacts ----------------------------------------------------------------------------------


def contact_ids_for_therapist(db, therapist_id: str) -> list[str]:
    rows = (
        db.table("therapist_assignments").select("contact_id")
        .eq("therapist_id", therapist_id).eq("status", "active").execute().data
    )
    return [r["contact_id"] for r in rows]


def is_assigned(db, therapist_id: str, contact_id: str) -> bool:
    rows = (
        db.table("therapist_assignments").select("id")
        .eq("therapist_id", therapist_id).eq("contact_id", contact_id).eq("status", "active")
        .limit(1).execute().data
    )
    return bool(rows)


def list_contacts(db, limit: int, offset: int, status: str | None, q: str | None, therapist_id: str | None) -> list[dict]:
    query = db.table("contacts").select("*")
    if therapist_id is not None:
        ids = contact_ids_for_therapist(db, therapist_id)
        if not ids:
            return []
        query = query.in_("id", ids)
    if status:
        query = query.eq("status", status)
    query = _search(query, q, "full_name", "email", "phone")
    return query.order("created_at", desc=True).order("id").range(offset, offset + limit - 1).execute().data


def get_contact(db, contact_id: str) -> dict:
    rows = db.table("contacts").select("*").eq("id", contact_id).limit(1).execute().data
    if not rows:
        raise NotFoundError(contact_id)
    return rows[0]


def create_contact(db, data: dict, actor_id: str) -> dict:
    return db.table("contacts").insert({**data, "created_by": actor_id}).execute().data[0]


def update_contact(db, contact_id: str, changes: dict) -> dict:
    get_contact(db, contact_id)
    changes["updated_at"] = _now()
    return db.table("contacts").update(changes).eq("id", contact_id).execute().data[0]


# --- assignments -------------------------------------------------------------------------------


def allowed_roles(kind: str | None, allow_admin: bool = False) -> set[str]:
    """Who may take a step. A consultation is the admin's or a consultant's; therapy and assessments are any
    clinician's or the admin's. With no kind, clinicians only (plus the admin when `allow_admin`)."""
    if kind == "consultation":
        return {r.value for r in CONSULTANT_ROLES}
    if kind in ("therapy", "assessment"):
        return {*CLINICIAN_VALUES, Role.ADMIN.value}
    return {*CLINICIAN_VALUES, *([Role.ADMIN.value] if allow_admin else [])}


def check_therapist(auth_admin, therapist_id: str, allow_admin: bool = False, kind: str | None = None) -> None:
    """The target must be an active account allowed to take this kind of step (see `allowed_roles`)."""
    try:
        user = auth_admin.get_user_by_id(therapist_id).user
    except Exception as e:
        raise InvalidTherapistError(therapist_id) from e
    if not allowed_roles(kind, allow_admin) & set(effective_roles(user)) or is_banned(user):
        raise InvalidTherapistError(therapist_id)


def is_admin_user(auth_admin, user_id: str) -> bool:
    try:
        return Role.ADMIN.value in effective_roles(auth_admin.get_user_by_id(user_id).user)
    except Exception:
        return False


def check_biller(auth_admin, user_id: str) -> None:
    """Assessments are billed under an active consultant or admin account."""
    try:
        user = auth_admin.get_user_by_id(user_id).user
    except Exception as e:
        raise InvalidTherapistError(user_id) from e
    if not {r.value for r in CONSULTANT_ROLES} & set(effective_roles(user)) or is_banned(user):
        raise InvalidTherapistError(user_id)


def check_staff(auth_admin, user_id: str) -> None:
    """The target must be an active staff account (manager, therapist or admin)."""
    staff = {Role.ADMIN.value, Role.COORDINATOR.value, *CLINICIAN_VALUES}
    try:
        user = auth_admin.get_user_by_id(user_id).user
    except Exception as e:
        raise InvalidStaffError(user_id) from e
    if not staff & set(effective_roles(user)) or is_banned(user):
        raise InvalidStaffError(user_id)


def assign(db, contact_id: str, therapist_id: str, actor_id: str, reason: str | None) -> dict:
    get_contact(db, contact_id)
    try:
        return (
            db.table("therapist_assignments")
            .insert({"contact_id": contact_id, "therapist_id": therapist_id, "assigned_by": actor_id, "reason": reason})
            .execute().data[0]
        )
    except PostgrestError as e:
        if e.code == "23505":
            raise AssignmentExistsError(contact_id) from e
        raise


def end_assignment(db, assignment_id: str) -> dict:
    rows = (
        db.table("therapist_assignments")
        .update({"status": "ended", "assignment_end": _now()})
        .eq("id", assignment_id).eq("status", "active").execute().data
    )
    if not rows:
        raise NotFoundError(assignment_id)
    return rows[0]


def list_assignments(db, contact_id: str | None, therapist_id: str | None, status: str | None, limit: int, offset: int) -> list[dict]:
    query = db.table("therapist_assignments").select("*")
    if contact_id:
        query = query.eq("contact_id", contact_id)
    if therapist_id:
        query = query.eq("therapist_id", therapist_id)
    if status:
        query = query.eq("status", status)
    return query.order("assignment_start", desc=True).order("id").range(offset, offset + limit - 1).execute().data


def list_therapists(db, auth_admin, for_step: str | None = None) -> list[dict]:
    active = db.table("therapist_assignments").select("therapist_id").eq("status", "active").execute().data
    counts: dict[str, int] = {}
    for row in active:
        counts[row["therapist_id"]] = counts.get(row["therapist_id"], 0) + 1
    allowed = allowed_roles(for_step)
    order = [Role.ADMIN.value, *CLINICIAN_VALUES]
    out = []
    for u in cached_users(auth_admin):
        roles = set(effective_roles(u))
        if allowed & roles and not is_banned(u):
            meta = u.user_metadata or {}
            role = next(r for r in order if r in roles and r in allowed)
            out.append({"id": u.id, "email": u.email, "name": meta.get("name"), "phone": meta.get("phone"),
                        "role": role, "active_clients": counts.get(u.id, 0)})
    return out
