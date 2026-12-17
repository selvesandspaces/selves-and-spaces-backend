import logging
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status

from app.audit import service as audit
from app.auth.deps import CurrentUser, require_roles
from app.auth.roles import Role
from app.config import get_settings
from app.crm import service as crm
from app.prescriptions.pdf import render_prescription_pdf
from app.prescriptions import service
from app.prescriptions.schemas import PrescriptionCreate, PrescriptionOut, PrescriptionUpdate
from app.supabase_client import get_supabase
from app.therapy import service as therapy
from app.therapy.router import _contact_access, _is_admin, _not_found

logger = logging.getLogger("audit")

# Prescriptions are the one clinical thing a specialist or fellow never sees: only the admin and consultants.
Prescriber = Annotated[CurrentUser, Depends(require_roles(Role.ADMIN, Role.CONSULTANT))]

router = APIRouter(tags=["prescriptions"])


def _consultation(db, user: CurrentUser, consultation_id: UUID) -> dict:
    try:
        row = therapy.get_record(db, "consultation", str(consultation_id))
    except crm.NotFoundError:
        raise _not_found() from None
    _contact_access(db, user, row["contact_id"])
    return row


def _prescription(db, user: CurrentUser, prescription_id: UUID) -> dict:
    try:
        row = service.get_prescription(db, str(prescription_id))
    except crm.NotFoundError:
        raise _not_found() from None
    _contact_access(db, user, row["contact_id"])
    return row


def _require_author(user: CurrentUser, row: dict) -> None:
    if not _is_admin(user) and row["prescribed_by"] != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the prescriber can change this")


@router.get("/consultations/{consultation_id}/prescriptions")
def list_prescriptions(consultation_id: UUID, current: Prescriber) -> list[PrescriptionOut]:
    db = get_supabase()
    consultation = _consultation(db, current, consultation_id)
    if _is_admin(current):
        audit.record(db, current, "clinical.read", "prescription_list", consultation["id"])
    return [PrescriptionOut(**r) for r in service.list_for_consultation(db, consultation["id"])]


@router.post("/consultations/{consultation_id}/prescriptions", status_code=status.HTTP_201_CREATED)
def create_prescription(consultation_id: UUID, data: PrescriptionCreate, current: Prescriber) -> PrescriptionOut:
    db = get_supabase()
    consultation = _consultation(db, current, consultation_id)
    if consultation["status"] in ("cancelled", "no_show"):
        raise HTTPException(status.HTTP_409_CONFLICT, "A cancelled or missed consultation can't have a prescription")
    payload = data.model_dump(mode="json", exclude_none=True)
    items = [{k: v for k, v in it.items()} for it in payload["items"]]
    row = service.create_prescription(db, consultation, current.id, payload.get("notes"), items)
    audit.record(db, current, "prescription.create", "prescription", row["id"], consultation_id=consultation["id"], items=len(items))
    return PrescriptionOut(**row)


@router.get("/prescriptions/{prescription_id}")
def read_prescription(prescription_id: UUID, current: Prescriber) -> PrescriptionOut:
    db = get_supabase()
    row = _prescription(db, current, prescription_id)
    if _is_admin(current):
        audit.record(db, current, "clinical.read", "prescription", row["id"])
    return PrescriptionOut(**row)


@router.get("/prescriptions/{prescription_id}/pdf")
def prescription_pdf(prescription_id: UUID, current: Prescriber) -> Response:
    db = get_supabase()
    row = _prescription(db, current, prescription_id)
    client = db.table("contacts").select("full_name").eq("id", row["contact_id"]).limit(1).execute().data
    prescriber = None
    try:
        user = db.auth.admin.get_user_by_id(row["prescribed_by"]).user
        prescriber = (user.user_metadata or {}).get("name") or user.email
    except Exception:
        pass
    pdf = render_prescription_pdf(row, row["items"], client[0]["full_name"] if client else "", prescriber, get_settings().business_name)
    audit.record(db, current, "prescription.download", "prescription", row["id"])
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="prescription-{str(row["created_at"])[:10]}.pdf"'})


@router.patch("/prescriptions/{prescription_id}")
def update_prescription(prescription_id: UUID, data: PrescriptionUpdate, current: Prescriber) -> PrescriptionOut:
    db = get_supabase()
    changes = data.model_dump(mode="json", exclude_unset=True)
    if not changes:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Send at least one field to update")
    row = _prescription(db, current, prescription_id)
    _require_author(current, row)
    updated = service.update_prescription(db, row, changes)
    audit.record(db, current, "prescription.update", "prescription", row["id"], fields=sorted(changes))
    return PrescriptionOut(**updated)


@router.delete("/prescriptions/{prescription_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_prescription(prescription_id: UUID, current: Prescriber) -> Response:
    db = get_supabase()
    row = _prescription(db, current, prescription_id)
    _require_author(current, row)
    service.delete_prescription(db, row["id"])
    audit.record(db, current, "prescription.delete", "prescription", row["id"], consultation_id=row["consultation_id"])
    return Response(status_code=status.HTTP_204_NO_CONTENT)
