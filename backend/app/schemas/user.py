"""User management schemas (never exposing password hashes)."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.models.user import Role
from app.schemas.common import StrictRequestModel


class UserCreate(StrictRequestModel):
    email: EmailStr
    full_name: str = Field(min_length=2, max_length=150)
    password: str = Field(min_length=1, max_length=256)
    role: Role
    department_id: uuid.UUID


class UserRoleUpdate(StrictRequestModel):
    role: Role
    reason: str = Field(min_length=5, max_length=300)


class UserDeactivateRequest(StrictRequestModel):
    reason: str = Field(min_length=5, max_length=300)


class UserRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: EmailStr
    full_name: str
    role: Role
    department_id: uuid.UUID
    is_active: bool
    token_version: int
    last_login_at: datetime | None
    created_at: datetime
    updated_at: datetime
