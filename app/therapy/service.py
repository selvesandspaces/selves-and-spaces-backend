from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
from uuid import uuid4

from app.cases import service as cases
from app.crm.service import NotFoundError

KINDS = {
    "consultation": {"table": "consultations", "type": "consultation", "order": "consultation_date"},
    "assessment": {"table": "assessments", "type": "assessment", "order": "assessment_date"},
    "session": {"table": "therapy_sessions", "type": "therapy", "order": "start_at"},
}

RECORD_TRANSITIONS = {"scheduled": {"completed", "cancelled", "no_show"}}
SESSION_TRANSITIONS = {
    "scheduled": {"in_progress", "completed", "cancelled", "no_show"},
    "in_progress": {"completed", "cancelled", "no_show"},
}
NOTE_STATUSES = ("in_progress", "completed", "no_show")
NOTE_REQUIRED = "add a session note before completing the session"
APPOINTMENT_SYNC = {"completed": "completed", "no_show": "no_show", "cancelled": "cancelled"}


class AppointmentMismatchError(Exception):
    pass


class AppointmentLinkedError(Exception):
    pass


class InvalidTransitionError(Exception):
    pass


class CaseLinkError(Exception):
    pass


class SessionNotNotableError(Exception):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _iso(value):
    return value.astimezone(timezone.utc).isoformat() if isinstance(value, datetime) else value


def validate_appointment(db, kind: str, appointment_id: str, contact_id: str, therapist_id: str) -> None:
    rows = db.table("appointments").select("*").eq("id", appointment_id).limit(1).execute().data
    if not rows:
        raise AppointmentMismatchError("unknown appointment")
    appt = rows[0]
    if (appt["contact_id"], appt["therapist_id"]) != (contact_id, therapist_id) or appt["appointment_type"] != KINDS[kind]["type"]:
        raise AppointmentMismatchError("appointment belongs to another client, therapist or type")
    if db.table(KINDS[kind]["table"]).select("id").eq("appointment_id", appointment_id).limit(1).execute().data:
        raise AppointmentLinkedError(appointment_id)


def _check_case_gate(db, kind: str, payload: dict) -> None:
    """A record on a case can't skip the booking rules: its step must be paid, and a scheduled record
    must come from a booking (booking creates it), so it always has a calendar slot."""
    step = "therapy" if kind == "session" else kind
    if not cases.paid_for(db, payload["case_id"], step):
        raise CaseLinkError("Payment is pending for this step")
    appt_id = payload.get("appointment_id")
    if appt_id:
        appt = db.table("appointments").select("case_id").eq("id", appt_id).limit(1).execute().data
        if appt and appt[0].get("case_id") not in (None, payload["case_id"]):
            raise CaseLinkError("That appointment belongs to a different case")
    elif payload.get("status", "scheduled") == "scheduled":
        raise CaseLinkError("Book an appointment instead: booking creates the scheduled record")


def validate_links(db, kind: str, payload: dict) -> dict:
    """Check the journey links on a new record. Returns the extra columns to store.

    A session pointing at a consultation is 'post_consultation' therapy; that consultation must be
    this client's, completed, and its recommendation for therapy confirmed by the coordinator."""
    contact_id = payload["contact_id"]
    case_id = payload.get("case_id")
    case = None
    if case_id:
        rows = db.table("cases").select("id, contact_id").eq("id", case_id).limit(1).execute().data
        if not rows or rows[0]["contact_id"] != contact_id:
            raise CaseLinkError("case_id does not belong to this client")
        case = rows[0]
        _check_case_gate(db, kind, payload)
    if kind != "session":
        return {}
    source = payload.get("source_consultation_id")
    if not source:
        return {"therapy_type": "direct"}
    rows = db.table("consultations").select("*").eq("id", source).limit(1).execute().data
    if not rows or rows[0]["contact_id"] != contact_id:
        raise CaseLinkError("source_consultation_id does not belong to this client")
    c = rows[0]
    if c["status"] != "completed" or c.get("recommended_next") != "therapy" or c.get("recommendation_status") != "confirmed":
        raise CaseLinkError("That consultation has no confirmed recommendation for therapy")
    if case and c.get("case_id") not in (None, case["id"]):
        raise CaseLinkError("That consultation belongs to a different case")
    extra = {"therapy_type": "post_consultation"}
    if not case_id and c.get("case_id"):
        _check_case_gate(db, kind, {**payload, "case_id": c["case_id"]})  # the inherited case is gated too
        extra["case_id"] = c["case_id"]
    return extra


