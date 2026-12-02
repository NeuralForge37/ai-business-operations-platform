"""Strict Pydantic v2 schemas for central operational tasks and task events."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.types import ensure_utc
from app.models.task import (
    TaskEventType,
    TaskPriority,
    TaskResolutionCode,
    TaskSourceDomain,
    TaskStatus,
    TaskType,
)
from app.models.user import Role


def _validate_non_admin_role(value: Role | None) -> Role | None:
    if value == Role.SYSTEM_ADMIN:
        raise ValueError("system_admin cannot be assigned to operational tasks.")
    return value


def _validate_optional_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("due_at must include timezone information (UTC).")
    return ensure_utc(value)


class OperationalTaskCreateRequest(BaseModel):
    """Input payload for creating a standalone OPERATIONAL_TASK."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=3, max_length=200)
    description: str = Field(default="", max_length=4000)
    priority: TaskPriority = TaskPriority.NORMAL
    assigned_department_id: uuid.UUID
    assigned_user_id: uuid.UUID | None = None
    assigned_role: Role | None = None
    due_at: datetime | None = None

    @field_validator("title")
    @classmethod
    def _strip_title(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 3:
            raise ValueError("Task title must be at least 3 non-whitespace characters.")
        return cleaned

    @field_validator("assigned_role")
    @classmethod
    def _check_role(cls, value: Role | None) -> Role | None:
        return _validate_non_admin_role(value)

    @field_validator("due_at")
    @classmethod
    def _check_due_at(cls, value: datetime | None) -> datetime | None:
        return _validate_optional_utc(value)


class OperationalTaskStatusUpdateRequest(BaseModel):
    """Input payload for updating status on a standalone OPERATIONAL_TASK."""

    model_config = ConfigDict(extra="forbid")

    status: TaskStatus
    expected_version: int = Field(ge=1)
    note: str | None = Field(default=None, max_length=1000)


class OperationalTaskAssignRequest(BaseModel):
    """Input payload for assigning or reassigning a task within its current department."""

    model_config = ConfigDict(extra="forbid")

    assigned_user_id: uuid.UUID | None = None
    assigned_role: Role | None = None
    expected_version: int = Field(ge=1)
    note: str | None = Field(default=None, max_length=1000)

    @field_validator("assigned_role")
    @classmethod
    def _check_role(cls, value: Role | None) -> Role | None:
        return _validate_non_admin_role(value)


class OperationalTaskHandoffRequest(BaseModel):
    """Input payload for handing off a standalone task across departments."""

    model_config = ConfigDict(extra="forbid")

    target_department_id: uuid.UUID
    assigned_user_id: uuid.UUID | None = None
    assigned_role: Role | None = None
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=3, max_length=1000)

    @field_validator("reason")
    @classmethod
    def _strip_reason(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 3:
            raise ValueError("Handoff reason must be at least 3 non-whitespace characters.")
        return cleaned

    @field_validator("assigned_role")
    @classmethod
    def _check_role(cls, value: Role | None) -> Role | None:
        return _validate_non_admin_role(value)


class OperationalTaskAssignmentUpdateRequest(BaseModel):
    """Unified strict REST payload for intra-department assignment or cross-department handoff."""

    model_config = ConfigDict(extra="forbid")

    target_department_id: uuid.UUID | None = None
    assigned_user_id: uuid.UUID | None = None
    assigned_role: Role | None = None
    expected_version: int = Field(ge=1)
    reason: str | None = Field(default=None, max_length=1000)
    note: str | None = Field(default=None, max_length=1000)

    @field_validator("assigned_role")
    @classmethod
    def _check_role(cls, value: Role | None) -> Role | None:
        return _validate_non_admin_role(value)

    @model_validator(mode="after")
    def _validate_handoff_reason(self) -> OperationalTaskAssignmentUpdateRequest:
        if self.target_department_id is not None:
            effective = (self.reason or self.note or "").strip()
            if len(effective) < 3:
                raise ValueError(
                    "Cross-department handoff requires a reason of at least 3 characters."
                )
            self.reason = effective
        return self


class OperationalTaskRead(BaseModel):
    """Read projection of an operational task with dynamically computed overdue state."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    task_type: TaskType
    source_domain: TaskSourceDomain
    source_entity_type: str | None
    source_entity_id: uuid.UUID | None
    approval_step_id: uuid.UUID | None
    purchase_request_id: uuid.UUID | None
    leave_request_id: uuid.UUID | None = None
    title: str
    description: str
    status: TaskStatus
    resolution_code: TaskResolutionCode | None
    priority: TaskPriority
    origin_department_id: uuid.UUID
    assigned_department_id: uuid.UUID
    assigned_user_id: uuid.UUID | None
    assigned_role: str | None
    created_by_user_id: uuid.UUID
    completed_by_user_id: uuid.UUID | None
    due_at: datetime | None
    completed_at: datetime | None
    version: int
    is_overdue: bool
    is_system_managed: bool
    created_at: datetime
    updated_at: datetime


class OperationalTaskEventRead(BaseModel):
    """Read projection of an immutable operational task event."""

    id: uuid.UUID
    task_id: uuid.UUID
    event_type: TaskEventType
    from_status: TaskStatus | None
    to_status: TaskStatus
    from_department_id: uuid.UUID | None
    to_department_id: uuid.UUID | None
    from_user_id: uuid.UUID | None
    to_user_id: uuid.UUID | None
    actor_id: uuid.UUID | None
    actor_role: str | None
    audit_log_id: uuid.UUID
    source_approval_event_id: uuid.UUID | None
    note_safe: str | None
    metadata: dict[str, Any]
    created_at: datetime
