import logging
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from app.audit import service as audit
from app.auth.deps import CurrentUser, require_roles
from app.auth.roles import BILLING_ROLES, CLINICIAN_ROLES, Role
from app.billing import service
from app.billing.schemas import (
    InvoiceCreate, InvoiceOut, InvoiceSettle, InvoiceUpdate, RevenueReport, ServiceCreate, ServiceOut, ServiceUpdate,
)
from app.config import get_settings
from app.crm import service as crm
from app.supabase_client import get_supabase

logger = logging.getLogger("audit")

Admin = Annotated[CurrentUser, Depends(require_roles(Role.ADMIN))]
AnyStaff = Annotated[
    CurrentUser, Depends(require_roles(Role.ADMIN, Role.COORDINATOR, *CLINICIAN_ROLES))
]
# Invoices and money: the admin and coordinators see all of them; a clinician only the invoices issued under them.
Billing = Annotated[CurrentUser, Depends(require_roles(Role.ADMIN, Role.COORDINATOR, *CLINICIAN_ROLES))]
# Recording money received or waiving a fee: never the clinician whose invoice it is (no marking their own invoices paid).
Ops = Annotated[CurrentUser, Depends(require_roles(Role.ADMIN, Role.COORDINATOR))]

services_router = APIRouter(prefix="/services", tags=["services"])
invoices_router = APIRouter(prefix="/invoices", tags=["invoices"])
reports_router = APIRouter(prefix="/admin/reports", tags=["reports"])


def q_positive(value) -> bool:
    return Decimal(str(value)) > 0


def _today() -> date:
    return datetime.now(ZoneInfo(get_settings().business_timezone)).date()


def _is_admin(user: CurrentUser) -> bool:
    return Role.ADMIN in user.roles


def _is_ops(user: CurrentUser) -> bool:
    """Admin and coordinators work across everyone's invoices (a coordinator never sees clinical records)."""
    return bool({Role.ADMIN, Role.COORDINATOR} & set(user.roles))


def _no_records_for_coordinator(user: CurrentUser, items) -> None:
    if Role.ADMIN not in user.roles and Role.COORDINATOR in user.roles and any(
        i.get(k) for i in items for k in ("consultation_id", "assessment_id", "therapy_session_id")
    ):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Coordinators bill services, not clinical records")


def _not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "Not found")


def _conflict(message: str) -> HTTPException:
    return HTTPException(status.HTTP_409_CONFLICT, message)


# --- services (price list) ---------------------------------------------------------------------


@services_router.post("", status_code=status.HTTP_201_CREATED)
def create_service(data: ServiceCreate, current: Admin) -> ServiceOut:
    db = get_supabase()
    row = service.create_service(db, data.model_dump(mode="json", exclude_none=True))
    audit.record(db, current, "service.create", "service", row["id"])
    return ServiceOut(**row)


@services_router.get("")
def list_services(
    current: AnyStaff,
    category: Literal["consultation", "assessment", "therapy"] | None = None,
    include_inactive: bool = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[ServiceOut]:
    active_only = not (include_inactive and _is_admin(current))
    return [ServiceOut(**r) for r in service.list_services(get_supabase(), active_only, category, limit, offset)]


@services_router.get("/{service_id}")
def get_service(service_id: UUID, current: AnyStaff) -> ServiceOut:
    try:
        row = service.get_service(get_supabase(), str(service_id))
    except crm.NotFoundError:
        raise _not_found() from None
    if row["status"] != "active" and not _is_admin(current):
        raise _not_found()  # inactive services are the admin's business only, same as the list
    return ServiceOut(**row)


@services_router.patch("/{service_id}")
def update_service(service_id: UUID, data: ServiceUpdate, current: Admin) -> ServiceOut:
    changes = data.model_dump(mode="json", exclude_unset=True, exclude_none=True)
    if not changes:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Send at least one field to update")
    db = get_supabase()
    try:
        row = service.update_service(db, str(service_id), changes)
    except crm.NotFoundError:
        raise _not_found() from None
    audit.record(db, current, "service.update", "service", str(service_id), fields=sorted(changes))
    return ServiceOut(**row)


@services_router.delete("/{service_id}", status_code=status.HTTP_204_NO_CONTENT)
def deactivate_service(service_id: UUID, current: Admin) -> Response:
    """Deactivates (never deletes): invoices that used it keep their history."""
    db = get_supabase()
    try:
        service.update_service(db, str(service_id), {"status": "inactive"})
    except crm.NotFoundError:
        raise _not_found() from None
    audit.record(db, current, "service.deactivate", "service", str(service_id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- invoices ----------------------------------------------------------------------------------


def _out(inv: dict) -> InvoiceOut:
    return InvoiceOut(**{**inv, "display_status": service.display_status(inv, _today())})


def _full(db, invoice_id: str) -> InvoiceOut:
    return _out(service.attach_names(db, [service.get_invoice_full(db, invoice_id)])[0])


def _invoice_for(db, user: CurrentUser, invoice_id: UUID) -> dict:
    """Therapists reach only invoices they issued; to them anyone else's doesn't exist."""
    try:
        inv = service.get_invoice(db, str(invoice_id))
    except crm.NotFoundError:
        raise _not_found() from None
    if not _is_ops(user) and inv["therapist_id"] != user.id:
        raise _not_found()
    return inv


def _invoice_author(db, user: CurrentUser, contact_id: str, requested: UUID | None, kind: str = "therapy") -> str:
    try:
        crm.get_contact(db, contact_id)
    except crm.NotFoundError:
        raise _not_found() from None
    if not _is_ops(user):
        if requested is not None and str(requested) != user.id:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "You can only invoice as yourself")
        if not crm.is_assigned(db, user.id, contact_id):
            raise _not_found()
        return user.id
    if requested is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "therapist_id is required")
    try:
        crm.check_therapist(db.auth.admin, str(requested), kind=kind)
    except crm.InvalidTherapistError:
        msg = ("therapist_id must be an active admin or consultant for a consultation" if kind == "consultation"
               else "therapist_id must be an active therapist")
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, msg) from None
    # The admin can issue for any client; everyone else must be assigned to them.
    if not crm.is_admin_user(db.auth.admin, str(requested)) and not crm.is_assigned(db, str(requested), contact_id):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "That therapist is not assigned to this client")
    return str(requested)


