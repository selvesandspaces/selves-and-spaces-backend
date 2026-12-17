import logging
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.audit import service as audit
from app.auth.deps import CurrentUser, require_roles
from app.auth.roles import CLINICIAN_ROLES, Role
from app.crm import service
from app.crm.schemas import (
    AssignmentCreate, AssignmentOut, ContactCreate, ContactOut, ContactUpdate,
    LeadCreate, LeadOut, LeadUpdate, TherapistOut, CLINICAL_FIELDS,
)
from app.supabase_client import get_supabase

logger = logging.getLogger("audit")

# Leads, assignments and the therapist list are for the people who run intake: admin + manager.
OpsStaff = Annotated[CurrentUser, Depends(require_roles(Role.ADMIN, Role.COORDINATOR))]
# Contacts are also used by therapists, but only the ones assigned to them.
AnyStaff = Annotated[
    CurrentUser, Depends(require_roles(Role.ADMIN, Role.COORDINATOR, *CLINICIAN_ROLES))
]

Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]

leads_router = APIRouter(prefix="/leads", tags=["leads"])
contacts_router = APIRouter(prefix="/contacts", tags=["contacts"])
assignments_router = APIRouter(prefix="/assignments", tags=["assignments"])
therapists_router = APIRouter(prefix="/therapists", tags=["therapists"])


def _not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "Not found")


def _is_therapist_only(user: CurrentUser) -> bool:
    return bool(set(CLINICIAN_ROLES) & set(user.roles)) and not ({Role.ADMIN, Role.COORDINATOR} & set(user.roles))


def _is_clinical(user: CurrentUser) -> bool:
    return bool({Role.ADMIN, *CLINICIAN_ROLES} & set(user.roles))


def _contact_out(row: dict, user: CurrentUser) -> ContactOut:
    """Coordinators get the client without the clinical fields."""
    if not _is_clinical(user):
        row = {**row, **{f: None for f in CLINICAL_FIELDS}}
    return ContactOut(**row)


def _check_contact_input(db, user: CurrentUser, changes: dict) -> None:
    if not _is_clinical(user) and any(f in changes for f in CLINICAL_FIELDS):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only clinicians can record clinical fields")
    if changes.get("referred_to_id"):
        try:
            service.check_staff(db.auth.admin, changes["referred_to_id"])
        except service.InvalidStaffError:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "referred_to_id must be an active staff member") from None


def _require_contact_access(db, user: CurrentUser, contact_id: str) -> None:
    """Therapists only reach their own clients; to them everyone else's simply doesn't exist."""
    if _is_therapist_only(user) and not service.is_assigned(db, user.id, contact_id):
        raise _not_found()


# --- leads -------------------------------------------------------------------------------------


@leads_router.get("")
def list_leads(
    _: OpsStaff,
    limit: Limit = 20,
    offset: Offset = 0,
    qualification_status: Annotated[
        Literal["new", "contacted", "in_qualification", "qualified", "disqualified", "converted"] | None,
        Query(alias="status"),
    ] = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    exclude_converted: bool = False,
) -> list[LeadOut]:
    """exclude_converted hides leads that already became clients (they live on the clients list)."""
    return [LeadOut(**r) for r in service.list_leads(get_supabase(), limit, offset, qualification_status, q, exclude_converted)]


@leads_router.post("", status_code=status.HTTP_201_CREATED)
def create_lead(data: LeadCreate, current: OpsStaff) -> LeadOut:
    db = get_supabase()
    row = service.create_lead(db, data.model_dump(mode="json", exclude_none=True), current.id)
    audit.record(db, current, "lead.create", "lead", row["id"])
    return LeadOut(**row)


@leads_router.get("/{lead_id}")
def get_lead(lead_id: UUID, _: OpsStaff) -> LeadOut:
    try:
        return LeadOut(**service.get_lead(get_supabase(), str(lead_id)))
    except service.NotFoundError:
        raise _not_found() from None


@leads_router.patch("/{lead_id}")
def update_lead(lead_id: UUID, data: LeadUpdate, current: OpsStaff) -> LeadOut:
    changes = data.model_dump(mode="json", exclude_unset=True)
    if not changes:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Send at least one field to update")
    db = get_supabase()
    try:
        row = service.update_lead(db, str(lead_id), changes)
    except service.NotFoundError:
        raise _not_found() from None
    except service.LeadAlreadyConvertedError:
        raise HTTPException(status.HTTP_409_CONFLICT, "A converted lead's status can't be changed") from None
    audit.record(db, current, "lead.update", "lead", str(lead_id), fields=sorted(changes))
    return LeadOut(**row)


@leads_router.post("/{lead_id}/convert", status_code=status.HTTP_201_CREATED)
def convert_lead(lead_id: UUID, current: OpsStaff) -> ContactOut:
    db = get_supabase()
    try:
        contact = service.convert_lead(db, str(lead_id), current.id)
    except service.NotFoundError:
        raise _not_found() from None
    except service.LeadAlreadyConvertedError:
        raise HTTPException(status.HTTP_409_CONFLICT, "This lead has already been converted") from None
    except service.LeadNotQualifiedError:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only qualified leads can be converted") from None
    audit.record(db, current, "lead.convert", "lead", str(lead_id), contact_id=contact["id"])
    return _contact_out(contact, current)


