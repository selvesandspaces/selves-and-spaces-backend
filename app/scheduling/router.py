import logging
from datetime import date, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import AwareDatetime

from app.audit import service as audit
from app.auth.deps import CurrentUser, require_roles
from app.concurrency import run_parallel
from app.auth.roles import CLINICIAN_ROLES, Role
from app.config import get_settings
from app.billing import service as billing
from app.cases import service as cases
from app.crm import service as crm
from app.therapy import service as therapy
from app.scheduling import service
from app.scheduling.schemas import (
    AppointmentCreate, AppointmentOut, AppointmentUpdate, AvailabilityCreate, AvailabilityOut,
    BlockCreate, BlockListOut, BlockOut, Interval, NextFree, TherapistAvailabilityOut,
)
from app.supabase_client import get_supabase
from app.users.service import cached_users, effective_roles, is_banned

logger = logging.getLogger("audit")

AnyStaff = Annotated[
    CurrentUser, Depends(require_roles(Role.ADMIN, Role.COORDINATOR, *CLINICIAN_ROLES))
]

availability_router = APIRouter(prefix="/availability", tags=["scheduling"])
therapist_calendar_router = APIRouter(tags=["scheduling"])
appointments_router = APIRouter(prefix="/appointments", tags=["scheduling"])
calendar_router = APIRouter(tags=["scheduling"])

Limit = Annotated[int, Query(ge=1, le=500)]
Offset = Annotated[int, Query(ge=0)]


def _tz() -> ZoneInfo:
    return ZoneInfo(get_settings().business_timezone)


def _is_ops(user: CurrentUser) -> bool:
    return bool({Role.ADMIN, Role.COORDINATOR} & set(user.roles))


def _not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "Not found")


def _resolve_therapist(db, user: CurrentUser, requested: UUID | None, allow_admin: bool = False, kind: str | None = None) -> str:
    """Clinicians act on their own calendar; coordinators and the admin must name an active clinician. `kind` is
    the booking type: a consultation is the admin's or a consultant's, therapy and assessments any clinician's or
    the admin's."""
    if _is_ops(user):
        if requested is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "therapist_id is required")
        target = str(requested)
        try:
            crm.check_therapist(db.auth.admin, target, allow_admin, kind)
        except crm.InvalidTherapistError:
            msg = ("therapist_id must be an active admin or consultant for a consultation" if kind == "consultation"
                   else "therapist_id must be an active therapist")
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, msg) from None
        return target
    if requested is not None and str(requested) != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You can only manage your own calendar")
    if kind == "consultation" and not ({Role.ADMIN, Role.CONSULTANT} & set(user.roles)):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the admin or a consultant can take a consultation")
    return user.id


def _own_or_ops(user: CurrentUser, therapist_id: str) -> None:
    if not _is_ops(user) and therapist_id != user.id:
        raise _not_found()


def _out(db, rows: list[dict], user: CurrentUser) -> list[AppointmentOut]:
    """Managers see an appointment's notes only on bookings they made themselves (others' may be clinical)."""
    hide = not ({Role.ADMIN, *CLINICIAN_ROLES} & set(user.roles))
    return [AppointmentOut(**({**r, "notes": None} if hide and r.get("created_by") != user.id else r))
            for r in service.attach_contact_names(db, rows)]


def _slot_errors(e: Exception) -> HTTPException:
    if isinstance(e, service.OutsideWorkingHoursError):
        return HTTPException(status.HTTP_409_CONFLICT, "Outside the therapist's working hours")
    if isinstance(e, service.BlockedTimeError):
        return HTTPException(status.HTTP_409_CONFLICT, "The therapist has blocked this time")
    if isinstance(e, service.ClientBusyError):
        return HTTPException(status.HTTP_409_CONFLICT, "This client already has an appointment at that time")
    return HTTPException(status.HTTP_409_CONFLICT, "That time overlaps another appointment")


# --- working hours and blocked time ------------------------------------------------------------


@availability_router.post("", status_code=status.HTTP_201_CREATED)
def add_working_hours(data: AvailabilityCreate, current: AnyStaff) -> AvailabilityOut:
    db = get_supabase()
    therapist_id = _resolve_therapist(db, current, data.therapist_id, allow_admin=True)
    try:
        row = service.add_availability(db, therapist_id, data.model_dump(mode="json", exclude={"therapist_id"}, exclude_none=True))
    except service.AvailabilityOverlapError:
        raise HTTPException(status.HTTP_409_CONFLICT, "Overlaps existing working hours on that day") from None
    audit.record(db, current, "availability.create", "user", therapist_id, day=data.day_of_week)
    return AvailabilityOut(**row)


