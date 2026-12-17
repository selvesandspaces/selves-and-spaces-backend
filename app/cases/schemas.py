from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.crm.schemas import _text

Pathway = Literal["consultation", "assessment", "therapy"]
Stage = Literal[
    "triaged", "consultation_scheduled", "consultation_done", "awaiting_confirmation", "assessment",
    "assessment_done", "therapy", "closed",
]
Step = Literal["consultation", "assessment", "therapy"]
PaymentStatus = Literal["unpaid", "paid", "waived"]


class CaseCreate(BaseModel):
    """Triage decision after the intake call. Give a lead (first contact) or an existing client (a new journey)."""

    model_config = ConfigDict(extra="forbid")

    lead_id: UUID | None = None
    contact_id: UUID | None = None
    pathway: Pathway
    triage_notes: _text(5000) | None = None
    therapist_id: UUID | None = None  # the therapist for this journey; creates the client assignment

    @model_validator(mode="after")
    def one_subject(self):
        if (self.lead_id is None) == (self.contact_id is None):
            raise ValueError("Send exactly one of lead_id or contact_id")
        return self


class ConfirmNext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["confirm", "decline"]
    therapist_id: UUID | None = None  # optionally assign the therapist who will take the next step (not for an assessment)
    assessment_coordinator_id: UUID | None = None  # confirming an assessment needs one (a consultant or the admin)


class CaseClose(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: _text(1000)


class AssessmentPlan(BaseModel):
    """How many numbered assessments come before the review (default 3). The review is always the last stage."""

    model_config = ConfigDict(extra="forbid")

    assessment_count: Annotated[int, Field(ge=1, le=20)]


class NextStep(BaseModel):
    """What happens once the assessment is done: start therapy, or end the case."""

    model_config = ConfigDict(extra="forbid")

    next: Literal["therapy", "none"]
    therapist_id: UUID | None = None  # optionally assign who takes therapy


class AssessmentCoordinator(BaseModel):
    """The consultant (or admin) the case's assessment invoices are billed under."""

    model_config = ConfigDict(extra="forbid")

    assessment_coordinator_id: UUID


class StepOut(BaseModel):
    step: str
    payment_status: str
    paid_at: datetime | None = None
    paid_by: UUID | None = None
    amount: Decimal | None = None
    note: str | None = None
    sessions_allowed: int | None = None


class Entitlement(BaseModel):
    """What the case has paid for in one category, counted from its paid or waived invoice lines."""

    category: str
    paid: int
    booked: int
    remaining: int
    payment_status: str


class NextAppointment(BaseModel):
    id: UUID
    start_at: datetime
    appointment_type: str


class CaseOut(BaseModel):
    id: UUID
    lead_id: UUID | None
    contact_id: UUID
    pathway: str
    stage: str
    triage_notes: str | None
    coordinator_id: UUID | None
    therapist_id: UUID | None = None
    assessment_coordinator_id: UUID | None = None  # consultant/admin the assessment invoices are billed under
    closed_reason: str | None = None
    closed_at: datetime | None = None
    payment_status: str | None = None  # of the current step
    steps: list[StepOut] = []
    sessions_allowed: int | None = None
    sessions_used: int = 0
    entitlements: list[Entitlement] = []
    assessment_count: int = 3  # numbered assessments planned before the review (the review is one more stage)
    assessment_stage: int | None = None  # the stage the next assessment booking will be
    assessment_done: int = 0
    next_appointment: NextAppointment | None = None
    next_session_date: date | None = None  # the therapist's suggested next therapy session, until it is booked
    # The therapist's structured recommendation from the case's consultation. Only this value is shown
    # here; the consultation's notes stay clinical.
    consultation_id: UUID | None = None
    recommendation_id: UUID | None = None
    recommendation_kind: str | None = None
    recommended_next: str | None = None
    coordinator_name: str | None = None  # filled on the single-case view only
    recommendation_status: str | None = None
    created_at: datetime
    updated_at: datetime
