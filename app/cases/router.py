import logging
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.audit import service as audit
from app.auth.deps import CurrentUser, require_roles
from app.auth.roles import CLINICIAN_ROLES, Role
from app.cases import service
from app.cases.schemas import AssessmentCoordinator, AssessmentPlan, CaseClose, CaseCreate, CaseOut, ConfirmNext, NextStep, PaymentStatus, Stage
from app.crm import service as crm
from app.scheduling import service as scheduling
from app.therapy import service as therapy
from app.supabase_client import get_supabase

logger = logging.getLogger("audit")

# The coordinator and admin run the journey; clinicians can follow their own clients'.
OpsStaff = Annotated[CurrentUser, Depends(require_roles(Role.ADMIN, Role.COORDINATOR))]
AnyStaff = Annotated[
    CurrentUser, Depends(require_roles(Role.ADMIN, Role.COORDINATOR, *CLINICIAN_ROLES))
]

router = APIRouter(prefix="/cases", tags=["cases"])

Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]


def _not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "Not found")


def _out(case: dict, user: CurrentUser) -> CaseOut:
    """Managers coordinate; they never see which clinical record a recommendation came from."""
    if not ({Role.ADMIN, *CLINICIAN_ROLES} & set(user.roles)):
        case = {**case, "consultation_id": None, "recommendation_id": None}
    return CaseOut(**case)


def _check_therapist(db, therapist_id: str | None, kind: str = "therapy") -> None:
    """A consultation is taken by the admin or a consultant; therapy by any clinician or the admin."""
    if therapist_id:
        try:
            crm.check_therapist(db.auth.admin, therapist_id, kind=kind)
        except crm.InvalidTherapistError:
            msg = ("therapist_id must be an active admin or consultant for a consultation" if kind == "consultation"
                   else "therapist_id must be an active therapist")
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, msg) from None


def _assign(db, current: CurrentUser, case: dict, therapist_id: str, note: str) -> None:
    """The case's therapist also becomes the client's assigned therapist (so the client shows up for them)."""
    service.set_therapist(db, case["id"], therapist_id)
    try:
        crm.assign(db, case["contact_id"], therapist_id, current.id, note)
    except crm.AssignmentExistsError:
        pass  # already their therapist: nothing to do
    audit.record(db, current, "assignment.create", "contact", case["contact_id"], therapist_id=therapist_id, case_id=case["id"])


def _therapist_only(user: CurrentUser) -> bool:
    return bool(set(CLINICIAN_ROLES) & set(user.roles)) and not ({Role.ADMIN, Role.COORDINATOR} & set(user.roles))


@router.post("", status_code=status.HTTP_201_CREATED)
def open_case(data: CaseCreate, current: AnyStaff) -> CaseOut:
    """The coordinator and admin triage leads and open cases. A clinician can also open a case, but only a new
    journey for a client already assigned to them: never from a lead, and a consultation only if they are a
    consultant (specialists and fellows open therapy cases only). They become the case's therapist (assessments pick a handler per booking instead)."""
    db = get_supabase()
    therapist_id = str(data.therapist_id) if data.therapist_id else None
    if _therapist_only(current):
        if data.lead_id is not None:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Leads are triaged by the coordinator")
        if data.pathway != "therapy" and Role.CONSULTANT not in current.roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"Only the admin or a consultant can open a {data.pathway} case")
        if not crm.is_assigned(db, current.id, str(data.contact_id)):
            raise _not_found()
        if data.therapist_id is not None and therapist_id != current.id:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "You can only open a case for yourself")
        therapist_id = current.id if data.pathway != "assessment" else None
    _check_therapist(db, therapist_id, "consultation" if data.pathway == "consultation" else "therapy")
    try:
        case = service.open_case(db, data.model_dump(mode="json", exclude_none=True, exclude={"therapist_id"}), current.id)
    except crm.NotFoundError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Lead or client not found") from None
    except service.LeadDisqualifiedError:
        raise HTTPException(status.HTTP_409_CONFLICT, "A disqualified lead can't be taken forward") from None
    except service.OpenCaseExistsError:
        raise HTTPException(status.HTTP_409_CONFLICT, "This client already has an open case on that pathway") from None
    audit.record(db, current, "case.open", "case", case["id"], contact_id=case["contact_id"], pathway=case["pathway"])
    if therapist_id:
        _assign(db, current, case, therapist_id, f"Case {case['id']}: {case['pathway']}")
        case = service.get_case(db, case["id"])
    return _out(case, current)


