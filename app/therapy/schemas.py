from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.crm.schemas import _text

Minutes = Annotated[int, Field(ge=1, le=480)]
RecordStatus = Literal["scheduled", "completed", "cancelled", "no_show"]
SessionStatus = Literal["scheduled", "in_progress", "completed", "cancelled", "no_show"]


class _Create(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contact_id: UUID
    therapist_id: UUID | None = None  # therapists record for themselves; the admin must name one
    appointment_id: UUID | None = None
    case_id: UUID | None = None  # the client journey this record belongs to


class _Update(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- consultations -----------------------------------------------------------------------------


class ConsultationFields(BaseModel):
    duration_minutes: Minutes | None = None
    consultation_type: _text(100) | None = None
    notes: _text(20000) | None = None
    outcome: _text(5000) | None = None
    follow_up_recommendation: _text(5000) | None = None


class ConsultationCreate(_Create, ConsultationFields):
    consultation_date: AwareDatetime
    status: RecordStatus = "scheduled"
    # Only a consultation recorded as already completed can carry a recommendation.
    recommended_next: Literal["assessment", "therapy", "none"] | None = None

    @model_validator(mode="after")
    def check(self):
        if self.recommended_next and self.status != "completed":
            raise ValueError("recommended_next needs status 'completed'")
        return self


class ConsultationUpdate(_Update, ConsultationFields):
    # The therapist's structured next step; only a completed consultation can carry one.
    recommended_next: Literal["assessment", "therapy", "none"] | None = None
    consultation_date: AwareDatetime | None = None
    status: RecordStatus | None = None


class ConsultationOut(ConsultationFields):
    id: UUID
    contact_id: UUID
    therapist_id: UUID
    appointment_id: UUID | None
    case_id: UUID | None = None
    recommended_next: str | None = None
    recommendation_status: str = "pending"
    confirmed_at: datetime | None = None
    consultation_date: datetime
    status: str
    created_at: datetime
    updated_at: datetime


# --- assessments -------------------------------------------------------------------------------


# An assessment is only a booked session: when, who handles it, and whether it is done. No clinical content is
# collected. The handler is `therapist_id` (any clinician or the admin); the invoice is billed to the consultant.


class AssessmentCreate(_Create):
    assessment_date: AwareDatetime
    status: RecordStatus = "scheduled"


class AssessmentUpdate(_Update):
    assessment_date: AwareDatetime | None = None
    status: RecordStatus | None = None


class AssessmentOut(BaseModel):
    id: UUID
    contact_id: UUID
    therapist_id: UUID  # the assessment handler
    appointment_id: UUID | None
    case_id: UUID | None = None
    stage: int | None = None  # 1..n numbered assessments, then the review and report discussion
    is_review: bool = False
    plan_count: int | None = None  # numbered assessments planned on the case (the review is one more)
    assessment_date: datetime
    status: str
    created_at: datetime
    updated_at: datetime


# --- sessions ----------------------------------------------------------------------------------


class SessionFields(BaseModel):
    session_type: _text(100) | None = None
    progress: _text(5000) | None = None
    recommendations: _text(5000) | None = None
    next_session_date: date | None = None
    attended: bool | None = None


class SessionCreate(_Create, SessionFields):
    # Set when this therapy follows a consultation; makes it 'post_consultation' (otherwise 'direct').
    source_consultation_id: UUID | None = None
    start_at: AwareDatetime
    end_at: AwareDatetime
    status: Literal["scheduled"] = "scheduled"

    @model_validator(mode="after")
    def check(self):
        if self.end_at <= self.start_at:
            raise ValueError("end_at must be after start_at")
        return self


class SessionUpdate(_Update, SessionFields):
    start_at: AwareDatetime | None = None
    end_at: AwareDatetime | None = None
    status: SessionStatus | None = None


class SessionOut(SessionFields):
    id: UUID
    contact_id: UUID
    therapist_id: UUID
    appointment_id: UUID | None
    case_id: UUID | None = None
    therapy_type: str = "direct"
    source_consultation_id: UUID | None = None
    start_at: datetime
    end_at: datetime
    status: str
    created_at: datetime
    updated_at: datetime


# --- session notes -----------------------------------------------------------------------------


class NoteFields(BaseModel):
    observations: _text(10000) | None = None
    activities_performed: _text(10000) | None = None
    progress: _text(10000) | None = None
    recommendations: _text(10000) | None = None
    follow_up_required: bool | None = None
    # Visible only to the author and the admin.
    private_notes: _text(10000) | None = None


class NoteCreate(NoteFields):
    model_config = ConfigDict(extra="forbid")

    summary: _text(10000)


class NoteUpdate(NoteFields):
    model_config = ConfigDict(extra="forbid")

    summary: _text(10000) | None = None


class NoteOut(NoteFields):
    id: UUID
    note_group: UUID
    revision: int
    session_id: UUID
    author_id: UUID
    summary: str
    follow_up_required: bool = False
    created_at: datetime
