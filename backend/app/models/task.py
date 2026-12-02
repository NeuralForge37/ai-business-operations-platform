"""Central operational tasks and immutable task event log ORM models (Phase 6 Step 1A)."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.types import UTCDateTime, utc_now
from app.models.base import Base, TimestampMixin


class TaskType(StrEnum):
    """Supported operational task categories."""

    PROCUREMENT_APPROVAL = "PROCUREMENT_APPROVAL"
    OPERATIONAL_TASK = "OPERATIONAL_TASK"
    LEAVE_APPROVAL = "LEAVE_APPROVAL"


class TaskSourceDomain(StrEnum):
    """Origin business domain for an operational task."""

    PROCUREMENT = "PROCUREMENT"
    OPERATIONS = "OPERATIONS"
    HR = "HR"


class TaskStatus(StrEnum):
    """Lifecycle state of an operational task."""

    OPEN = "OPEN"
    IN_PROGRESS = "IN_PROGRESS"
    BLOCKED = "BLOCKED"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"


ACTIVE_TASK_STATUSES: frozenset[str] = frozenset(
    {
        TaskStatus.OPEN.value,
        TaskStatus.IN_PROGRESS.value,
        TaskStatus.BLOCKED.value,
    }
)

TERMINAL_TASK_STATUSES: frozenset[str] = frozenset(
    {
        TaskStatus.COMPLETED.value,
        TaskStatus.CANCELLED.value,
    }
)


class TaskPriority(StrEnum):
    """Operational urgency classification."""

    LOW = "LOW"
    NORMAL = "NORMAL"
    HIGH = "HIGH"
    URGENT = "URGENT"


class TaskResolutionCode(StrEnum):
    """Normalized terminal outcome explaining how a task closed."""

    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    REVISION_REQUESTED = "REVISION_REQUESTED"
    CANCELLED_BY_REQUESTER = "CANCELLED_BY_REQUESTER"
    INVALIDATED = "INVALIDATED"
    MANUAL_COMPLETED = "MANUAL_COMPLETED"
    MANUAL_CANCELLED = "MANUAL_CANCELLED"


class TaskEventType(StrEnum):
    """Append-only event types recorded on operational_task_events."""

    TASK_CREATED = "TASK_CREATED"
    STATUS_CHANGED = "STATUS_CHANGED"
    ASSIGNED = "ASSIGNED"
    HANDED_OFF = "HANDED_OFF"
    PRIORITY_CHANGED = "PRIORITY_CHANGED"
    DUE_DATE_CHANGED = "DUE_DATE_CHANGED"
    SYNCED_FROM_APPROVAL = "SYNCED_FROM_APPROVAL"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"


class OperationalTask(TimestampMixin, Base):
    """Shared operational task and read-only procurement approval step projection.

    Procurement approvals remain owned exclusively by ApprovalService / approval_* tables.
    Rows with task_type == 'PROCUREMENT_APPROVAL' are system-managed projections synced
    atomically inside ApprovalService and RequestService.cancel_request transactions.
    """

    __tablename__ = "operational_tasks"
    __table_args__ = (
        CheckConstraint(
            "task_type IN ('PROCUREMENT_APPROVAL', 'OPERATIONAL_TASK', 'LEAVE_APPROVAL')",
            name="ck_operational_tasks_valid_type",
        ),
        CheckConstraint(
            "source_domain IN ('PROCUREMENT', 'OPERATIONS', 'HR')",
            name="ck_operational_tasks_valid_domain",
        ),
        CheckConstraint(
            "status IN ('OPEN', 'IN_PROGRESS', 'BLOCKED', 'COMPLETED', 'CANCELLED')",
            name="ck_operational_tasks_valid_status",
        ),
        CheckConstraint(
            "resolution_code IS NULL OR resolution_code IN ("
            "'APPROVED', 'REJECTED', 'REVISION_REQUESTED', "
            "'CANCELLED_BY_REQUESTER', 'INVALIDATED', "
            "'MANUAL_COMPLETED', 'MANUAL_CANCELLED')",
            name="ck_operational_tasks_valid_resolution",
        ),
        CheckConstraint(
            "priority IN ('LOW', 'NORMAL', 'HIGH', 'URGENT')",
            name="ck_operational_tasks_valid_priority",
        ),
        CheckConstraint(
            "assigned_role IS NULL OR assigned_role IN ("
            "'employee', 'department_manager', 'procurement_officer', "
            "'finance_officer', 'hr_officer')",
            name="ck_operational_tasks_valid_role",
        ),
        CheckConstraint(
            "(task_type != 'PROCUREMENT_APPROVAL') OR ("
            "source_domain = 'PROCUREMENT' AND "
            "approval_step_id IS NOT NULL AND "
            "purchase_request_id IS NOT NULL AND "
            "leave_request_id IS NULL AND "
            "source_entity_type = 'approval_step' AND "
            "source_entity_id = approval_step_id AND "
            "assigned_role IS NOT NULL AND "
            "assigned_user_id IS NULL"
            ")",
            name="ck_operational_tasks_approval_projection",
        ),
        CheckConstraint(
            "(task_type != 'LEAVE_APPROVAL') OR ("
            "source_domain = 'HR' AND "
            "leave_request_id IS NOT NULL AND "
            "approval_step_id IS NULL AND "
            "purchase_request_id IS NULL AND "
            "source_entity_type = 'leave_request' AND "
            "source_entity_id = leave_request_id AND "
            "assigned_role IN ('department_manager', 'hr_officer')"
            ")",
            name="ck_operational_tasks_leave_projection",
        ),
        CheckConstraint(
            "(task_type = 'PROCUREMENT_APPROVAL') OR (approval_step_id IS NULL)",
            name="ck_operational_tasks_non_approval_no_step",
        ),
        CheckConstraint(
            "(task_type = 'LEAVE_APPROVAL') OR (leave_request_id IS NULL)",
            name="ck_operational_tasks_non_leave_no_leave_req",
        ),
        CheckConstraint(
            "(source_entity_type IS NULL AND source_entity_id IS NULL) OR "
            "(source_entity_type IS NOT NULL AND source_entity_id IS NOT NULL)",
            name="ck_operational_tasks_source_pair",
        ),
        CheckConstraint(
            "(status IN ('COMPLETED', 'CANCELLED') AND completed_at IS NOT NULL "
            "AND resolution_code IS NOT NULL) OR "
            "(status NOT IN ('COMPLETED', 'CANCELLED') AND completed_at IS NULL "
            "AND resolution_code IS NULL)",
            name="ck_operational_tasks_completion_state",
        ),
        CheckConstraint("version >= 1", name="ck_operational_tasks_version_pos"),
        Index(
            "uq_operational_tasks_approval_step",
            "approval_step_id",
            unique=True,
            sqlite_where=text("approval_step_id IS NOT NULL"),
            postgresql_where=text("approval_step_id IS NOT NULL"),
        ),
        Index(
            "uq_operational_tasks_leave_active",
            "leave_request_id",
            "assigned_role",
            unique=True,
            sqlite_where=text(
                "leave_request_id IS NOT NULL "
                "AND status IN ('OPEN', 'IN_PROGRESS', 'BLOCKED')"
            ),
            postgresql_where=text(
                "leave_request_id IS NOT NULL "
                "AND status IN ('OPEN', 'IN_PROGRESS', 'BLOCKED')"
            ),
        ),
        Index(
            "uq_operational_tasks_creator_idem",
            "created_by_user_id",
            "create_idempotency_key",
            unique=True,
            sqlite_where=text("create_idempotency_key IS NOT NULL"),
            postgresql_where=text("create_idempotency_key IS NOT NULL"),
        ),
        Index(
            "ix_operational_tasks_inbox_user",
            "assigned_user_id",
            "status",
            "due_at",
        ),
        Index(
            "ix_operational_tasks_inbox_dept_role",
            "assigned_department_id",
            "assigned_role",
            "status",
            "due_at",
        ),
        Index(
            "ix_operational_tasks_status_due",
            "status",
            "due_at",
        ),
        Index(
            "ix_operational_tasks_purchase_req",
            "purchase_request_id",
        ),
        Index(
            "ix_operational_tasks_leave_req",
            "leave_request_id",
        ),
        Index(
            "ix_operational_tasks_origin_dept",
            "origin_department_id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    task_type: Mapped[str] = mapped_column(String(32), nullable=False)
    source_domain: Mapped[str] = mapped_column(String(32), nullable=False)
    source_entity_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_entity_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    approval_step_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "approval_steps.id",
            name="fk_operational_tasks_approval_step_id",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    purchase_request_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "purchase_requests.id",
            name="fk_operational_tasks_purchase_request_id",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    leave_request_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "leave_requests.id",
            name="fk_operational_tasks_leave_request_id",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=TaskStatus.OPEN.value
    )
    resolution_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    priority: Mapped[str] = mapped_column(
        String(16), nullable=False, default=TaskPriority.NORMAL.value
    )
    origin_department_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "departments.id",
            name="fk_operational_tasks_origin_dept_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    assigned_department_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "departments.id",
            name="fk_operational_tasks_assigned_dept_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    assigned_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "users.id",
            name="fk_operational_tasks_assigned_user_id",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    assigned_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "users.id",
            name="fk_operational_tasks_created_by_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    completed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "users.id",
            name="fk_operational_tasks_completed_by_id",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    due_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    create_idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    create_payload_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    events: Mapped[list[OperationalTaskEvent]] = relationship(
        "OperationalTaskEvent",
        back_populates="task",
        order_by="OperationalTaskEvent.created_at",
    )


class OperationalTaskEvent(Base):
    """Append-only immutable audit-linked timeline record for operational tasks."""

    __tablename__ = "operational_task_events"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ("
            "'TASK_CREATED', 'STATUS_CHANGED', 'ASSIGNED', 'HANDED_OFF', "
            "'PRIORITY_CHANGED', 'DUE_DATE_CHANGED', 'SYNCED_FROM_APPROVAL', "
            "'COMPLETED', 'CANCELLED')",
            name="ck_task_events_valid_type",
        ),
        CheckConstraint(
            "from_status IS NULL OR from_status IN ("
            "'OPEN', 'IN_PROGRESS', 'BLOCKED', 'COMPLETED', 'CANCELLED')",
            name="ck_task_events_valid_from_status",
        ),
        CheckConstraint(
            "to_status IN ('OPEN', 'IN_PROGRESS', 'BLOCKED', 'COMPLETED', 'CANCELLED')",
            name="ck_task_events_valid_to_status",
        ),
        Index(
            "ix_task_events_task_created",
            "task_id",
            "created_at",
        ),
        Index(
            "ix_task_events_audit_log_id",
            "audit_log_id",
        ),
        Index(
            "uq_task_events_idem",
            "task_id",
            "event_type",
            "idempotency_key",
            unique=True,
            sqlite_where=text("idempotency_key IS NOT NULL"),
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        Index(
            "uq_task_events_approval_evt",
            "task_id",
            "source_approval_event_id",
            unique=True,
            sqlite_where=text("source_approval_event_id IS NOT NULL"),
            postgresql_where=text("source_approval_event_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    task_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "operational_tasks.id",
            name="fk_task_events_task_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    event_type: Mapped[str] = mapped_column(String(48), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    to_status: Mapped[str] = mapped_column(String(32), nullable=False)
    from_department_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "departments.id",
            name="fk_task_events_from_dept_id",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    to_department_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "departments.id",
            name="fk_task_events_to_dept_id",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    from_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "users.id",
            name="fk_task_events_from_user_id",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    to_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "users.id",
            name="fk_task_events_to_user_id",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "users.id",
            name="fk_task_events_actor_id",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    actor_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    audit_log_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "audit_logs.id",
            name="fk_task_events_audit_log_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    source_approval_event_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "approval_events.id",
            name="fk_task_events_source_approval_event_id",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payload_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    note_safe: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )

    task: Mapped[OperationalTask] = relationship(
        "OperationalTask", back_populates="events"
    )