def _assessment_biller(db, user: CurrentUser, data: InvoiceCreate) -> str:
    """Assessment invoices are always issued under a consultant or the admin, never the person who handles the
    assessment: the case's assessment coordinator, else the one named (admin) or the caller (consultant)."""
    if not ({Role.COORDINATOR, *BILLING_ROLES} & set(user.roles)):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Assessments are billed by a consultant or the admin")
    try:
        crm.get_contact(db, str(data.contact_id))
    except crm.NotFoundError:
        raise _not_found() from None
    if not _is_ops(user) and not crm.is_assigned(db, user.id, str(data.contact_id)):
        raise _not_found()  # a consultant bills only their own clients
    biller = None
    if data.case_id:
        rows = db.table("cases").select("assessment_coordinator_id").eq("id", str(data.case_id)).limit(1).execute().data
        biller = rows[0]["assessment_coordinator_id"] if rows else None
        if not biller:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                "Assign the case's assessment coordinator before invoicing an assessment")
    if not biller:
        biller = str(data.therapist_id) if data.therapist_id else (user.id if not _is_ops(user) else None)
    if not biller:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Choose the consultant this assessment is billed under")
    if not _is_ops(user) and biller != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You can only invoice as yourself")
    try:
        crm.check_biller(db.auth.admin, biller)
    except crm.InvalidTherapistError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Assessments must be billed under an active consultant or admin") from None
    return biller


@invoices_router.post("", status_code=status.HTTP_201_CREATED)
def create_invoice(data: InvoiceCreate, current: Billing) -> InvoiceOut:
    db = get_supabase()
    items = data.model_dump(mode="json")["items"]
    _no_records_for_coordinator(current, items)
    if service.has_assessment_line(db, items):
        therapist_id = _assessment_biller(db, current, data)
    else:
        therapist_id = _invoice_author(db, current, str(data.contact_id), data.therapist_id,
                                       "consultation" if service.has_consultation_line(db, items) else "therapy")
    try:
        inv = service.create_invoice(db, data.model_dump(mode="json"), therapist_id, current.id)
    except (service.InvalidServiceError, service.InvalidRecordError) as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from None
    except service.InvalidDiscountError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Discount can't exceed the invoice total") from None
    except service.RecordAlreadyBilledError:
        raise _conflict("One of those records is already on another invoice") from None
    except service.InvalidCaseError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from None
    audit.record(db, current, "invoice.create", "invoice", inv["id"], number=inv["invoice_number"], total=str(inv["total_amount"]))
    return _out(service.attach_names(db, [inv])[0])