# --- contacts ----------------------------------------------------------------------------------


@contacts_router.get("")
def list_contacts(
    current: AnyStaff,
    limit: Limit = 20,
    offset: Offset = 0,
    contact_status: Annotated[Literal["active", "inactive"] | None, Query(alias="status")] = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
) -> list[ContactOut]:
    therapist_id = current.id if _is_therapist_only(current) else None
    rows = service.list_contacts(get_supabase(), limit, offset, contact_status, q, therapist_id)
    return [_contact_out(r, current) for r in rows]


@contacts_router.post("", status_code=status.HTTP_201_CREATED)
def create_contact(data: ContactCreate, current: AnyStaff) -> ContactOut:
    db = get_supabase()
    payload = data.model_dump(mode="json", exclude_none=True)
    _check_contact_input(db, current, payload)
    row = service.create_contact(db, payload, current.id)
    audit.record(db, current, "contact.create", "contact", row["id"])
    if _is_therapist_only(current):
        # A therapist's own contact is assigned to them straight away (they couldn't see it
        # otherwise). The manager can still add or end assignments afterwards.
        service.assign(db, row["id"], current.id, current.id, "Created by therapist")
        audit.record(db, current, "assignment.create", "contact", row["id"], therapist_id=current.id, auto=True)
    return _contact_out(row, current)


@contacts_router.get("/{contact_id}")
def get_contact(contact_id: UUID, current: AnyStaff) -> ContactOut:
    db = get_supabase()
    _require_contact_access(db, current, str(contact_id))
    try:
        return _contact_out(service.get_contact(db, str(contact_id)), current)
    except service.NotFoundError:
        raise _not_found() from None


@contacts_router.patch("/{contact_id}")
def update_contact(contact_id: UUID, data: ContactUpdate, current: AnyStaff) -> ContactOut:
    changes = data.model_dump(mode="json", exclude_unset=True, exclude_none=True)
    if not changes:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Send at least one field to update")
    db = get_supabase()
    _require_contact_access(db, current, str(contact_id))
    _check_contact_input(db, current, changes)
    try:
        row = service.update_contact(db, str(contact_id), changes)
    except service.NotFoundError:
        raise _not_found() from None
    audit.record(db, current, "contact.update", "contact", str(contact_id), fields=sorted(changes))
    return _contact_out(row, current)


@contacts_router.get("/{contact_id}/assignments")
def contact_assignments(contact_id: UUID, current: AnyStaff) -> list[AssignmentOut]:
    db = get_supabase()
    _require_contact_access(db, current, str(contact_id))
    rows = service.list_assignments(db, str(contact_id), None, None, 100, 0)
    return [AssignmentOut(**r) for r in rows]


# --- assignments -------------------------------------------------------------------------------


@assignments_router.get("")
def list_assignments(
    _: OpsStaff,
    limit: Limit = 50,
    offset: Offset = 0,
    therapist_id: UUID | None = None,
    contact_id: UUID | None = None,
    assignment_status: Annotated[Literal["active", "ended"] | None, Query(alias="status")] = None,
) -> list[AssignmentOut]:
    rows = service.list_assignments(
        get_supabase(), str(contact_id) if contact_id else None,
        str(therapist_id) if therapist_id else None, assignment_status, limit, offset,
    )
    return [AssignmentOut(**r) for r in rows]


@assignments_router.post("", status_code=status.HTTP_201_CREATED)
def create_assignment(data: AssignmentCreate, current: OpsStaff) -> AssignmentOut:
    db = get_supabase()
    try:
        service.check_therapist(db.auth.admin, str(data.therapist_id), allow_admin=True)
        row = service.assign(db, str(data.contact_id), str(data.therapist_id), current.id, data.reason)
    except service.InvalidTherapistError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "therapist_id must be an active therapist") from None
    except service.NotFoundError:
        raise _not_found() from None
    except service.AssignmentExistsError:
        raise HTTPException(status.HTTP_409_CONFLICT, "This therapist is already assigned to this client") from None
    audit.record(db, current, "assignment.create", "contact", str(data.contact_id), therapist_id=str(data.therapist_id))
    return AssignmentOut(**row)


@assignments_router.post("/{assignment_id}/end")
def end_assignment(assignment_id: UUID, current: OpsStaff) -> AssignmentOut:
    db = get_supabase()
    try:
        row = service.end_assignment(db, str(assignment_id))
    except service.NotFoundError:
        raise _not_found() from None
    audit.record(db, current, "assignment.end", "contact", row["contact_id"], therapist_id=row["therapist_id"])
    return AssignmentOut(**row)


# --- therapists --------------------------------------------------------------------------------


@therapists_router.get("")
def list_therapists(
    _: OpsStaff, for_step: Literal["consultation", "therapy", "assessment"] | None = None,
) -> list[TherapistOut]:
    """Clinicians by default; `for_step` lists who may take that step (the admin too where allowed)."""
    db = get_supabase()
    return [TherapistOut(**t) for t in service.list_therapists(db, db.auth.admin, for_step)]