@availability_router.get("/blocks")
def list_blocks(
    current: AnyStaff,
    start: AwareDatetime,
    end: AwareDatetime,
) -> list[BlockListOut]:
    """Blocked time in a range, with whose it is: everyone's for admins and managers, only their own for therapists."""
    if end <= start or end - start > timedelta(days=service.MAX_RANGE_DAYS):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Range must be 1 to {service.MAX_RANGE_DAYS} days")
    db = get_supabase()
    rows = service.all_blocks_in_range(db, start, end, None if _is_ops(current) else current.id)
    names: dict[str, str] = {}
    for owner in {r["therapist_id"] for r in rows}:
        try:
            user = db.auth.admin.get_user_by_id(owner).user
            names[owner] = (user.user_metadata or {}).get("name") or user.email or "Staff"
        except Exception:
            names[owner] = "Staff"
    return [BlockListOut(**r, owner_name=names[r["therapist_id"]], mine=r["therapist_id"] == current.id) for r in rows]


@availability_router.delete("/blocks/{block_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_block(block_id: UUID, current: AnyStaff) -> Response:
    db = get_supabase()
    try:
        block = service.get_block(db, str(block_id))
    except crm.NotFoundError:
        raise _not_found() from None
    if block["therapist_id"] != current.id:  # blocked time belongs to the person whose calendar it is
        raise _not_found()
    service.delete_block(db, str(block_id))
    audit.record(db, current, "availability.block_delete", "user", block["therapist_id"])
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@availability_router.post("/blocks", status_code=status.HTTP_201_CREATED)
def add_block(data: BlockCreate, current: AnyStaff) -> BlockOut:
    db = get_supabase()
    # Everyone blocks their own time, whatever their role; nobody blocks time for someone else.
    if data.therapist_id is not None and str(data.therapist_id) != current.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You can only block your own time")
    therapist_id = current.id
    try:
        row = service.add_block(db, therapist_id, data.model_dump(exclude={"therapist_id"}), current.id)
    except service.BlockConflictError:
        raise HTTPException(status.HTTP_409_CONFLICT, "An appointment already exists in that time; reschedule it first") from None
    audit.record(db, current, "availability.block_create", "user", therapist_id)
    return BlockOut(**row)


@availability_router.delete("/{availability_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_working_hours(availability_id: UUID, current: AnyStaff) -> Response:
    db = get_supabase()
    try:
        row = service.get_availability_row(db, str(availability_id))
    except crm.NotFoundError:
        raise _not_found() from None
    _own_or_ops(current, row["therapist_id"])
    service.delete_availability(db, str(availability_id))
    audit.record(db, current, "availability.delete", "user", row["therapist_id"])
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@therapist_calendar_router.get("/therapists/{therapist_id}/availability")
def therapist_availability(
    therapist_id: UUID,
    current: AnyStaff,
    start: AwareDatetime,
    end: AwareDatetime,
) -> TherapistAvailabilityOut:
    """Working hours, blocked time and busy intervals; deliberately no client details."""
    if end <= start or end - start > timedelta(days=service.MAX_RANGE_DAYS):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Range must be 1 to {service.MAX_RANGE_DAYS} days")
    db = get_supabase()
    tid = str(therapist_id)
    try:
        crm.check_therapist(db.auth.admin, tid, allow_admin=True)
    except crm.InvalidTherapistError:
        raise _not_found() from None
    mine = _is_ops(current) or current.id == tid
    blocks = service.blocks_in_range(db, tid, start, end)
    return TherapistAvailabilityOut(
        therapist_id=therapist_id,
        timezone=get_settings().business_timezone,
        working_hours=[AvailabilityOut(**r) for r in service.list_availability(db, tid)],
        # Another therapist sees that time is blocked, never why.
        blocks=[BlockOut(**{**b, "reason": b.get("reason") if mine else None}) for b in blocks],
        busy=[Interval(**i) for i in service.busy_intervals(db, tid, start, end)],
    )


@calendar_router.get("/scheduling/slots")
def free_slots(
    _: AnyStaff,
    therapist_id: UUID,
    date_from: date,
    date_to: date,
    minutes: Annotated[int, Query(ge=10, le=480)] = 60,
    step_minutes: Annotated[int | None, Query(ge=5, le=480)] = None,
    buffer_minutes: Annotated[int, Query(ge=0, le=120)] = 0,  # free time kept before and after other bookings
    contact_id: UUID | None = None,  # hide the times this client is already booked
) -> list[Interval]:
    """Open slots in the business timezone, for choosing a consultation or session time."""
    if date_to < date_from or (date_to - date_from).days >= service.MAX_SLOT_RANGE_DAYS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Range must be 1 to {service.MAX_SLOT_RANGE_DAYS} days")
    db = get_supabase()
    try:
        crm.check_therapist(db.auth.admin, str(therapist_id), allow_admin=True)
    except crm.InvalidTherapistError:
        raise _not_found() from None
    slots = service.free_slots(db, str(therapist_id), date_from, date_to, minutes, step_minutes or minutes, _tz(),
                               str(contact_id) if contact_id else None, buffer_minutes)
    return [Interval(**s) for s in slots]


@calendar_router.get("/scheduling/next-free")
def next_free(
    current: AnyStaff,
    step: Annotated[Literal["consultation", "therapy", "assessment"], Query()] = "therapy",
    minutes: Annotated[int, Query(ge=10, le=480)] = 60,
    buffer_minutes: Annotated[int, Query(ge=0, le=120)] = 0,
) -> list[NextFree]:
    """Everyone who may take this kind of step, with the first free slot in the next two weeks, so the coordinator
    can choose by availability. No client details."""
    if not _is_ops(current):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not allowed")
    db = get_supabase()
    tz = _tz()
    today = datetime.now(tz).date()
    allowed = crm.allowed_roles(step)
    candidates = [u for u in cached_users(db.auth.admin) if allowed & set(effective_roles(u)) and not is_banned(u)]

    def next_free(u):
        slots = service.free_slots(db, u.id, today, today + timedelta(days=13), minutes, minutes, tz, None, buffer_minutes)
        return NextFree(therapist_id=u.id, next_free_slot=slots[0]["start_at"] if slots else None)

    return list(run_parallel(*[(lambda u=u: next_free(u)) for u in candidates])) if candidates else []


# --- appointments ------------------------------------------------------------------------------


def _check_service(db, data: AppointmentCreate) -> None:
    """A booking is as long as it likes (up to 8 hours) but never shorter than the service it is for."""
    try:
        svc = billing.get_service(db, str(data.service_id))
    except crm.NotFoundError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "service_id does not exist") from None
    if svc["status"] != "active" or svc["category"] != data.appointment_type:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"service_id must be an active {data.appointment_type} service")
    minutes = svc.get("duration_minutes")
    if minutes and (data.end_at - data.start_at).total_seconds() < minutes * 60:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"{svc['name']} takes at least {minutes} minutes")


