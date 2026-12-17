from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.crm.schemas import Phone, _text


class _ProfileFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preferred_name: _text(100) | None = None
    personal_phone: Phone | None = None
    work_phone: Phone | None = None
    emergency_contact_name: _text(200) | None = None
    emergency_contact_phone: Phone | None = None
    emergency_contact_relationship: _text(100) | None = None
    specialty: _text(200) | None = None
    qualification: _text(200) | None = None
    license_number: _text(100) | None = None
    years_of_experience: Annotated[int, Field(ge=0, le=80)] | None = None
    languages: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]] | None = Field(default=None, max_length=20)


class StaffSelfUpdate(_ProfileFields):
    """What a staff member may edit about themselves. Supervisor and admin notes are admin-only."""


class StaffUpdate(_ProfileFields):
    supervisor_id: UUID | None = None
    notes: _text(5000) | None = None


class StaffMetrics(BaseModel):
    active_clients: int = 0
    referrals_received: int = 0


class StaffOut(BaseModel):
    id: str
    email: str | None
    name: str | None
    role: str
    deactivated: bool
    preferred_name: str | None = None
    personal_phone: str | None = None
    work_phone: str | None = None
    emergency_contact_name: str | None = None
    emergency_contact_phone: str | None = None
    emergency_contact_relationship: str | None = None
    specialty: str | None = None
    qualification: str | None = None
    license_number: str | None = None
    years_of_experience: int | None = None
    languages: list[str] = []
    supervisor_id: UUID | None = None
    notes: str | None = None
    updated_at: datetime | None = None
    metrics: StaffMetrics = StaffMetrics()