def _sync_case(db, kind: str, row: dict) -> None:
    if kind == "consultation":
        cases.sync_consultation(db, row)
    elif kind == "assessment":
        cases.sync_assessment(db, row)


CLINIC_TZ = ZoneInfo("Asia/Kolkata")


def _check_next_session(status: str, end_at, next_date) -> None:
    """A next session date is set once the session is completed, and falls after the day it ended."""
    if next_date is None:
        return
    if status != "completed":
        raise InvalidTransitionError("the next session date can be set once the session is completed")
    end_day = datetime.fromisoformat(str(end_at)).astimezone(CLINIC_TZ).date()
    if date.fromisoformat(str(next_date)) <= end_day:
        raise InvalidTransitionError("the next session date must be after the session's end date")


REVIEW_ONLY = "only the review stage recommends a next step"


def create_record(db, kind: str, payload: dict, therapist_id: str, actor_id: str) -> dict:
    clean = {k: (_iso(v) if v is not None else None) for k, v in payload.items() if k not in ("therapist_id",)}
    clean = {k: v for k, v in clean.items() if v is not None}
    clean.update(contact_id=str(payload["contact_id"]), therapist_id=therapist_id, created_by=actor_id)
    if kind == "assessment" and clean.get("case_id"):
        plan = db.table("cases").select("assessment_count").eq("id", clean["case_id"]).limit(1).execute().data
        review_stage = cases.assessment_count(plan[0] if plan else {}) + 1
        if not clean.get("stage"):
            # A record made by hand takes the next free stage of its case.
            used = db.table("assessments").select("id").eq("case_id", clean["case_id"]).neq("status", "cancelled").execute().data
            clean["stage"] = min(len(used) + 1, review_stage)
        clean["is_review"] = clean["stage"] >= review_stage
    if kind == "assessment" and clean.get("recommended_next") and not cases.is_review(clean):
        raise InvalidTransitionError(REVIEW_ONLY)
    if kind == "session":
        _check_next_session("scheduled", clean["end_at"], clean.get("next_session_date"))
    if payload.get("appointment_id"):
        clean["appointment_id"] = str(payload["appointment_id"])
    row = db.table(KINDS[kind]["table"]).insert(clean).execute().data[0]
    _sync_case(db, kind, row)
    return row


APPOINTMENT_KIND = {"consultation": "consultation", "assessment": "assessment", "therapy": "session"}
DATE_COLUMNS = {"consultation": ("consultation_date", None), "assessment": ("assessment_date", None), "session": ("start_at", "end_at")}


def create_for_appointment(db, appt: dict, actor_id: str) -> dict:
    """Booking creates the scheduled clinical record, so there is always something to open and complete."""
    kind = APPOINTMENT_KIND[appt["appointment_type"]]
    first, second = DATE_COLUMNS[kind]
    payload = {"contact_id": appt["contact_id"], "appointment_id": appt["id"], "case_id": appt.get("case_id"), first: appt["start_at"]}
    if kind == "assessment" and appt.get("stage"):
        payload["stage"] = appt["stage"]
        payload["is_review"] = bool(appt.get("is_review"))
    if second:
        payload[second] = appt["end_at"]
        source = db.table("consultations").select("id").eq("case_id", appt["case_id"]).eq("recommended_next", "therapy") \
            .eq("recommendation_status", "confirmed").limit(1).execute().data
        payload.update({"therapy_type": "post_consultation", "source_consultation_id": source[0]["id"]} if source else {"therapy_type": "direct"})
    return create_record(db, kind, payload, appt["therapist_id"], actor_id)


