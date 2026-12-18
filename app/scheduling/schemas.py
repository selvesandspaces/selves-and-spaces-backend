from datetime import date, datetime, time
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.crm.schemas import _text

AppointmentType = Literal["consultation", "assessment", "therapy"]
AppointmentStatus = Literal["scheduled", "confirmed", "completed", "cancelled", "rescheduled", "no_show"]
MAX_MINUTES = 8 * 60


def _check_span(start: datetime | None, end: datetime | None, limit: bool = True) -> None:
    if start and end:
        if end <= start:
            raise ValueError("end_at must be after start_at")
        if limit and (end - start).total_seconds() > MAX_MINUTES * 60:
            raise ValueError("An appointment can be at most 8 hours long")


class AvailabilityCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    therapist_id: UUID | None = None  # therapists manage their own; managers must name one
    day_of_week: Annotated[int, Field(ge=0, le=6)]  # 0 = Monday
    start_time: time
    end_time: time
    effective_from: date | None = None
    effective_until: date | None = None

    @model_validator(mode="after")
    def check(self):
        if self.end_time <= self.start_time:
            raise ValueError("end_time must be after start_time")
        if self.effective_from and self.effective_until and self.effective_until < self.effective_from:
            raise ValueError("effective_until must not be before effective_from")
        return self


class AvailabilityOut(BaseModel):
    id: UUID
    therapist_id: UUID
    day_of_week: int
    start_time: time
    end_time: time
    effective_from: date
    effective_until: date | None


class BlockCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    therapist_id: UUID | None = None
    start_at: AwareDatetime
    end_at: AwareDatetime
    reason: _text(500) | None = None

    @model_validator(mode="after")
    def check(self):
        _check_span(self.start_at, self.end_at, limit=False)  # blocked time has no length limit
        return self


class BlockOut(BaseModel):
    id: UUID
    therapist_id: UUID
    start_at: datetime
    end_at: datetime
    reason: str | None = None


class BlockListOut(BlockOut):
    owner_name: str
    mine: bool


class AppointmentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contact_id: UUID
    therapist_id: UUID | None = None  # therapists book themselves; managers must name one
    appointment_type: AppointmentType
    start_at: AwareDatetime
    end_at: AwareDatetime
    notes: _text(2000) | None = None
    case_id: UUID  # the client journey this booking belongs to; its stage and payment gate the booking
    service_id: UUID | None = None  # the service being booked: when it has a duration, the booking may not be shorter
    # Managers/admin only: book outside the therapist's working hours.
    override_hours: bool = False

    @model_validator(mode="after")
    def check(self):
        _check_span(self.start_at, self.end_at)
        return self


class AppointmentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_at: AwareDatetime | None = None
    end_at: AwareDatetime | None = None
    status: Literal["confirmed", "completed", "cancelled", "no_show"] | None = None
    notes: _text(2000) | None = None
    override_hours: bool = False

    @model_validator(mode="after")
    def check(self):
        _check_span(self.start_at, self.end_at)
        return self


class AppointmentOut(BaseModel):
    id: UUID
    contact_id: UUID
    contact_name: str | None = None
    therapist_id: UUID
    appointment_type: str
    case_id: UUID | None = None
    case_stage: str | None = None
    stage: int | None = None  # assessment stage: 1..n, then the review
    is_review: bool = False
    payment_status: str | None = None
    start_at: datetime
    end_at: datetime
    status: str
    created_by: UUID | None
    notes: str | None
    created_at: datetime
    updated_at: datetime


class Interval(BaseModel):
    start_at: datetime
    end_at: datetime


class TherapistAvailabilityOut(BaseModel):
    """What other staff may see of a therapist's calendar: no client details."""

    therapist_id: UUID
    timezone: str
    working_hours: list[AvailabilityOut]
    blocks: list[BlockOut]
    busy: list[Interval]


class NextFree(BaseModel):
    """Who may take a step, and when they are next free (None: nothing in the next two weeks)."""
    therapist_id: str
    next_free_slot: AwareDatetime | None = None
