from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from postgrest.exceptions import APIError as PostgrestError

from app.cases import service as cases_service
from app.crm.service import NotFoundError

ACTIVE = ("scheduled", "confirmed")
TERMINAL = ("completed", "cancelled", "no_show", "rescheduled")
MAX_RANGE_DAYS = 62
DEFAULT_OPEN, DEFAULT_CLOSE = "07:00", "21:00"  # span of the daily slot list
MAX_SLOT_RANGE_DAYS = 31

# Status moves an appointment may make. Terminal statuses can't be left.
TRANSITIONS = {
    "scheduled": {"confirmed", "completed", "cancelled", "no_show"},
    "confirmed": {"completed", "cancelled", "no_show"},
}


class OutsideWorkingHoursError(Exception):
    pass


class BlockedTimeError(Exception):
    pass


class SlotTakenError(Exception):
    pass


class ClientBusyError(Exception):
    pass


class InvalidTransitionError(Exception):
    pass


class NotActiveError(Exception):
    pass


class AvailabilityOverlapError(Exception):
    pass


class BlockConflictError(Exception):
    pass


def utc(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc)


def iso(dt: datetime) -> str:
    return utc(dt).isoformat()


def _parse(value) -> datetime:
    return value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _time(value) -> time:
    return value if isinstance(value, time) else time.fromisoformat(str(value))


def _date(value) -> date:
    return value if isinstance(value, date) else date.fromisoformat(str(value))


# --- working hours -----------------------------------------------------------------------------


def list_availability(db, therapist_id: str) -> list[dict]:
    return (
        db.table("therapist_availability").select("*").eq("therapist_id", therapist_id)
        .order("day_of_week").order("start_time").execute().data
    )


def add_availability(db, therapist_id: str, data: dict) -> dict:
    existing = list_availability(db, therapist_id)
    new_from = _date(data.get("effective_from") or date.today())
    new_until = _date(data["effective_until"]) if data.get("effective_until") else None
    start, end = _time(data["start_time"]), _time(data["end_time"])
    for row in existing:
        if row["day_of_week"] != data["day_of_week"]:
            continue
        until = _date(row["effective_until"]) if row.get("effective_until") else None
        dates_overlap = (until is None or new_from <= until) and (new_until is None or _date(row["effective_from"]) <= new_until)
        if dates_overlap and start < _time(row["end_time"]) and _time(row["start_time"]) < end:
            raise AvailabilityOverlapError(row["id"])
    payload = {**data, "therapist_id": therapist_id, "start_time": start.isoformat(), "end_time": end.isoformat()}
    if payload.get("effective_from") is None:
        payload.pop("effective_from", None)
    return db.table("therapist_availability").insert(payload).execute().data[0]


def get_availability_row(db, row_id: str) -> dict:
    rows = db.table("therapist_availability").select("*").eq("id", row_id).limit(1).execute().data
    if not rows:
        raise NotFoundError(row_id)
    return rows[0]


def delete_availability(db, row_id: str) -> None:
    db.table("therapist_availability").delete().eq("id", row_id).execute()


def working_windows(rows: list[dict], day: date, tz: ZoneInfo) -> list[tuple[datetime, datetime]]:
    """Working hours are no longer used: every day is offered 07:00-21:00 local time for the slot
    picker. Blocked time and existing appointments are what close it. `rows` is ignored."""
    return [(utc(datetime.combine(day, _time(DEFAULT_OPEN), tzinfo=tz)), utc(datetime.combine(day, _time(DEFAULT_CLOSE), tzinfo=tz)))]


# --- blocks and appointments -------------------------------------------------------------------


def overlapping_blocks(db, therapist_id: str, start: datetime, end: datetime) -> list[dict]:
    return (
        db.table("availability_blocks").select("*").eq("therapist_id", therapist_id)
        .lt("start_at", iso(end)).gt("end_at", iso(start)).execute().data
    )


def overlapping_active(db, therapist_id: str, start: datetime, end: datetime, exclude_id: str | None = None) -> list[dict]:
    query = (
        db.table("appointments").select("*").eq("therapist_id", therapist_id)
        .in_("status", list(ACTIVE)).lt("start_at", iso(end)).gt("end_at", iso(start))
    )
    rows = query.execute().data
    return [r for r in rows if r["id"] != exclude_id]


def add_block(db, therapist_id: str, data: dict, actor_id: str) -> dict:
    if overlapping_active(db, therapist_id, data["start_at"], data["end_at"]):
        raise BlockConflictError(therapist_id)
    payload = {"therapist_id": therapist_id, "start_at": iso(data["start_at"]), "end_at": iso(data["end_at"]),
               "reason": data.get("reason"), "created_by": actor_id}
    return db.table("availability_blocks").insert(payload).execute().data[0]


def get_block(db, block_id: str) -> dict:
    rows = db.table("availability_blocks").select("*").eq("id", block_id).limit(1).execute().data
    if not rows:
        raise NotFoundError(block_id)
    return rows[0]


