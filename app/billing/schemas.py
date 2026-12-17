from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from app.money import money

from app.crm.schemas import _text

Money = Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2)]
Rate = Annotated[Decimal, Field(ge=0, le=100, max_digits=5, decimal_places=2)]
# Amounts read back from the database: PostgREST sends numerics as JSON numbers, so re-apply 2 places.
MoneyOut = Annotated[Decimal, BeforeValidator(money)]
Category = Literal["consultation", "assessment", "therapy"]


# --- services ----------------------------------------------------------------------------------


class ServiceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: _text(200)
    category: Category
    description: _text(2000) | None = None
    default_price: Money
    tax_rate: Rate = Decimal("0")
    duration_minutes: Annotated[int, Field(ge=1, le=480)] | None = None
    buffer_minutes: Annotated[int, Field(ge=0, le=120)] = 15  # free time kept before and after a booking of this service
    units_included: Annotated[int, Field(ge=1, le=100)] = 1  # bookings one unit of this service covers


class ServiceUpdate(BaseModel):
    """Changing a price never touches existing invoices: they keep the price they were issued at."""

    model_config = ConfigDict(extra="forbid")

    name: _text(200) | None = None
    category: Category | None = None
    description: _text(2000) | None = None
    default_price: Money | None = None
    tax_rate: Rate | None = None
    duration_minutes: Annotated[int, Field(ge=1, le=480)] | None = None
    buffer_minutes: Annotated[int, Field(ge=0, le=120)] | None = None
    units_included: Annotated[int, Field(ge=1, le=100)] | None = None
    status: Literal["active", "inactive"] | None = None


class ServiceOut(BaseModel):
    id: UUID
    name: str
    category: str
    description: str | None
    default_price: MoneyOut
    tax_rate: MoneyOut
    duration_minutes: int | None
    buffer_minutes: int = 15
    units_included: int = 1
    status: str
    created_at: datetime
    updated_at: datetime


# --- invoices ----------------------------------------------------------------------------------


class InvoiceItemIn(BaseModel):
    """Price always comes from the service, never from the caller."""

    model_config = ConfigDict(extra="forbid")

    service_id: UUID
    quantity: Annotated[int, Field(ge=1, le=1000)] = 1
    description: _text(500) | None = None
    consultation_id: UUID | None = None
    assessment_id: UUID | None = None
    therapy_session_id: UUID | None = None

    @model_validator(mode="after")
    def one_record(self):
        if sum(x is not None for x in (self.consultation_id, self.assessment_id, self.therapy_session_id)) > 1:
            raise ValueError("A line can bill at most one consultation, assessment or session")
        return self


class InvoiceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contact_id: UUID
    therapist_id: UUID | None = None  # the admin must name one; therapists invoice as themselves
    due_date: date | None = None
    discount_amount: Money = Decimal("0")
    notes: _text(2000) | None = None
    items: Annotated[list[InvoiceItemIn], Field(min_length=1, max_length=50)]
    # The case this invoice pays for: once paid or waived, its lines (category x units) are what the case may book.
    case_id: UUID | None = None


class InvoiceSettle(BaseModel):
    """Body of mark-paid / waive. Nothing to send: what the invoice covers comes from its lines."""

    model_config = ConfigDict(extra="forbid")


class InvoiceUpdate(BaseModel):
    """Draft invoices only: once issued, an invoice is never silently changed."""

    model_config = ConfigDict(extra="forbid")

    due_date: date | None = None
    discount_amount: Money | None = None
    notes: _text(2000) | None = None


class InvoiceItemOut(BaseModel):
    id: UUID
    service_id: UUID
    description: str
    quantity: int
    unit_price: MoneyOut
    tax_rate: MoneyOut
    line_total: MoneyOut
    tax_amount: MoneyOut
    consultation_id: UUID | None = None
    assessment_id: UUID | None = None
    therapy_session_id: UUID | None = None
    category: str | None = None
    units: int = 1  # bookings this line covers once the invoice is paid or waived


class PaymentOut(BaseModel):
    id: UUID
    razorpay_payment_id: str
    amount: MoneyOut
    currency: str
    method: str | None = None
    status: str
    paid_at: datetime


class InvoiceOut(BaseModel):
    id: UUID
    invoice_number: str
    contact_id: UUID
    contact_name: str | None = None      # so lists show people, not ids
    therapist_id: UUID
    therapist_name: str | None = None
    invoice_date: date
    due_date: date | None
    currency: str
    subtotal: MoneyOut
    tax_amount: MoneyOut
    discount_amount: MoneyOut
    total_amount: MoneyOut
    amount_paid: MoneyOut
    balance_due: MoneyOut
    status: str                 # stored status
    display_status: str         # status, or "overdue" when issued/partially paid and past due
    case_id: UUID | None = None
    case_step: str | None = None
    notes: str | None = None
    issued_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    items: list[InvoiceItemOut] = []
    payments: list[PaymentOut] = []


# --- reports -----------------------------------------------------------------------------------


class TherapistReport(BaseModel):
    therapist_id: str
    name: str | None = None
    clients_assigned: int = 0
    clients_attended: int = 0
    sessions_scheduled: int = 0
    sessions_completed: int = 0
    consultations_completed: int = 0
    assessments_completed: int = 0
    revenue_generated: Decimal = Decimal("0.00")   # finalized invoices (issued, partly paid or paid)
    collected_revenue: Decimal = Decimal("0.00")   # actual payments received
    pending_invoice_amount: Decimal = Decimal("0.00")


class RevenueReport(BaseModel):
    date_from: date
    date_to: date
    therapists: list[TherapistReport]
    totals: TherapistReport
