"""Audit log query and cryptographic integrity verification schemas."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel

from app.models.audit import AuditEventCategory


class AuditLogRead(BaseModel):
    id: uuid.UUID
    sequence_no: int
    event_category: AuditEventCategory
    event_type: str
    actor_type: str
    actor_id: uuid.UUID | None
    actor_role: str | None
    entity_type: str
    entity_id: str
    correlation_id: str
    ip_address: str | None = None
    payload: dict[str, Any]
    prev_hash: str
    entry_hash: str
    created_at: datetime


class AuditLogListResponse(BaseModel):
    items: list[AuditLogRead]
    total: int
    limit: int
    offset: int


class AuditVerifyResponse(BaseModel):
    valid: bool
    checked_count: int
    last_sequence_no: int
    first_broken_sequence: int | None
    reason: str | None
    verified_at: datetime