def delete_block(db, block_id: str) -> None:
    db.table("availability_blocks").delete().eq("id", block_id).execute()


def client_busy(db, contact_id: str, start: datetime, end: datetime, exclude_id: str | None = None) -> bool:
    rows = (
        db.table("appointments").select("id").eq("contact_id", contact_id)
        .in_("status", list(ACTIVE)).lt("start_at", iso(end)).gt("end_at", iso(start)).execute().data
    )
    return any(r["id"] != exclude_id for r in rows)


def _validate_slot(db, therapist_id, start, end, tz, override_hours, exclude_id=None, contact_id=None) -> None:
    if overlapping_blocks(db, therapist_id, start, end):
        raise BlockedTimeError(therapist_id)
    if overlapping_active(db, therapist_id, start, end, exclude_id):
        raise SlotTakenError(therapist_id)
    if contact_id and client_busy(db, contact_id, start, end, exclude_id):
        raise ClientBusyError(contact_id)


def _exclusion_violation(e: PostgrestError, therapist_id: str, contact_id: str) -> Exception | None:
    """Lost a race to another booking; the database caught it. Say whose clash it was."""
    if e.code != "23P01":
        return None
    return ClientBusyError(contact_id) if "client_no_overlap" in str(e.message) else SlotTakenError(therapist_id)


def create_appointment(db, data: dict, therapist_id: str, actor_id: str, tz: ZoneInfo, override_hours: bool) -> dict:
    _validate_slot(db, therapist_id, data["start_at"], data["end_at"], tz, override_hours, contact_id=str(data["contact_id"]))
    payload = {
        "contact_id": str(data["contact_id"]), "therapist_id": therapist_id,
        "appointment_type": data["appointment_type"], "start_at": iso(data["start_at"]),
        "end_at": iso(data["end_at"]), "notes": data.get("notes"), "created_by": actor_id, "status": "scheduled",
    }
    if data.get("case_id"):
        payload["case_id"] = str(data["case_id"])
    if data.get("stage"):
        payload["stage"] = int(data["stage"])  # chosen by the API from the case's assessment plan
        payload["is_review"] = bool(data.get("is_review"))
    try:
        return db.table("appointments").insert(payload).execute().data[0]
    except PostgrestError as e:
        clash = _exclusion_violation(e, therapist_id, str(data["contact_id"]))
        if clash:
            raise clash from e
        if e.message in ("no_capacity", "assessment_stage_open", "assessment_stages_done"):
            raise cases_service.BookingBlockedError(
                "Everything paid for on this case is already booked" if e.message == "no_capacity"
                else "Complete the current assessment stage before booking the next") from e
        raise


def get_appointment(db, appointment_id: str) -> dict:
    rows = db.table("appointments").select("*").eq("id", appointment_id).limit(1).execute().data
    if not rows:
        raise NotFoundError(appointment_id)
    return rows[0]


def update_appointment(db, row: dict, changes: dict, tz: ZoneInfo, override_hours: bool) -> dict:
    update: dict = {}
    new_status = changes.get("status")
    if new_status:
        if new_status not in TRANSITIONS.get(row["status"], set()):
            raise InvalidTransitionError(f"{row['status']} -> {new_status}")
        update["status"] = new_status
    if "notes" in changes:
        update["notes"] = changes["notes"]

    reschedule = "start_at" in changes or "end_at" in changes
    if reschedule:
        if row["status"] not in ACTIVE:
            raise NotActiveError(row["id"])
        if new_status and new_status not in ACTIVE:
            raise InvalidTransitionError("can't reschedule and close an appointment at once")
        old_start, old_end = _parse(row["start_at"]), _parse(row["end_at"])
        start = changes.get("start_at") or old_start
        # Moving only the start keeps the duration; moving only the end keeps the start.
        end = changes.get("end_at") or (start + (old_end - old_start) if "start_at" in changes else old_end)
        _validate_slot(db, row["therapist_id"], start, end, tz, override_hours, exclude_id=row["id"], contact_id=row["contact_id"])
        update.update(start_at=iso(start), end_at=iso(end))

    if not update:
        return row
    update["updated_at"] = datetime.now(timezone.utc).isoformat()
    try:
        return db.table("appointments").update(update).eq("id", row["id"]).execute().data[0]
    except PostgrestError as e:
        clash = _exclusion_violation(e, row["therapist_id"], row["contact_id"])
        if clash:
            raise clash from e
        raise


def cancel_appointment(db, row: dict) -> dict:
    """Cancelling frees the slot: only scheduled/confirmed appointments hold one."""
    if row["status"] == "cancelled":
        return row
    if row["status"] not in TRANSITIONS:
        raise InvalidTransitionError(f"{row['status']} -> cancelled")
    return db.table("appointments").update(
        {"status": "cancelled", "updated_at": datetime.now(timezone.utc).isoformat()}
    ).eq("id", row["id"]).execute().data[0]


