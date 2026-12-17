from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.crm.schemas import _text

# Morning-noon-evening-night, e.g. "1-0-0-1" (three slots such as "1-0-1" are fine); half doses as "0.5".
Frequency = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[0-9]{1,2}(\.5)?(-[0-9]{1,2}(\.5)?){2,3}$")]
FoodTiming = Literal["before_food", "after_food", "with_food"]


class ItemIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    medicine_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    dosage: _text(100) | None = None
    frequency: Frequency
    duration_days: Annotated[int, Field(ge=1, le=365)]
    food_timing: FoodTiming | None = None
    instructions: _text(1000) | None = None


class ItemOut(ItemIn):
    model_config = ConfigDict(extra="ignore")  # rows also carry prescription_id

    id: UUID
    position: int


class PrescriptionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    notes: _text(5000) | None = None
    items: Annotated[list[ItemIn], Field(min_length=1, max_length=30)]


class PrescriptionUpdate(BaseModel):
    """Send `items` to replace the whole medicine list; `notes` alone leaves the list as it is."""

    model_config = ConfigDict(extra="forbid")

    notes: _text(5000) | None = None
    items: Annotated[list[ItemIn], Field(min_length=1, max_length=30)] | None = None


class PrescriptionOut(BaseModel):
    id: UUID
    consultation_id: UUID
    contact_id: UUID
    prescribed_by: UUID
    notes: str | None = None
    items: list[ItemOut]
    created_at: datetime
    updated_at: datetime
