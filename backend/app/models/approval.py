"""Phase 4 approval workflows, steps, immutable decisions/events, and notifications."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.types import ExactDecimal, UTCDateTime, utc_now
from app.models.base import Base


class ApprovalWorkflowStatus(StrEnum):
    ACTIVE = "ACTIVE"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    REVISION_REQUESTED = "REVISION_REQUESTED"
    CANCELLED = "CANCELLED"


class BudgetReservationStatus(StrEnum):
    NONE = "NONE"
    COMMITTED = "COMMITTED"
    RELEASED = "RELEASED"


class ApprovalStepStatus(StrEnum):
    WAITING = "WAITING"
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    REVISION_REQUESTED = "REVISION_REQUESTED"
    INVALIDATED = "INVALIDATED"
    CANCELLED = "CANCELLED"


class ApprovalDecisionType(StrEnum):
    APPROVE = "APPROVE"
    REJECT = "REJECT"
    REQUEST_REVISION = "REQUEST_REVISION"


class ApprovalWorkflow(Base):
    """Per-submission approval cycle with monotonic request version & budget reservation."""

    __tablename__ = "approval_workflows"
    __table_args__ = (
        UniqueConstraint("request_id", "cycle_no", name="uq_approval_workflows_req_cycle"),
        CheckConstraint("cycle_no >= 1", name="ck_approval_workflows_cycle_pos"),
        CheckConstraint(
            "current_step_order >= 1", name="ck_approval_workflows_step_order_pos"
        ),
        CheckConstraint("total_steps >= 1", name="ck_approval_workflows_total_steps_pos"),
        CheckConstraint(
            "current_request_version >= request_version_at_submit",
            name="ck_approval_workflows_version_monotonic",
        ),
        CheckConstraint(
            "status IN ('ACTIVE', 'APPROVED', 'REJECTED', 'REVISION_REQUESTED', 'CANCELLED')",
            name="ck_approval_workflows_valid_status",
        ),
        CheckConstraint(
            "reservation_status IN ('NONE', 'COMMITTED', 'RELEASED')",
            name="ck_approval_workflows_valid_reservation_status",
        ),
        Index(
            "uq_approval_workflows_single_active",
            "request_id",
            unique=True,
            sqlite_where=text("status = 'ACTIVE'"),
            postgresql_where=text("status = 'ACTIVE'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    request_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("purchase_requests.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    cycle_no: Mapped[int] = mapped_column(Integer, nullable=False)
    evaluation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("rule_evaluations.id", ondelete="RESTRICT"),
        nullable=False,
    )
    # Immutable submit version (snapshot anchor) vs live lockstep version across active decisions
    request_version_at_submit: Mapped[int] = mapped_column(Integer, nullable=False)
    current_request_version: Mapped[int] = mapped_column(Integer, nullable=False)
    documents_digest_at_submit: Mapped[str] = mapped_column(String(64), nullable=False)

    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=ApprovalWorkflowStatus.ACTIVE.value, index=True
    )
    current_step_order: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    total_steps: Mapped[int] = mapped_column(Integer, nullable=False)
    chain_snapshot_json: Mapped[str] = mapped_column(Text, nullable=False)

    reserved_budget_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("department_budgets.id", ondelete="RESTRICT"),
        nullable=True,
    )
    reserved_amount: Mapped[Decimal | None] = mapped_column(
        ExactDecimal(14, 2), nullable=True
    )
    reservation_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=BudgetReservationStatus.NONE.value
    )
    reserved_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    released_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    release_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    release_idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    release_payload_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    started_by: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    started_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    steps: Mapped[list[ApprovalStep]] = relationship(
        "ApprovalStep",
        back_populates="workflow",
        order_by="ApprovalStep.step_order",
        lazy="selectin",
    )
    decisions: Mapped[list[ApprovalDecision]] = relationship(
        "ApprovalDecision",
        back_populates="workflow",
        order_by="ApprovalDecision.decided_at",
        lazy="selectin",
    )


class ApprovalStep(Base):
    """Sequential approval task step inside an ApprovalWorkflow."""

    __tablename__ = "approval_steps"
    __table_args__ = (
        UniqueConstraint("workflow_id", "step_order", name="uq_approval_steps_workflow_order"),
        CheckConstraint("step_order >= 1", name="ck_approval_steps_order_pos"),
        CheckConstraint(
            "required_role IN ('department_manager', 'procurement_officer', 'finance_officer')",
            name="ck_approval_steps_valid_role",
        ),
        CheckConstraint(
            "status IN ('WAITING', 'PENDING', 'APPROVED', 'REJECTED', "
            "'REVISION_REQUESTED', 'INVALIDATED', 'CANCELLED')",
            name="ck_approval_steps_valid_status",
        ),
        Index(
            "uq_approval_steps_single_pending",
            "workflow_id",
            unique=True,
            sqlite_where=text("status = 'PENDING'"),
            postgresql_where=text("status = 'PENDING'"),
        ),
        Index(
            "ix_approval_steps_inbox",
            "status",
            "required_role",
            "target_department_id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    workflow_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("approval_workflows.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    request_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("purchase_requests.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    step_order: Mapped[int] = mapped_column(Integer, nullable=False)
    required_role: Mapped[str] = mapped_column(String(32), nullable=False)
    target_department_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    is_final_step: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    activated_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )

    workflow: Mapped[ApprovalWorkflow] = relationship(
        "ApprovalWorkflow", back_populates="steps"
    )


class ApprovalDecision(Base):
    """Immutable human decision record enforcing cross-step SoD and idempotency."""

    __tablename__ = "approval_decisions"
    __table_args__ = (
        UniqueConstraint("step_id", name="uq_approval_decisions_step_id"),
        UniqueConstraint("workflow_id", "decided_by", name="uq_approval_decisions_workflow_actor"),
        CheckConstraint(
            "actor_role_at_decision IN "
            "('department_manager', 'procurement_officer', 'finance_officer')",
            name="ck_approval_decisions_valid_role",
        ),
        CheckConstraint(
            "decision IN ('APPROVE', 'REJECT', 'REQUEST_REVISION')",
            name="ck_approval_decisions_valid_decision",
        ),
        Index(
            "uq_approval_decisions_step_idem",
            "step_id",
            "idempotency_key",
            unique=True,
            sqlite_where=text("idempotency_key IS NOT NULL"),
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    workflow_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("approval_workflows.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    step_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("approval_steps.id", ondelete="RESTRICT"),
        nullable=False,
    )
    request_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("purchase_requests.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    evaluation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("rule_evaluations.id", ondelete="RESTRICT"),
        nullable=False,
    )
    decided_by: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    actor_role_at_decision: Mapped[str] = mapped_column(String(32), nullable=False)
    decision: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    # Pre-decision PurchaseRequest.version verified & reviewed by the human approver
    request_version: Mapped[int] = mapped_column(Integer, nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    budget_reserved_amount: Mapped[Decimal | None] = mapped_column(
        ExactDecimal(14, 2), nullable=True
    )
    decided_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )

    workflow: Mapped[ApprovalWorkflow] = relationship(
        "ApprovalWorkflow", back_populates="decisions"
    )


class ApprovalEvent(Base):
    """Append-only chronological workflow & status transition event log."""

    __tablename__ = "approval_events"
    __table_args__ = (
        Index("ix_approval_events_request_created", "request_id", "created_at"),
        Index(
            "uq_approval_events_req_type_idem",
            "request_id",
            "event_type",
            "idempotency_key",
            unique=True,
            sqlite_where=text("idempotency_key IS NOT NULL"),
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    request_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("purchase_requests.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    workflow_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("approval_workflows.id", ondelete="RESTRICT"),
        nullable=True,
    )
    step_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("approval_steps.id", ondelete="RESTRICT"),
        nullable=True,
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    from_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    to_status: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    actor_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    audit_log_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("audit_logs.id", ondelete="RESTRICT"),
        nullable=True,
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payload_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    metadata_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )


class NotificationSourceDomain(StrEnum):
    """Source domain discriminator for shared in-app notifications."""

    PROCUREMENT_APPROVAL = "PROCUREMENT_APPROVAL"
    OPERATIONAL_TASK = "OPERATIONAL_TASK"
    HR_LEAVE = "HR_LEAVE"


class Notification(Base):
    """Transaction-safe in-app notification row without external mail/broker dependencies."""

    __tablename__ = "notifications"
    __table_args__ = (
        CheckConstraint(
            "source_domain IN ('PROCUREMENT_APPROVAL', 'OPERATIONAL_TASK', 'HR_LEAVE')",
            name="ck_notifications_valid_domain",
        ),
        CheckConstraint(
            "(request_id IS NOT NULL AND event_id IS NOT NULL) OR "
            "(task_id IS NOT NULL AND task_event_id IS NOT NULL)",
            name="ck_notifications_anchor",
        ),
        Index(
            "ix_notifications_recipient_unread",
            "recipient_user_id",
            "is_read",
            "created_at",
        ),
        Index(
            "ix_notifications_task_id",
            "task_id",
        ),
        Index(
            "uq_notifications_recipient_dedup",
            "recipient_user_id",
            "dedup_key",
            unique=True,
            sqlite_where=text("dedup_key IS NOT NULL"),
            postgresql_where=text("dedup_key IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    recipient_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    source_domain: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=NotificationSourceDomain.PROCUREMENT_APPROVAL.value,
        server_default=NotificationSourceDomain.PROCUREMENT_APPROVAL.value,
    )
    request_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("purchase_requests.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    event_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("approval_events.id", ondelete="RESTRICT"),
        nullable=True,
    )
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "operational_tasks.id",
            name="fk_notifications_task_id",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    task_event_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "operational_task_events.id",
            name="fk_notifications_task_event_id",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    dedup_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    notification_type: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body_safe: Mapped[str] = mapped_column(Text, nullable=False)
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    read_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )
