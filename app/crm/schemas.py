from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StringConstraints, computed_field, model_validator


def _text(max_length: int, min_length: int = 1):
    return Annotated[str, StringConstraints(strip_whitespace=True, min_length=min_length, max_length=max_length)]


Email = Annotated[str, StringConstraints(strip_whitespace=True, max_length=320, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")]
Phone = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^\+?[0-9][0-9 \-]{5,18}[0-9]$")]

LeadStatus = Literal["new", "contacted", "in_qualification", "qualified", "disqualified"]
Communication = Literal["email", "phone", "whatsapp"]


class LeadCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    full_name: _text(200)
    email: Email | None = None
    phone: Phone | None = None
    source: _text(100) | None = None
    service_interest: _text(200) | None = None
    enquiry_description: _text(5000) | None = None
    preferred_time: _text(200) | None = None
    preferred_communication: Communication | None = None
    notes: _text(5000) | None = None
    assigned_manager_id: UUID | None = None


class LeadUpdate(BaseModel):
    """Status can move around freely except to 'converted', which only the convert action sets."""

    model_config = ConfigDict(extra="forbid")

    full_name: _text(200) | None = None
    email: Email | None = None
    phone: Phone | None = None
    source: _text(100) | None = None
    service_interest: _text(200) | None = None
    enquiry_description: _text(5000) | None = None
    preferred_time: _text(200) | None = None
    preferred_communication: Communication | None = None
    notes: _text(5000) | None = None
    assigned_manager_id: UUID | None = None
    qualification_status: LeadStatus | None = None
    disqualification_reason: _text(1000) | None = None

    @model_validator(mode="after")
    def reason_required_when_disqualified(self):
        if self.qualification_status == "disqualified" and not self.disqualification_reason:
            raise ValueError("A reason is required to disqualify a lead")
        return self


class LeadOut(BaseModel):
    id: UUID
    full_name: str
    email: str | None
    phone: str | None
    source: str | None
    service_interest: str | None
    enquiry_description: str | None
    preferred_time: str | None
    preferred_communication: str | None
    qualification_status: str
    disqualification_reason: str | None
    notes: str | None
    assigned_manager_id: UUID | None
    converted_contact_id: UUID | None
    created_at: datetime
    updated_at: datetime


CaseloadType = Literal["adult", "adolescent", "group", "individual"]
ContactStatus = Literal["active", "inactive", "discharged", "on_hold"]

# Fields only clinicians (and the admin) may read or write; coordinators never see them.
CLINICAL_FIELDS = ("clinician_recommendations",)


class ContactCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    full_name: _text(200)
    email: Email | None = None
    phone: Phone | None = None
    date_of_birth: date | None = None
    address: _text(1000) | None = None
    caseload_type: CaseloadType | None = None
    backup_contact_name: _text(200) | None = None
    backup_contact_phone: Phone | None = None
    backup_contact_relationship: _text(100) | None = None
    presenting_concerns: _text(5000) | None = None
    referred_to_id: UUID | None = None
    assessment_recommendations_provided: bool | None = None
    clinician_recommendations: _text(10000) | None = None


class ContactUpdate(ContactCreate):
    full_name: _text(200) | None = None
    status: ContactStatus | None = None


class ContactOut(BaseModel):
    id: UUID
    full_name: str
    email: str | None
    phone: str | None
    date_of_birth: date | None
    address: str | None
    status: str
    caseload_type: str | None = None
    backup_contact_name: str | None = None
    backup_contact_phone: str | None = None
    backup_contact_relationship: str | None = None
    presenting_concerns: str | None = None
    referred_to_id: UUID | None = None
    assessment_recommendations_provided: bool = False
    clinician_recommendations: str | None = None
    source_lead_id: UUID | None
    created_by: UUID | None
    created_at: datetime
    updated_at: datetime

    @computed_field
    @property
    def age(self) -> int | None:
        """Derived from date_of_birth so it can never go stale."""
        if not self.date_of_birth:
            return None
        today = date.today()
        dob = self.date_of_birth
        return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


class AssignmentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contact_id: UUID
    therapist_id: UUID
    reason: _text(1000) | None = None


class AssignmentOut(BaseModel):
    id: UUID
    contact_id: UUID
    therapist_id: UUID
    assigned_by: UUID | None
    assignment_start: datetime
    assignment_end: datetime | None
    status: str
    reason: str | None


class TherapistOut(BaseModel):
    id: str
    email: str | None
    name: str | None
    phone: str | None
    role: str | None = None
    active_clients: int
