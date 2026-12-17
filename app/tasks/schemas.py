from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StringConstraints

from app.crm.schemas import _text

Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Priority = Literal["low", "normal", "high"]
TaskStatus = Literal["todo", "in_progress", "done", "cancelled"]


class TaskCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Title
    description: _text(5000) | None = None
    due_date: date
    priority: Priority = "normal"
    assignee_id: UUID | None = None  # omitted = yourself; only the admin may assign someone else
    contact_id: UUID | None = None   # optional link to a client


class TaskUpdate(BaseModel):
    """The person a task is assigned to (unless they also created it) may change only its status."""

    model_config = ConfigDict(extra="forbid")

    title: Title | None = None
    description: _text(5000) | None = None
    due_date: date | None = None
    priority: Priority | None = None
    status: TaskStatus | None = None
    assignee_id: UUID | None = None
    contact_id: UUID | None = None


class TaskOut(BaseModel):
    id: UUID
    title: str
    description: str | None = None
    due_date: date
    priority: str
    status: str
    assignee_id: UUID
    assignee_name: str | None = None
    created_by: UUID
    created_by_name: str | None = None
    contact_id: UUID | None = None
    contact_name: str | None = None
    completed_at: datetime | None = None
    overdue: bool = False
    created_at: datetime
    updated_at: datetime