@appointments_router.post("", status_code=status.HTTP_201_CREATED)
def create_appointment(data: AppointmentCreate, current: AnyStaff) -> AppointmentOut:
    db = get_supabase()
    if data.override_hours and not _is_ops(current):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only managers can book outside working hours")
    try:
        crm.get_contact(db, str(data.contact_id))
    except crm.NotFoundError:
        raise _not_found() from None
    try:
        case = cases.get_case(db, str(data.case_id))
    except crm.NotFoundError:
        case = None
    if not case or case["contact_id"] != str(data.contact_id):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "case_id does not belong to this client")
    if data.service_id:
        _check_service(db, data)
    requested = data.therapist_id or (UUID(case["therapist_id"]) if _is_ops(current) and case.get("therapist_id") else None)
    therapist_id = _resolve_therapist(db, current, requested, kind=data.appointment_type)
    handler_is_admin = crm.is_admin_user(db.auth.admin, therapist_id)  # the admin may take any step without an assignment
    auto_assign = False
    if not handler_is_admin and not crm.is_assigned(db, therapist_id, str(data.contact_id)):
        if data.appointment_type != "assessment" or not _is_ops(current):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Assign this client to the therapist first")
        # The admin or coordinator choosing an assessment's handler is the assignment; done once the booking
        # succeeds. A clinician can never assign themselves by booking.
        auto_assign = True
    try:
        cases.check_bookable(db, case, data.appointment_type)
    except cases.BookingBlockedError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from None
    payload = data.model_dump()
    if data.appointment_type == "assessment":
        payload["stage"] = case["assessment_stage"]  # in order; check_bookable already refused None
        payload["is_review"] = payload["stage"] == cases.assessment_count(case) + 1
    try:
        row = service.create_appointment(
            db, payload, therapist_id, current.id, _tz(), data.override_hours,
        )
    except cases.BookingBlockedError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from None
    except (service.OutsideWorkingHoursError, service.BlockedTimeError, service.SlotTakenError, service.ClientBusyError) as e:
        raise _slot_errors(e) from None
    if auto_assign:
        try:
            crm.assign(db, str(data.contact_id), therapist_id, current.id, f"Case {case['id']}: assessment")
            audit.record(db, current, "assignment.create", "contact", str(data.contact_id), therapist_id=therapist_id, case_id=case["id"])
        except crm.AssignmentExistsError:
            pass
    record = therapy.create_for_appointment(db, row, current.id)
    kind = therapy.APPOINTMENT_KIND[data.appointment_type]
    audit.record(db, current, f"{kind}.create", kind, record["id"], contact_id=str(data.contact_id), via="booking")
    audit.record(db, current, "appointment.create", "appointment", row["id"], therapist_id=therapist_id, type=data.appointment_type)
    return _out(db, [row], current)[0]


