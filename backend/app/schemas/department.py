"""Department schemas."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import StrictRequestModel


class DepartmentCreate(StrictRequestModel):
    code: str = Field(min_length=2, max_length=32, pattern=r"^[A-Za-z0-9_-]+$")
    name: str = Field(min_length=2, max_length=120)
    cost_center: str = Field(min_length=2, max_length=32)


class DepartmentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    cost_center: str
    is_active: bool
    created_at: datetime
    updated_at: datetime