@invoices_router.get("")
def list_invoices(
    current: Billing,
    contact_id: UUID | None = None,
    therapist_id: UUID | None = None,
    invoice_status: Annotated[
        Literal["draft", "issued", "partially_paid", "paid", "cancelled", "refunded"] | None, Query(alias="status")
    ] = None,
    date_from: date | None = None,
    date_to: date | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[InvoiceOut]:
    scope = str(therapist_id) if therapist_id and _is_ops(current) else None
    if not _is_ops(current):
        scope = current.id  # a therapist's filter can never widen to others' invoices
    rows = service.list_invoices(get_supabase(), scope, str(contact_id) if contact_id else None, invoice_status,
                                 date_from, date_to, limit, offset)
    return [_out(r) for r in service.attach_names(get_supabase(), rows)]


@invoices_router.get("/{invoice_id}/pdf")
def invoice_pdf(invoice_id: UUID, current: Billing) -> Response:
    db = get_supabase()
    _invoice_for(db, current, invoice_id)
    pdf, inv = service.invoice_pdf(db, str(invoice_id))
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{inv["invoice_number"]}.pdf"'})


@invoices_router.get("/{invoice_id}")
def get_invoice(invoice_id: UUID, current: Billing) -> InvoiceOut:
    db = get_supabase()
    _invoice_for(db, current, invoice_id)
    return _full(db, str(invoice_id))


@invoices_router.patch("/{invoice_id}")
def update_invoice(invoice_id: UUID, data: InvoiceUpdate, current: Billing) -> InvoiceOut:
    changes = data.model_dump(mode="json", exclude_unset=True)
    if not changes:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Send at least one field to update")
    db = get_supabase()
    inv = _invoice_for(db, current, invoice_id)
    try:
        service.update_draft(db, inv, changes)
    except service.NotDraftError:
        raise _conflict("Issued invoices can't be edited; cancel and create a new one") from None
    except service.InvalidDiscountError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Discount can't exceed the invoice total") from None
    audit.record(db, current, "invoice.update", "invoice", inv["id"], fields=sorted(changes))
    return _full(db, inv["id"])


@invoices_router.post("/{invoice_id}/issue")
def issue_invoice(invoice_id: UUID, current: Billing) -> InvoiceOut:
    db = get_supabase()
    inv = _invoice_for(db, current, invoice_id)
    try:
        service.issue_invoice(db, inv, _today())
    except service.NotDraftError:
        raise _conflict("Only draft invoices can be issued") from None
    except service.InvalidAmountError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "An invoice must total at least 1.00 to be issued") from None
    audit.record(db, current, "invoice.issue", "invoice", inv["id"], number=inv["invoice_number"])
    return _full(db, inv["id"])


def _settle(invoice_id: UUID, data: InvoiceSettle, current: CurrentUser, payment_status: str) -> InvoiceOut:
    db = get_supabase()
    inv = _invoice_for(db, current, invoice_id)
    if inv["status"] not in service.PAYABLE:
        raise _conflict("Only issued or partially paid invoices can be marked paid or waived")
    if payment_status == "waived" and q_positive(inv["amount_paid"]):
        raise _conflict("An invoice with payments can't be waived")
    try:
        (service.pay_manually if payment_status == "paid" else service.waive)(db, inv)
    except service.NotSettlableError:
        raise _conflict("This invoice can no longer be settled") from None
    audit.record(db, current, f"invoice.{'mark_paid' if payment_status == 'paid' else 'waive'}", "invoice", inv["id"],
                 case=inv.get("case_id"), step=inv.get("case_step"))
    return _full(db, inv["id"])


@invoices_router.post("/{invoice_id}/mark-paid")
def mark_invoice_paid(invoice_id: UUID, current: Ops, data: InvoiceSettle | None = None) -> InvoiceOut:
    """Staff received the money (cash, UPI, bank transfer): pays the invoice in full and marks the linked case step paid."""
    return _settle(invoice_id, data or InvoiceSettle(), current, "paid")


@invoices_router.post("/{invoice_id}/waive")
def waive_invoice(invoice_id: UUID, current: Ops, data: InvoiceSettle | None = None) -> InvoiceOut:
    """Waives the fee (no payment) and marks the linked case step waived."""
    return _settle(invoice_id, data or InvoiceSettle(), current, "waived")


@invoices_router.post("/{invoice_id}/cancel")
def cancel_invoice(invoice_id: UUID, current: Billing) -> InvoiceOut:
    db = get_supabase()
    inv = _invoice_for(db, current, invoice_id)
    if not _is_ops(current) and inv["status"] != "draft":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the admin or a coordinator can cancel an issued invoice")
    try:
        service.cancel_invoice(db, inv)
    except service.NotCancellableError:
        raise _conflict("Invoices with payments (or already paid) can't be cancelled; refund instead") from None
    audit.record(db, current, "invoice.cancel", "invoice", inv["id"])
    return _full(db, inv["id"])


# --- reports -----------------------------------------------------------------------------------


@reports_router.get("/revenue")
def revenue_report(
    _: Admin,
    date_from: date,
    date_to: date,
    therapist_id: UUID | None = None,
) -> RevenueReport:
    """Service revenue per therapist. E-commerce revenue is deliberately not in here."""
    if date_to < date_from or date_to - date_from > timedelta(days=366):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Range must be 1 to 366 days")
    db = get_supabase()
    report = service.revenue_report(db, db.auth.admin, date_from, date_to,
                                    str(therapist_id) if therapist_id else None, ZoneInfo(get_settings().business_timezone))
    return RevenueReport(**report)
