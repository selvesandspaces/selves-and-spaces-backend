import logging
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.audit import service as audit
from app.auth.deps import CurrentUser, require_roles
from app.auth.roles import CLINICIAN_ROLES, CONSULTANT_ROLES, Role
from app.crm import service as crm
from app.supabase_client import get_supabase
from app.therapy import service
from app.therapy.schemas import (
    AssessmentCreate, AssessmentOut, AssessmentUpdate, ConsultationCreate, ConsultationOut, ConsultationUpdate,
    NoteCreate, NoteOut, NoteUpdate, SessionCreate, SessionOut, SessionUpdate,
)

logger = logging.getLogger("audit")

# Clinical data: the admin and clinicians only. Coordinators get a 403, always.
Clinical = Annotated[CurrentUser, Depends(require_roles(Role.ADMIN, *CLINICIAN_ROLES))]
Consultant = Annotated[CurrentUser, Depends(require_roles(*CONSULTANT_ROLES))]

router = APIRouter(tags=["therapy"])

Limit = Annotated[int, Query(ge=1, le=200)]
Offset = Annotated[int, Query(ge=0)]


def _is_admin(user: CurrentUser) -> bool:
    return Role.ADMIN in user.roles


def _not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "Not found")


def _contact_access(db, user: CurrentUser, contact_id: str) -> None:
    """Therapists reach only their actively assigned clients; to them anyone else's doesn't exist."""
    try:
        crm.get_contact(db, contact_id)
    except crm.NotFoundError:
        raise _not_found() from None
    if not _is_admin(user) and not crm.is_assigned(db, user.id, contact_id):
        raise _not_found()


def _audit_read(db, user: CurrentUser, entity_type: str, entity_id: str) -> None:
    audit.record(db, user, "clinical.read", entity_type, entity_id)  # health data: every role's reads are recorded


def _author(db, user: CurrentUser, contact_id: str, requested: UUID | None) -> str:
    _contact_access(db, user, contact_id)
    if not _is_admin(user):
        if requested is not None and str(requested) != user.id:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "You can only record your own work")
        return user.id
    if requested is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "therapist_id is required")
    try:
        crm.check_therapist(db.auth.admin, str(requested))
    except crm.InvalidTherapistError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "therapist_id must be an active therapist") from None
    if not crm.is_assigned(db, str(requested), contact_id):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "That therapist is not assigned to this client")
    return str(requested)


def _require_owner(user: CurrentUser, row: dict) -> None:
    if not _is_admin(user) and row["therapist_id"] != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the recording therapist can change this")


def _register(kind: str, plural: str, Create, Update, Out) -> None:
    # Consultations (with their recommendations) are for the admin and consultants; specialists and fellows do therapy.
    Access = Consultant if kind == "consultation" else Clinical

    def create(data: Create, current: Access) -> Out:  # type: ignore[valid-type]
        db = get_supabase()
        contact_id = str(data.contact_id)
        therapist_id = _author(db, current, contact_id, data.therapist_id)
        if data.appointment_id:
            try:
                service.validate_appointment(db, kind, str(data.appointment_id), contact_id, therapist_id)
            except service.AppointmentMismatchError as e:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from None
            except service.AppointmentLinkedError:
                raise HTTPException(status.HTTP_409_CONFLICT, "That appointment already has a record") from None
        payload = data.model_dump(mode="json", exclude_none=True)
        try:
            payload.update(service.validate_links(db, kind, payload))
        except service.CaseLinkError as e:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from None
        row = service.create_record(db, kind, payload, therapist_id, current.id)
        audit.record(db, current, f"{kind}.create", kind, row["id"], contact_id=contact_id)
        return Out(**service.attach_plan(db, kind, [row])[0])

    def read(record_id: UUID, current: Access) -> Out:  # type: ignore[valid-type]
        db = get_supabase()
        try:
            row = service.get_record(db, kind, str(record_id))
        except crm.NotFoundError:
            raise _not_found() from None
        _contact_access(db, current, row["contact_id"])
        _audit_read(db, current, kind, row["id"])
        return Out(**service.attach_plan(db, kind, [row])[0])

    def update(record_id: UUID, data: Update, current: Access) -> Out:  # type: ignore[valid-type]
        db = get_supabase()
        changes = data.model_dump(mode="json", exclude_unset=True)
        if not changes:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Send at least one field to update")
        try:
            row = service.get_record(db, kind, str(record_id))
        except crm.NotFoundError:
            raise _not_found() from None
        _contact_access(db, current, row["contact_id"])
        _require_owner(current, row)
        try:
            updated = service.update_record(db, kind, row, changes)
        except service.InvalidTransitionError as e:
            raise HTTPException(status.HTTP_409_CONFLICT, f"Invalid change ({e})") from None
        audit.record(db, current, f"{kind}.update", kind, row["id"], fields=sorted(changes))
        if "status" in changes and row["status"] != updated["status"]:
            audit.record(db, current, f"{kind}.status", kind, row["id"], old=row["status"], new=updated["status"])
        return Out(**service.attach_plan(db, kind, [updated])[0])

    def history(contact_id: UUID, current: Access, limit: Limit = 50, offset: Offset = 0) -> list[Out]:  # type: ignore[valid-type]
        db = get_supabase()
        _contact_access(db, current, str(contact_id))
        rows = service.list_records(db, kind, str(contact_id), limit, offset)
        _audit_read(db, current, f"{kind}_list", str(contact_id))
        return [Out(**r) for r in service.attach_plan(db, kind, rows)]

    def list_all(current: Access, limit: Limit = 100, offset: Offset = 0) -> list[Out]:  # type: ignore[valid-type]
        """Every client's records: all of them for the admin, only the therapist's own for a therapist."""
        db = get_supabase()
        rows = service.list_all(db, kind, None if _is_admin(current) else current.id, None, limit, offset)
        _audit_read(db, current, f"{kind}_list_all", current.id)
        return [Out(**r) for r in service.attach_plan(db, kind, rows)]

    router.add_api_route(f"/{plural}", list_all, methods=["GET"], response_model=list[Out])
    router.add_api_route(f"/{plural}", create, methods=["POST"], status_code=status.HTTP_201_CREATED, response_model=Out)
    router.add_api_route(f"/{plural}/{{record_id}}", read, methods=["GET"], response_model=Out)
    router.add_api_route(f"/{plural}/{{record_id}}", update, methods=["PATCH"], response_model=Out)
    router.add_api_route(f"/contacts/{{contact_id}}/{plural}", history, methods=["GET"], response_model=list[Out])


