"""Authentication request and response schemas."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, EmailStr, Field

from app.models.user import Role
from app.schemas.common import StrictRequestModel


class LoginRequest(StrictRequestModel):
    """Email + raw password login payload (password is never trimmed or mutated)."""

    email: EmailStr
    password: str = Field(min_length=1, max_length=256)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"  # noqa: S105
    expires_in: int
    user_id: uuid.UUID
    role: Role
    department_id: uuid.UUID


class UserMeResponse(BaseModel):
    id: uuid.UUID
    email: EmailStr
    full_name: str
    role: Role
    department_id: uuid.UUID
    is_active: bool


class LogoutResponse(BaseModel):
    status: str
    revoked_sessions: int
    timestamp: datetime