@router.get("")
def list_cases(
    current: AnyStaff,
    limit: Limit = 20,
    offset: Offset = 0,
    stage: Stage | None = None,
    contact_id: UUID | None = None,
    payment_status: PaymentStatus | None = None,
) -> list[CaseOut]:
    db = get_supabase()
    visible = crm.contact_ids_for_therapist(db, current.id) if _therapist_only(current) else None
    rows = service.list_cases(db, limit, offset, stage, visible, str(contact_id) if contact_id else None, payment_status)
    return [_out(r, current) for r in rows]


@router.get("/{case_id}")
def get_case(case_id: UUID, current: AnyStaff) -> CaseOut:
    db = get_supabase()
    try:
        case = service.get_case(db, str(case_id))
    except crm.NotFoundError:
        raise _not_found() from None
    if _therapist_only(current) and not crm.is_assigned(db, current.id, case["contact_id"]):
        raise _not_found()
    if case.get("coordinator_id"):
        try:
            u = db.auth.admin.get_user_by_id(case["coordinator_id"]).user
            case = {**case, "coordinator_name": (u.user_metadata or {}).get("name") or u.email}
        except Exception:
            pass
    return _out(case, current)


@router.post("/{case_id}/confirm-next")
def confirm_next(case_id: UUID, data: ConfirmNext, current: OpsStaff) -> CaseOut:
    """The coordinator accepts (or declines) the therapist's recommendation after the consultation."""
    db = get_supabase()
    try:
        case = service.get_case(db, str(case_id))
    except crm.NotFoundError:
        raise _not_found() from None
    if case.get("recommendation_status") != "pending" or case["stage"] != "awaiting_confirmation":
        raise HTTPException(status.HTTP_409_CONFLICT, "This case has no recommendation waiting for confirmation")
    assign_to = str(data.therapist_id) if data.therapist_id else None
    is_assessment = data.decision == "confirm" and case["recommended_next"] == "assessment"
    coordinator = None
    if is_assessment:
        if assign_to:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "An assessment takes a coordinator, not a therapist: each session's handler is chosen when it is booked")
        coordinator = str(data.assessment_coordinator_id) if data.assessment_coordinator_id else case.get("assessment_coordinator_id")
        if not coordinator:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Choose the assessment coordinator")
        try:
            crm.check_biller(db.auth.admin, coordinator)
        except crm.InvalidTherapistError:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "assessment_coordinator_id must be an active consultant or admin") from None
    elif data.assessment_coordinator_id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "assessment_coordinator_id only applies when confirming an assessment")
    if assign_to:
        if data.decision == "decline" or case["recommended_next"] == "none":
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "therapist_id only applies when confirming a next step")
        _check_therapist(db, assign_to, case["recommended_next"])
    try:
        updated = service.confirm_next(db, str(case_id), data.decision, current.id)
    except service.NoPendingRecommendationError:
        raise HTTPException(status.HTTP_409_CONFLICT, "This case has no recommendation waiting for confirmation") from None
    if assign_to:
        _assign(db, current, case, assign_to, f"Case {case_id}: {case['recommended_next']}")
        updated = service.get_case(db, str(case_id))
    if coordinator and coordinator != case.get("assessment_coordinator_id"):
        updated = service.set_assessment_coordinator(db, str(case_id), coordinator)
        audit.record(db, current, "case.assessment_coordinator", "case", str(case_id),
                     old=case.get("assessment_coordinator_id"), new=coordinator)
    audit.record(db, current, "case.confirm_next", "case", str(case_id), decision=data.decision, next=case["recommended_next"])
    return _out(updated, current)