_register("consultation", "consultations", ConsultationCreate, ConsultationUpdate, ConsultationOut)
_register("assessment", "assessments", AssessmentCreate, AssessmentUpdate, AssessmentOut)
_register("session", "sessions", SessionCreate, SessionUpdate, SessionOut)


# --- session notes -----------------------------------------------------------------------------


def _session(db, user: CurrentUser, session_id: UUID) -> dict:
    try:
        session = service.get_record(db, "session", str(session_id))
    except crm.NotFoundError:
        raise _not_found() from None
    _contact_access(db, user, session["contact_id"])
    return session


def _note_out(note: dict, user: CurrentUser) -> NoteOut:
    # Private notes stay with their author (and the admin).
    if not _is_admin(user) and note["author_id"] != user.id:
        note = {**note, "private_notes": None}
    return NoteOut(**note)


@router.post("/sessions/{session_id}/notes", status_code=status.HTTP_201_CREATED)
def add_note(session_id: UUID, data: NoteCreate, current: Clinical) -> NoteOut:
    db = get_supabase()
    session = _session(db, current, session_id)
    _require_owner(current, session)
    try:
        note = service.create_note(db, session, current.id, data.model_dump(exclude_none=True))
    except service.SessionNotNotableError:
        raise HTTPException(status.HTTP_409_CONFLICT, "Notes can be added once the session has started") from None
    audit.record(db, current, "session_note.create", "session_note", note["note_group"], session_id=str(session_id))
    return _note_out(note, current)


@router.get("/sessions/{session_id}/notes")
def list_notes(session_id: UUID, current: Clinical) -> list[NoteOut]:
    db = get_supabase()
    _session(db, current, session_id)
    notes = service.current_notes(db, str(session_id))
    _audit_read(db, current, "session_notes", str(session_id))
    return [_note_out(n, current) for n in notes]


@router.patch("/sessions/{session_id}/notes/{note_group}")
def revise_note(session_id: UUID, note_group: UUID, data: NoteUpdate, current: Clinical) -> NoteOut:
    """Editing never overwrites: it adds a new revision, and the old text stays in the history."""
    db = get_supabase()
    changes = data.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Send at least one field to update")
    session = _session(db, current, session_id)
    _require_owner(current, session)
    try:
        note = service.revise_note(db, str(session_id), str(note_group), current.id, changes, editor_is_admin=_is_admin(current))
    except crm.NotFoundError:
        raise _not_found() from None
    audit.record(db, current, "session_note.revise", "session_note", str(note_group), revision=note["revision"], fields=sorted(changes))
    return _note_out(note, current)


@router.get("/sessions/{session_id}/notes/{note_group}/history")
def note_history(session_id: UUID, note_group: UUID, current: Clinical) -> list[NoteOut]:
    db = get_supabase()
    _session(db, current, session_id)
    try:
        history = service.note_history(db, str(session_id), str(note_group))
    except crm.NotFoundError:
        raise _not_found() from None
    _audit_read(db, current, "session_note_history", str(note_group))
    return [_note_out(n, current) for n in history]