@appointments_router.get("/{appointment_id}")
def get_appointment(appointment_id: UUID, current: AnyStaff) -> AppointmentOut:
    db = get_supabase()
    try:
        row = service.get_appointment(db, str(appointment_id))
    except crm.NotFoundError:
        raise _not_found() from None
    _own_or_ops(current, row["therapist_id"])
    return _out(db, [row], current)[0]


@appointments_router.patch("/{appointment_id}")
def update_appointment(appointment_id: UUID, data: AppointmentUpdate, current: AnyStaff) -> AppointmentOut:
    db = get_supabase()
    changes = data.model_dump(exclude_unset=True, exclude={"override_hours"})
    if not changes:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Send at least one field to update")
    if data.override_hours and not _is_ops(current):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only managers can book outside working hours")
    try:
        row = service.get_appointment(db, str(appointment_id))
    except crm.NotFoundError:
        raise _not_found() from None
    _own_or_ops(current, row["therapist_id"])
    status_change = "status" in changes
    if changes.get("status") == "completed" and row["status"] in service.ACTIVE:
        if "start_at" in changes or "end_at" in changes:
            raise HTTPException(status.HTTP_409_CONFLICT, "Invalid status change (can't reschedule and close an appointment at once)")
        # Completing goes through the clinical record so its checks (session note, case stage) can't be bypassed.
        try:
            linked = therapy.complete_for_appointment(db, row)
        except therapy.InvalidTransitionError as e:
            raise HTTPException(status.HTTP_409_CONFLICT, f"Can't complete ({e})") from None
        if linked:
            changes.pop("status")
            row = service.get_appointment(db, str(appointment_id))
            if not changes:
                audit.record(db, current, "appointment.status", "appointment", row["id"], old="scheduled", new=row["status"])
                return _out(db, [row], current)[0]
    try:
        updated = service.update_appointment(db, row, changes, _tz(), data.override_hours)
    except (service.OutsideWorkingHoursError, service.BlockedTimeError, service.SlotTakenError, service.ClientBusyError) as e:
        raise _slot_errors(e) from None
    except service.NotActiveError:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only scheduled or confirmed appointments can be rescheduled") from None
    except service.InvalidTransitionError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Invalid status change ({e})") from None
    therapy.follow_appointment(db, row, updated)
    if "start_at" in changes or "end_at" in changes:
        audit.record(db, current, "appointment.reschedule", "appointment", row["id"],
                     old_start=row["start_at"], old_end=row["end_at"], new_start=updated["start_at"], new_end=updated["end_at"])
    if status_change:
        audit.record(db, current, "appointment.status", "appointment", row["id"], old=row["status"], new=updated["status"])
    return _out(db, [updated], current)[0]


@appointments_router.delete("/{appointment_id}")
def cancel_appointment(appointment_id: UUID, current: AnyStaff) -> AppointmentOut:
    """Cancels (never deletes): the record stays for history and the slot is released."""
    db = get_supabase()
    try:
        row = service.get_appointment(db, str(appointment_id))
    except crm.NotFoundError:
        raise _not_found() from None
    _own_or_ops(current, row["therapist_id"])
    try:
        updated = service.cancel_appointment(db, row)
    except service.InvalidTransitionError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Can't cancel ({e})") from None
    therapy.follow_appointment(db, row, updated)
    if row["status"] != "cancelled":
        audit.record(db, current, "appointment.cancel", "appointment", row["id"])
    return _out(db, [updated], current)[0]


@calendar_router.get("/calendar")
def calendar(
    current: AnyStaff,
    start: AwareDatetime,
    end: AwareDatetime,
    therapist_id: UUID | None = None,
    contact_id: UUID | None = None,
    appointment_status: Annotated[
        Literal["scheduled", "confirmed", "completed", "cancelled", "rescheduled", "no_show"] | None,
        Query(alias="status"),
    ] = None,
    limit: Limit = 200,
    offset: Offset = 0,
) -> list[AppointmentOut]:
    """Day, week or month view: just choose the range. Therapists only ever get their own."""
    if end <= start or end - start > timedelta(days=service.MAX_RANGE_DAYS):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Range must be 1 to {service.MAX_RANGE_DAYS} days")
    db = get_supabase()
    scope = str(therapist_id) if therapist_id else None
    if not _is_ops(current):
        scope = current.id
    rows = service.list_appointments(db, start, end, scope, str(contact_id) if contact_id else None, appointment_status, limit, offset)
    return _out(db, rows, current)
