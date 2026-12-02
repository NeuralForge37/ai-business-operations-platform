"""Strict Pydantic schemas for the Phase 5 AI analysis job queue and worker lifecycle."""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.ai import AIJobStatus, AIJobType
from app.schemas.common import StrictRequestModel
from app.services.audit_service import validate_idempotency_key

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _clean_optional_text(value: str | None, *, field_name: str) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be empty when provided.")
    return cleaned


class AIJobEnqueueRequest(StrictRequestModel):
    """Strict input contract to enqueue an advisory AI document analysis or request summary job."""

    job_type: AIJobType
    request_id: uuid.UUID
    document_id: uuid.UUID | None = None
    provider_name: str | None = Field(default=None, min_length=1, max_length=64)
    model_name: str | None = Field(default=None, min_length=1, max_length=128)
    prompt_version: str = Field(default="v1", min_length=1, max_length=32)
    rule_evaluation_id_at_enqueue: uuid.UUID | None = None
    analyses_digest_at_enqueue: str | None = Field(
        default=None, min_length=64, max_length=64
    )
    max_attempts: int | None = Field(default=None, ge=1, le=10)
    idempotency_key: str | None = Field(default=None, max_length=64)

    @field_validator("provider_name")
    @classmethod
    def validate_provider_name(cls, value: str | None) -> str | None:
        return _clean_optional_text(value, field_name="provider_name")

    @field_validator("model_name")
    @classmethod
    def validate_model_name(cls, value: str | None) -> str | None:
        return _clean_optional_text(value, field_name="model_name")

    @field_validator("prompt_version")
    @classmethod
    def validate_prompt_version(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("prompt_version must not be empty.")
        return cleaned

    @field_validator("analyses_digest_at_enqueue")
    @classmethod
    def validate_analyses_digest(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not _SHA256_HEX_RE.fullmatch(cleaned):
            raise ValueError("analyses_digest_at_enqueue must be a 64-char SHA-256 hex digest.")
        return cleaned.lower()

    @field_validator("idempotency_key")
    @classmethod
    def validate_optional_idempotency_key(cls, value: str | None) -> str | None:
        return validate_idempotency_key(value)

    @model_validator(mode="after")
    def validate_target_by_type(self) -> AIJobEnqueueRequest:
        if self.job_type == AIJobType.DOCUMENT_ANALYSIS and self.document_id is None:
            raise ValueError("DOCUMENT_ANALYSIS jobs require document_id.")
        if self.job_type == AIJobType.REQUEST_SUMMARY and self.document_id is not None:
            raise ValueError("REQUEST_SUMMARY jobs must not specify document_id.")
        return self


class AIJobCancelRequest(StrictRequestModel):
    """Strict input contract to atomically cancel a queued or running AI analysis job."""

    reason: str | None = Field(default=None, max_length=500)


class AIJobRead(BaseModel):
    """Serialized state snapshot of an AI analysis job row."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    job_type: AIJobType
    request_id: uuid.UUID
    document_id: uuid.UUID | None
    document_sha256: str | None
    document_metadata_version: int | None
    request_version_at_enqueue: int
    documents_digest_at_enqueue: str
    rule_evaluation_id_at_enqueue: uuid.UUID | None
    analyses_digest_at_enqueue: str | None
    status: AIJobStatus
    provider_name: str
    model_name: str
    prompt_version: str
    attempt_count: int
    max_attempts: int
    next_retry_at: datetime | None
    idempotency_key: str | None
    payload_hash: str | None
    cancel_requested: bool
    error_code: str | None
    error_detail_safe: str | None
    requested_by: uuid.UUID
    worker_lease_owner: str | None
    lease_generation: int
    lease_expires_at: datetime | None
    deadline_at: datetime | None
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime
    updated_at: datetime


class AIJobEnqueueResult(BaseModel):
    """Result envelope distinguishing newly queued jobs from idempotent/active deduplication."""

    job: AIJobRead
    created: bool
    deduplicated_by: Literal["NONE", "IDEMPOTENCY_KEY", "ACTIVE_JOB"] = "NONE"


class AIJobHeartbeatResult(BaseModel):
    """Confirmed fenced heartbeat response returned to an active worker."""

    job_id: uuid.UUID
    worker_lease_owner: str
    lease_generation: int
    status: AIJobStatus
    lease_expires_at: datetime
    deadline_at: datetime


class AIAnalysisTriggerRequest(StrictRequestModel):
    """Strict API input payload to trigger an AI document analysis or summary job."""

    prompt_version: str = Field(default="v1", min_length=1, max_length=32)
    max_attempts: int | None = Field(default=None, ge=1, le=10)

    @field_validator("prompt_version")
    @classmethod
    def validate_prompt_version(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("prompt_version must not be empty.")
        return cleaned


class AIJobPublicRead(BaseModel):
    """External API view of an AI job, omitting internal worker lease/hash fields."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    job_type: AIJobType
    request_id: uuid.UUID
    document_id: uuid.UUID | None
    status: AIJobStatus
    provider_name: str
    model_name: str
    prompt_version: str
    attempt_count: int
    max_attempts: int
    next_retry_at: datetime | None
    cancel_requested: bool
    error_code: str | None
    error_detail_safe: str | None
    requested_by: uuid.UUID
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_job_read(cls, job: AIJobRead) -> AIJobPublicRead:
        """Project an internal `AIJobRead` snapshot into the redacted API representation."""
        return cls(
            id=job.id,
            job_type=job.job_type,
            request_id=job.request_id,
            document_id=job.document_id,
            status=job.status,
            provider_name=job.provider_name,
            model_name=job.model_name,
            prompt_version=job.prompt_version,
            attempt_count=job.attempt_count,
            max_attempts=job.max_attempts,
            next_retry_at=job.next_retry_at,
            cancel_requested=job.cancel_requested,
            error_code=job.error_code,
            error_detail_safe=job.error_detail_safe,
            requested_by=job.requested_by,
            started_at=job.started_at,
            completed_at=job.completed_at,
            created_at=job.created_at,
            updated_at=job.updated_at,
        )


class AIJobEnqueuePublicResponse(BaseModel):
    """Public enqueue response envelope omitting internal worker fencing metadata."""

    job: AIJobPublicRead
    created: bool
    deduplicated_by: Literal["NONE", "IDEMPOTENCY_KEY", "ACTIVE_JOB"] = "NONE"

    @classmethod
    def from_enqueue_result(cls, result: AIJobEnqueueResult) -> AIJobEnqueuePublicResponse:
        return cls(
            job=AIJobPublicRead.from_job_read(result.job),
            created=result.created,
            deduplicated_by=result.deduplicated_by,
        )


class AIJobReapSummary(BaseModel):
    """Summary of expired leases and hard-deadline timeouts handled by one reaper pass."""

    reaper_id: str
    scanned_count: int
    requeued_ids: list[uuid.UUID]
    failed_ids: list[uuid.UUID]
    timed_out_ids: list[uuid.UUID]