def list_appointments(db, start: datetime, end: datetime, therapist_id: str | None, contact_id: str | None,
                      status: str | None, limit: int, offset: int) -> list[dict]:
    query = db.table("appointments").select("*").lt("start_at", iso(end)).gt("end_at", iso(start))
    if therapist_id:
        query = query.eq("therapist_id", therapist_id)
    if contact_id:
        query = query.eq("contact_id", contact_id)
    if status:
        query = query.eq("status", status)
    return query.order("start_at").order("id").range(offset, offset + limit - 1).execute().data


def attach_contact_names(db, rows: list[dict]) -> list[dict]:
    """Adds the client's name and, for case bookings, the case stage and its step's payment status."""
    ids = list({r["contact_id"] for r in rows})
    names = {}
    if ids:
        names = {c["id"]: c["full_name"] for c in db.table("contacts").select("id, full_name").in_("id", ids).execute().data}
    case_ids = list({r["case_id"] for r in rows if r.get("case_id")})
    stages: dict[str, str] = {}
    paid: dict[tuple[str, str], str] = {}
    if case_ids:
        stages = {c["id"]: c["stage"] for c in db.table("cases").select("id, stage").in_("id", case_ids).execute().data}
        steps: dict[str, list[dict]] = {cid: [] for cid in case_ids}
        for st in db.table("case_steps").select("*").in_("case_id", case_ids).execute().data:
            steps[st["case_id"]].append(st)
        for cid, per_cat in cases_service._allowance(db, case_ids, steps).items():
            for cat, a in per_cat.items():
                paid[(cid, cat)] = a["state"]
    return [{**r, "contact_name": names.get(r["contact_id"]), "case_stage": stages.get(r.get("case_id")),
             "payment_status": paid.get((r.get("case_id"), r["appointment_type"]), "unpaid") if r.get("case_id") else None} for r in rows]


# --- what other staff may see, and free slots ---------------------------------------------------


def busy_intervals(db, therapist_id: str, start: datetime, end: datetime) -> list[dict]:
    rows = (
        db.table("appointments").select("start_at, end_at").eq("therapist_id", therapist_id)
        .in_("status", list(ACTIVE)).lt("start_at", iso(end)).gt("end_at", iso(start))
        .order("start_at").execute().data
    )
    return [{"start_at": r["start_at"], "end_at": r["end_at"]} for r in rows]


def blocks_in_range(db, therapist_id: str, start: datetime, end: datetime) -> list[dict]:
    return overlapping_blocks(db, therapist_id, start, end)


def all_blocks_in_range(db, start: datetime, end: datetime, therapist_id: str | None = None) -> list[dict]:
    query = db.table("availability_blocks").select("*").lt("start_at", iso(end)).gt("end_at", iso(start))
    if therapist_id:
        query = query.eq("therapist_id", therapist_id)
    return query.order("start_at").execute().data


def free_slots(db, therapist_id: str, start_day: date, end_day: date, minutes: int, step: int, tz: ZoneInfo,
               contact_id: str | None = None, buffer: int = 0) -> list[dict]:
    """Open slots of `minutes`. `buffer` minutes are kept free before and after every existing booking, block
    and (when given) the client's other appointments; the edges of working hours are not padded."""
    rows = list_availability(db, therapist_id)
    range_start = utc(datetime.combine(start_day, time.min, tzinfo=tz))
    range_end = utc(datetime.combine(end_day + timedelta(days=1), time.min, tzinfo=tz))
    margin = timedelta(minutes=buffer)  # bookings just outside the range can still squeeze its edges
    q_start, q_end = range_start - margin, range_end + margin
    taken = [(_parse(b["start_at"]), _parse(b["end_at"])) for b in overlapping_blocks(db, therapist_id, q_start, q_end)]
    taken += [(_parse(b["start_at"]), _parse(b["end_at"])) for b in busy_intervals(db, therapist_id, q_start, q_end)]
    if contact_id:  # times the client is already booked elsewhere are not free either
        taken += [(_parse(a["start_at"]), _parse(a["end_at"])) for a in db.table("appointments").select("start_at, end_at")
                  .eq("contact_id", contact_id).in_("status", list(ACTIVE))
                  .lt("start_at", iso(q_end)).gt("end_at", iso(q_start)).execute().data]
    pad = timedelta(minutes=buffer)
    taken = [(ts - pad, te + pad) for ts, te in taken]
    now = datetime.now(timezone.utc)
    length, out, day = timedelta(minutes=minutes), [], start_day
    while day <= end_day:
        for ws, we in working_windows(rows, day, tz):
            cursor = ws
            while cursor + length <= we:
                slot_end = cursor + length
                if cursor >= now and not any(cursor < te and ts < slot_end for ts, te in taken):
                    out.append({"start_at": cursor.astimezone(tz).isoformat(), "end_at": slot_end.astimezone(tz).isoformat()})
                cursor += timedelta(minutes=step)
        day += timedelta(days=1)
    return out