def follow_appointment(db, before: dict, after: dict) -> None:
    """A moved appointment moves its record; a cancelled or missed one closes it (and frees the consultation's case)."""
    kind = APPOINTMENT_KIND[after["appointment_type"]]
    table = KINDS[kind]["table"]
    changes: dict = {}
    if (before["start_at"], before["end_at"]) != (after["start_at"], after["end_at"]):
        first, second = DATE_COLUMNS[kind]
        changes[first] = after["start_at"]
        if second:
            changes[second] = after["end_at"]
    if after["status"] in ("cancelled", "no_show") and before["status"] != after["status"]:
        changes["status"] = after["status"]
    if not changes:
        return
    db.table(table).update({**changes, "updated_at": _now()}).eq("appointment_id", after["id"]).eq("status", "scheduled").execute()
    if "status" in changes and kind == "consultation":
        cases.release_booking(db, after.get("case_id"))


def attach_plan(db, kind: str, rows: list[dict]) -> list[dict]:
    """Assessments carry their case's plan (`plan_count` numbered assessments before the review), so a screen can
    show "2 of 4" without a second request. Other kinds are returned as they are."""
    if kind != "assessment":
        return rows
    ids = sorted({r["case_id"] for r in rows if r.get("case_id")})
    counts = {c["id"]: cases.assessment_count(c)
              for c in (db.table("cases").select("id, assessment_count").in_("id", ids).execute().data if ids else [])}
    return [{**r, "plan_count": counts.get(r.get("case_id"))} for r in rows]


def get_record(db, kind: str, record_id: str) -> dict:
    rows = db.table(KINDS[kind]["table"]).select("*").eq("id", record_id).limit(1).execute().data
    if not rows:
        raise NotFoundError(record_id)
    return rows[0]


def list_records(db, kind: str, contact_id: str, limit: int, offset: int) -> list[dict]:
    return (
        db.table(KINDS[kind]["table"]).select("*").eq("contact_id", contact_id)
        .order(KINDS[kind]["order"], desc=True).order("id").range(offset, offset + limit - 1).execute().data
    )


def list_all(db, kind: str, therapist_id: str | None, status: str | None, limit: int, offset: int) -> list[dict]:
    """Records across all clients; `therapist_id` narrows to one person's own."""
    query = db.table(KINDS[kind]["table"]).select("*")
    if therapist_id:
        query = query.eq("therapist_id", therapist_id)
    if status:
        query = query.eq("status", status)
    return query.order(KINDS[kind]["order"], desc=True).order("id").range(offset, offset + limit - 1).execute().data


def sync_appointment(db, appointment_id: str | None, status: str) -> None:
    """Closing the clinical record closes its appointment too (only if it is still active)."""
    target = APPOINTMENT_SYNC.get(status)
    if not appointment_id or not target:
        return
    db.table("appointments").update({"status": target, "updated_at": _now()}) \
        .eq("id", appointment_id).in_("status", ["scheduled", "confirmed"]).execute()


def complete_for_appointment(db, appt: dict) -> bool:
    """Completing an appointment completes its clinical record (with the record's own checks: a session needs a
    note, the case moves on). The record closes the appointment too. False when no record is linked."""
    kind = APPOINTMENT_KIND[appt["appointment_type"]]
    rows = db.table(KINDS[kind]["table"]).select("*").eq("appointment_id", appt["id"]).limit(1).execute().data
    if not rows:
        return False
    if rows[0]["status"] != "completed":
        update_record(db, kind, rows[0], {"status": "completed"})
    return True


SESSION_DONE = ("completed", "cancelled", "no_show")


def _check_session_order(db, row: dict) -> None:
    """The sessions of one case are worked through in order: a session can start or be completed only once every
    earlier one (by start time) is completed, cancelled or missed."""
    if not row.get("case_id"):
        return
    siblings = db.table("therapy_sessions").select("id, start_at, status").eq("case_id", row["case_id"]).execute().data
    ordered = sorted(siblings, key=lambda r: datetime.fromisoformat(str(r["start_at"])))
    for number, other in enumerate(ordered, start=1):
        if other["id"] == row["id"]:
            return
        if other["status"] not in SESSION_DONE:
            raise InvalidTransitionError(f"complete session {number} first")


