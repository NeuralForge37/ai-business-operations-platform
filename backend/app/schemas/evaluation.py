"""Pydantic v2 schemas for deterministic rule evaluation snapshots and findings."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from app.models.evaluation import FindingDataSource, FindingSeverity
from app.models.procurement import RiskLevel
from app.schemas.common import StrictRequestModel


class EvaluateRequestPayload(StrictRequestModel):
    expected_version: int | None = Field(default=None, ge=1)


class ValidationFindingRead(BaseModel):
    id: uuid.UUID
    rule_code: str
    passed: bool
    severity: FindingSeverity
    data_source: FindingDataSource
    title: str
    detail: str
    policy_ref: str
    field_path: str | None
    evidence: dict[str, Any]
    created_at: datetime


class RuleEvaluationRead(BaseModel):
    id: uuid.UUID
    request_id: uuid.UUID
    triggered_by: uuid.UUID
    request_version: int
    documents_digest: str
    has_blocking_findings: bool
    risk_score: int
    risk_level: RiskLevel
    recommended_approval_chain: list[str]
    evaluated_at: datetime
    findings: list[ValidationFindingRead]