@router.patch("/{case_id}/assessment-plan")
def set_assessment_plan(case_id: UUID, data: AssessmentPlan, current: AnyStaff) -> CaseOut:
    """Drop or add numbered assessments before the review. Booked assessments stay; once the review is booked the plan is fixed."""
    db = get_supabase()
    try:
        case = service.get_case(db, str(case_id))
    except crm.NotFoundError:
        raise _not_found() from None
    if _therapist_only(current) and not crm.is_assigned(db, current.id, case["contact_id"]):
        raise _not_found()
    try:
        updated = service.set_assessment_plan(db, case, data.assessment_count)
    except service.CaseClosedError:
        raise HTTPException(status.HTTP_409_CONFLICT, "This case is closed") from None
    except service.AssessmentPlanLockedError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from None
    audit.record(db, current, "case.assessment_plan", "case", str(case_id), old=service.assessment_count(case), new=data.assessment_count)
    return _out(updated, current)


@router.post("/{case_id}/next-step")
def next_step(case_id: UUID, data: NextStep, current: OpsStaff) -> CaseOut:
    """The coordinator moves a case on once its assessment is done: therapy, or close."""
    db = get_supabase()
    try:
        case = service.get_case(db, str(case_id))
    except crm.NotFoundError:
        raise _not_found() from None
    if case["stage"] != "assessment_done":
        raise HTTPException(status.HTTP_409_CONFLICT, "This case has no finished assessment waiting for a next step")
    assign_to = str(data.therapist_id) if data.therapist_id else None
    if assign_to:
        if data.next == "none":
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "therapist_id only applies when starting therapy")
        _check_therapist(db, assign_to)
    updated = service.start_next_step(db, str(case_id), data.next, current.id)
    if assign_to:
        _assign(db, current, case, assign_to, f"Case {case_id}: therapy")
        updated = service.get_case(db, str(case_id))
    audit.record(db, current, "case.next_step", "case", str(case_id), next=data.next)
    return _out(updated, current)


@router.patch("/{case_id}/assessment-coordinator")
def set_assessment_coordinator(case_id: UUID, data: AssessmentCoordinator, current: OpsStaff) -> CaseOut:
    """Who the case's assessments are billed under: a consultant or the admin. Whoever handles each
    assessment is chosen per booking."""
    db = get_supabase()
    try:
        case = service.get_case(db, str(case_id))
    except crm.NotFoundError:
        raise _not_found() from None
    try:
        crm.check_biller(db.auth.admin, str(data.assessment_coordinator_id))
    except crm.InvalidTherapistError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "assessment_coordinator_id must be an active consultant or admin") from None
    updated = service.set_assessment_coordinator(db, case_id=str(case_id), user_id=str(data.assessment_coordinator_id))
    audit.record(db, current, "case.assessment_coordinator", "case", str(case_id),
                 old=case.get("assessment_coordinator_id"), new=str(data.assessment_coordinator_id))
    return _out(updated, current)


@router.post("/{case_id}/close")
def close_case(case_id: UUID, data: CaseClose, current: AnyStaff) -> CaseOut:
    """Ends a case. Managers and the admin can close any; a therapist only their own client's."""
    db = get_supabase()
    try:
        case = service.get_case(db, str(case_id))
    except crm.NotFoundError:
        raise _not_found() from None
    if _therapist_only(current) and not crm.is_assigned(db, current.id, case["contact_id"]):
        raise _not_found()
    try:
        closed = service.close_case(db, str(case_id), data.reason)
    except service.CaseClosedError:
        raise HTTPException(status.HTTP_409_CONFLICT, "This case is already closed") from None
    # Closing releases the calendar: active bookings are cancelled and their records closed with them.
    active = db.table("appointments").select("*").eq("case_id", str(case_id)).in_("status", list(scheduling.ACTIVE)).execute().data
    for appt in active:
        therapy.follow_appointment(db, appt, scheduling.cancel_appointment(db, appt))
    audit.record(db, current, "case.close", "case", str(case_id), from_stage=case["stage"], appointments_cancelled=len(active))
    return _out(closed, current)
