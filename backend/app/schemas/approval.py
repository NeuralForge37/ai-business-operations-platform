"""Strict Pydantic v2 schemas for Phase 4 approvals, decisions, and notifications."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.models.approval import (
    ApprovalDecisionType,
    ApprovalStepStatus,
    ApprovalWorkflowStatus,
    BudgetReservationStatus,
    NotificationSourceDomain,
)
from app.models.procurement import CurrencyCode, PurchaseRequestStatus, RiskLevel
from app.schemas.common import StrictRequestModel


class PurchaseRequestSubmitRequest(StrictRequestModel):
    expected_version: int = Field(ge=1)


class ApprovalDecisionCreateRequest(StrictRequestModel):
    decision: ApprovalDecisionType
    reason: str = Field(min_length=5, max_length=1000)
    expected_request_version: int = Field(ge=1)


class ApprovedCancelRequest(StrictRequestModel):
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=5, max_length=300)


class ApprovalStepRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workflow_id: uuid.UUID
    request_id: uuid.UUID
    step_order: int
    required_role: str
    target_department_id: uuid.UUID
    status: ApprovalStepStatus
    is_final_step: bool
    activated_at: datetime | None
    decided_at: datetime | None
    created_at: datetime


class ApprovalDecisionRead(BaseModel):
    id: uuid.UUID
    step_id: uuid.UUID
    evaluation_id: uuid.UUID
    decided_by: uuid.UUID
    actor_role_at_decision: str
    decision: ApprovalDecisionType
    reason: str | None
    summary_only: bool = False
    request_version: int
    budget_reserved_amount: Decimal | None
    decided_at: datetime


class ApprovalWorkflowRead(BaseModel):
    id: uuid.UUID
    request_id: uuid.UUID
    cycle_no: int
    evaluation_id: uuid.UUID
    request_version_at_submit: int
    current_request_version: int
    documents_digest_at_submit: str
    status: ApprovalWorkflowStatus
    current_step_order: int
    total_steps: int
    chain_snapshot: dict[str, Any]
    reserved_budget_id: uuid.UUID | None
    reserved_amount: Decimal | None
    reservation_status: BudgetReservationStatus
    reserved_at: datetime | None
    released_at: datetime | None
    release_reason: str | None
    started_by: uuid.UUID
    started_at: datetime
    completed_at: datetime | None
    steps: list[ApprovalStepRead]
    decisions: list[ApprovalDecisionRead]


class SubmitRequestResponse(BaseModel):
    request_id: uuid.UUID
    request_number: str
    status: PurchaseRequestStatus
    version: int
    workflow: ApprovalWorkflowRead


class ApprovalDecisionActionResponse(BaseModel):
    request_id: uuid.UUID
    request_number: str
    request_status: PurchaseRequestStatus
    previous_request_version: int
    new_request_version: int
    workflow_id: uuid.UUID
    workflow_status: ApprovalWorkflowStatus
    workflow_current_request_version: int
    reservation_status: BudgetReservationStatus
    reserved_amount: Decimal | None
    decision: ApprovalDecisionRead


class PendingApprovalItemRead(BaseModel):
    step_id: uuid.UUID
    workflow_id: uuid.UUID
    cycle_no: int
    step_order: int
    total_steps: int
    required_role: str
    is_final_step: bool
    activated_at: datetime | None
    request_id: uuid.UUID
    request_number: str
    title: str
    category: str
    currency: CurrencyCode
    declared_amount: Decimal
    base_currency_amount: Decimal | None
    department_id: uuid.UUID
    requester_id: uuid.UUID
    risk_level: RiskLevel | None
    risk_score: int | None
    current_request_version: int


class ApprovalEventRead(BaseModel):
    id: uuid.UUID
    request_id: uuid.UUID
    workflow_id: uuid.UUID | None
    step_id: uuid.UUID | None
    event_type: str
    from_status: str | None
    to_status: str
    actor_id: uuid.UUID | None
    actor_role: str | None
    audit_log_id: uuid.UUID | None
    metadata: dict[str, Any]
    created_at: datetime


class RequestApprovalHistoryRead(BaseModel):
    request_id: uuid.UUID
    request_number: str
    status: PurchaseRequestStatus
    version: int
    workflows: list[ApprovalWorkflowRead]
    events: list[ApprovalEventRead]


class NotificationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    recipient_user_id: uuid.UUID
    source_domain: NotificationSourceDomain = NotificationSourceDomain.PROCUREMENT_APPROVAL
    request_id: uuid.UUID | None = None
    event_id: uuid.UUID | None = None
    task_id: uuid.UUID | None = None
    task_event_id: uuid.UUID | None = None
    notification_type: str
    title: str
    body_safe: str
    is_read: bool
    read_at: datetime | None
    created_at: datetime