def update_record(db, kind: str, row: dict, changes: dict) -> dict:
    changes = {k: _iso(v) for k, v in changes.items()}
    if "recommended_next" in changes:
        if kind == "assessment" and changes["recommended_next"] is not None and not cases.is_review(row):
            raise InvalidTransitionError(REVIEW_ONLY)
        if changes["recommended_next"] is not None and changes.get("status", row["status"]) != "completed":
            raise InvalidTransitionError("a recommendation needs a completed record")
        decided = row.get("recommendation_status", "pending")
        if decided == "confirmed":
            raise InvalidTransitionError("the coordinator has already acted on the recommendation")
        if decided == "declined":  # the coordinator said no: the therapist may recommend something else
            changes.update(recommendation_status="pending", confirmed_by=None, confirmed_at=None)
    new_status = changes.get("status")
    if new_status and new_status != row["status"]:
        table = SESSION_TRANSITIONS if kind == "session" else RECORD_TRANSITIONS
        if new_status not in table.get(row["status"], set()):
            raise InvalidTransitionError(f"{row['status']} -> {new_status}")
        if kind == "session" and new_status in ("in_progress", "completed"):
            _check_session_order(db, row)
        if kind == "session" and new_status == "completed" and not current_notes(db, row["id"]):
            raise InvalidTransitionError(NOTE_REQUIRED)
    elif new_status:
        changes.pop("status")  # same status: nothing to do
    if kind == "session":
        start = changes.get("start_at", row["start_at"])
        end = changes.get("end_at", row["end_at"])
        if datetime.fromisoformat(str(end)) <= datetime.fromisoformat(str(start)):
            raise InvalidTransitionError("end_at must be after start_at")
        _check_next_session(changes.get("status", row["status"]), end, changes.get("next_session_date", row.get("next_session_date")))
    if not changes:
        return row
    changes["updated_at"] = _now()
    updated = db.table(KINDS[kind]["table"]).update(changes).eq("id", row["id"]).execute().data[0]
    if "status" in changes:
        sync_appointment(db, updated.get("appointment_id"), changes["status"])
    if "status" in changes or "recommended_next" in changes:
        _sync_case(db, kind, updated)
    if kind == "consultation" and changes.get("status") in ("cancelled", "no_show"):
        cases.release_booking(db, updated.get("case_id"))
    return updated


# --- session notes -----------------------------------------------------------------------------


def _all_notes(db, session_id: str) -> list[dict]:
    return db.table("session_notes").select("*").eq("session_id", session_id).order("created_at").execute().data


def current_notes(db, session_id: str) -> list[dict]:
    latest: dict[str, dict] = {}
    for n in _all_notes(db, session_id):
        if n["note_group"] not in latest or n["revision"] > latest[n["note_group"]]["revision"]:
            latest[n["note_group"]] = n
    return sorted(latest.values(), key=lambda n: n["created_at"])


def note_history(db, session_id: str, group: str) -> list[dict]:
    rows = sorted((n for n in _all_notes(db, session_id) if n["note_group"] == group), key=lambda n: n["revision"])
    if not rows:
        raise NotFoundError(group)
    return rows


def create_note(db, session: dict, author_id: str, data: dict) -> dict:
    if session["status"] not in NOTE_STATUSES:
        raise SessionNotNotableError(session["status"])
    group = str(uuid4())
    row = {**{k: v for k, v in data.items() if v is not None}, "id": group, "note_group": group,
           "revision": 1, "session_id": session["id"], "author_id": author_id}
    return db.table("session_notes").insert(row).execute().data[0]


def revise_note(db, session_id: str, group: str, author_id: str, changes: dict, editor_is_admin: bool = False) -> dict:
    """A new revision starts from the latest one. `private_notes` is the exception: it is only visible to
    the revision's author (and the admin), so copying it into a revision with a different author would
    show it to the wrong person. It carries over only when the editor wrote the previous revision, or is
    the admin (who can see everything anyway). Otherwise it is left out of the new revision; the earlier
    revision, with the text intact, stays in the history."""
    history = note_history(db, session_id, group)
    latest = history[-1]
    keep = ["summary", "observations", "activities_performed", "progress", "recommendations", "follow_up_required"]
    if editor_is_admin or latest["author_id"] == author_id:
        keep.append("private_notes")
    row = {k: latest.get(k) for k in keep}
    row.update(changes)
    row = {k: v for k, v in row.items() if v is not None}
    row.update(note_group=group, revision=latest["revision"] + 1, session_id=session_id, author_id=author_id)
    return db.table("session_notes").insert(row).execute().data[0]
