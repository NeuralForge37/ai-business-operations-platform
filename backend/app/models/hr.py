"""Phase 6 Step 2A HR profile, work calendar, leave policy, balance, and workflow ORM models.

Strictly excludes salary, compensation, IBAN, national ID (TCKN), and medical diagnosis data.
Existing `users` and `departments` remain the single source of truth for identity and org units.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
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
from app.models.base import Base, TimestampMixin


class EmploymentStatus(StrEnum):
    """Lifecycle status of an employee HR profile."""

    ACTIVE = "ACTIVE"
    ON_LEAVE = "ON_LEAVE"
    SUSPENDED = "SUSPENDED"
    TERMINATED = "TERMINATED"


class AccrualMode(StrEnum):
    """Leave entitlement calculation mode for a versioned policy."""

    ANNUAL_GRANT = "ANNUAL_GRANT"
    MONTHLY_PRORATA = "MONTHLY_PRORATA"


class LeaveBalanceLedgerEntryType(StrEnum):
    """Immutable movement categories recorded in leave_balance_ledger."""

    ACCRUAL_GRANT = "ACCRUAL_GRANT"
    CARRYOVER_IN = "CARRYOVER_IN"
    HR_ADJUSTMENT = "HR_ADJUSTMENT"
    RESERVE_PENDING = "RESERVE_PENDING"
    COMMIT_USED = "COMMIT_USED"
    RELEASE_PENDING = "RELEASE_PENDING"
    REFUND_USED = "REFUND_USED"


class LeaveRequestStatus(StrEnum):
    """Lifecycle state of an employee leave request."""

    DRAFT = "DRAFT"
    PENDING_MANAGER = "PENDING_MANAGER"
    PENDING_HR = "PENDING_HR"
    NEEDS_REVISION = "NEEDS_REVISION"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"


ACTIVE_LEAVE_OVERLAP_STATUSES: frozenset[str] = frozenset(
    {
        LeaveRequestStatus.PENDING_MANAGER.value,
        LeaveRequestStatus.PENDING_HR.value,
        LeaveRequestStatus.APPROVED.value,
    }
)


class LeaveApprovalEventType(StrEnum):
    """Immutable timeline event types recorded in leave_approval_events."""

    CREATED = "CREATED"
    SUBMITTED = "SUBMITTED"
    MANAGER_APPROVED = "MANAGER_APPROVED"
    HR_APPROVED = "HR_APPROVED"
    REVISION_REQUESTED = "REVISION_REQUESTED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"


class WorkCalendarConfig(TimestampMixin, Base):
    """Configurable workweek schedule defining weekend days (ISO weekday 0=Mon..6=Sun)."""

    __tablename__ = "work_calendar_configs"
    __table_args__ = (
        Index(
            "uq_work_calendar_single_default",
            "is_default",
            unique=True,
            sqlite_where=text("is_default = 1"),
            postgresql_where=text("is_default IS TRUE"),
        ),
    )

    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    weekend_days_json: Mapped[str] = mapped_column(
        Text, nullable=False, default="[5,6]", server_default="[5,6]"
    )
    is_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )


class PublicHoliday(TimestampMixin, Base):
    """Configurable full-day (1.00) or half-day (0.50) public holiday per work calendar."""

    __tablename__ = "public_holidays"
    __table_args__ = (
        UniqueConstraint(
            "calendar_code",
            "holiday_date",
            name="uq_public_holidays_cal_date",
        ),
        CheckConstraint(
            "day_fraction IN ('0.50', '1.00')",
            name="ck_public_holidays_valid_fraction",
        ),
        Index(
            "ix_public_holidays_cal_active_date",
            "calendar_code",
            "is_active",
            "holiday_date",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    calendar_code: Mapped[str] = mapped_column(
        String(32),
        ForeignKey(
            "work_calendar_configs.code",
            name="fk_public_holidays_calendar_code",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    holiday_date: Mapped[date] = mapped_column(Date, nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    day_fraction: Mapped[Decimal] = mapped_column(
        ExactDecimal(3, 2), nullable=False, default=Decimal("1.00")
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )


class EmployeeProfile(TimestampMixin, Base):
    """1:1 HR profile extension of `users` (no duplicate auth, no salary/PII/medical fields)."""

    __tablename__ = "employee_profiles"
    __table_args__ = (
        CheckConstraint(
            "employment_status IN ('ACTIVE', 'ON_LEAVE', 'SUSPENDED', 'TERMINATED')",
            name="ck_employee_profiles_valid_status",
        ),
        CheckConstraint(
            "manager_user_id IS NULL OR manager_user_id != user_id",
            name="ck_employee_profiles_no_self_manager",
        ),
        CheckConstraint(
            "termination_date IS NULL OR termination_date >= hire_date",
            name="ck_employee_profiles_term_after_hire",
        ),
        CheckConstraint("version >= 1", name="ck_employee_profiles_version_pos"),
        Index("ix_employee_profiles_manager_user_id", "manager_user_id"),
        Index("ix_employee_profiles_status", "employment_status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "users.id",
            name="fk_employee_profiles_user_id",
            ondelete="RESTRICT",
        ),
        unique=True,
        nullable=False,
    )
    employee_number: Mapped[str] = mapped_column(
        String(32), unique=True, nullable=False
    )
    manager_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "users.id",
            name="fk_employee_profiles_manager_user_id",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    calendar_code: Mapped[str] = mapped_column(
        String(32),
        ForeignKey(
            "work_calendar_configs.code",
            name="fk_employee_profiles_calendar_code",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    job_title: Mapped[str] = mapped_column(String(120), nullable=False)
    employment_status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=EmploymentStatus.ACTIVE.value,
        server_default=EmploymentStatus.ACTIVE.value,
    )
    hire_date: Mapped[date] = mapped_column(Date, nullable=False)
    termination_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class LeaveType(TimestampMixin, Base):
    """Extensible catalog of leave types with configurable balance & second-approval rules."""

    __tablename__ = "leave_types"
    __table_args__ = (
        CheckConstraint(
            "second_approval_role IS NULL OR second_approval_role = 'hr_officer'",
            name="ck_leave_types_valid_second_role",
        ),
        CheckConstraint(
            "(NOT requires_second_approval) OR (second_approval_role IS NOT NULL)",
            name="ck_leave_types_second_role_required",
        ),
        CheckConstraint("min_notice_days >= 0", name="ck_leave_types_min_notice_nonneg"),
        CheckConstraint(
            "max_consecutive_days IS NULL OR max_consecutive_days >= 1",
            name="ck_leave_types_max_consec_pos",
        ),
        CheckConstraint("version >= 1", name="ck_leave_types_version_pos"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    name_tr: Mapped[str] = mapped_column(String(120), nullable=False)
    name_en: Mapped[str] = mapped_column(String(120), nullable=False)
    is_paid: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )
    deducts_from_balance: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )
    requires_second_approval: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    second_approval_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    allow_half_day: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )
    min_notice_days: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    max_consecutive_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class LeavePolicy(TimestampMixin, Base):
    """Versioned, configurable tenure-to-entitlement leave accrual rule (no hardcoded law)."""

    __tablename__ = "leave_policies"
    __table_args__ = (
        UniqueConstraint("policy_code", "version", name="uq_leave_policies_code_version"),
        CheckConstraint("version >= 1", name="ck_leave_policies_version_pos"),
        CheckConstraint("min_tenure_months >= 0", name="ck_leave_policies_min_tenure_nonneg"),
        CheckConstraint(
            "max_tenure_months IS NULL OR max_tenure_months > min_tenure_months",
            name="ck_leave_policies_tenure_range",
        ),
        CheckConstraint(
            "accrual_mode IN ('ANNUAL_GRANT', 'MONTHLY_PRORATA')",
            name="ck_leave_policies_valid_mode",
        ),
        CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from",
            name="ck_leave_policies_effective_range",
        ),
        Index(
            "ix_leave_policies_type_active_eff",
            "leave_type_id",
            "is_active",
            "effective_from",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    policy_code: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    leave_type_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "leave_types.id",
            name="fk_leave_policies_leave_type_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    min_tenure_months: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_tenure_months: Mapped[int | None] = mapped_column(Integer, nullable=True)
    annual_entitlement_days: Mapped[Decimal] = mapped_column(
        ExactDecimal(6, 2), nullable=False
    )
    carryover_cap_days: Mapped[Decimal | None] = mapped_column(
        ExactDecimal(6, 2), nullable=True
    )
    accrual_mode: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=AccrualMode.ANNUAL_GRANT.value,
        server_default=AccrualMode.ANNUAL_GRANT.value,
    )
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "users.id",
            name="fk_leave_policies_created_by_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )


class LeaveBalance(TimestampMixin, Base):
    """Per-employee, per-leave-type, per-year exact Decimal balance with optimistic locking."""

    __tablename__ = "leave_balances"
    __table_args__ = (
        UniqueConstraint(
            "employee_user_id",
            "leave_type_id",
            "accrual_year",
            name="uq_leave_balances_emp_type_year",
        ),
        CheckConstraint(
            "accrual_year >= 2000 AND accrual_year <= 2200",
            name="ck_leave_balances_valid_year",
        ),
        CheckConstraint("version >= 1", name="ck_leave_balances_version_pos"),
        Index(
            "ix_leave_balances_emp_year",
            "employee_user_id",
            "accrual_year",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    employee_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "users.id",
            name="fk_leave_balances_employee_user_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    leave_type_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "leave_types.id",
            name="fk_leave_balances_leave_type_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    accrual_year: Mapped[int] = mapped_column(Integer, nullable=False)
    entitled_days: Mapped[Decimal] = mapped_column(
        ExactDecimal(6, 2), nullable=False, default=Decimal("0.00")
    )
    carryover_days: Mapped[Decimal] = mapped_column(
        ExactDecimal(6, 2), nullable=False, default=Decimal("0.00")
    )
    adjustment_days: Mapped[Decimal] = mapped_column(
        ExactDecimal(6, 2), nullable=False, default=Decimal("0.00")
    )
    pending_days: Mapped[Decimal] = mapped_column(
        ExactDecimal(6, 2), nullable=False, default=Decimal("0.00")
    )
    used_days: Mapped[Decimal] = mapped_column(
        ExactDecimal(6, 2), nullable=False, default=Decimal("0.00")
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class LeaveRequestSequence(Base):
    """Per-year atomic sequence counter generating human-readable LR-YYYY-NNNNNN numbers."""

    __tablename__ = "leave_request_sequences"
    __table_args__ = (
        CheckConstraint("last_number >= 0", name="ck_leave_req_seq_nonneg"),
    )

    fiscal_year: Mapped[int] = mapped_column(Integer, primary_key=True)
    last_number: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )


class LeaveRequest(TimestampMixin, Base):
    """Employee leave request with frozen calendar snapshot, version lock, and SoD metadata."""

    __tablename__ = "leave_requests"
    __table_args__ = (
        CheckConstraint(
            "end_date >= start_date",
            name="ck_leave_requests_valid_dates",
        ),
        CheckConstraint(
            "accrual_year >= 2000 AND accrual_year <= 2200",
            name="ck_leave_requests_valid_year",
        ),
        CheckConstraint(
            "status IN ('DRAFT', 'PENDING_MANAGER', 'PENDING_HR', "
            "'NEEDS_REVISION', 'APPROVED', 'REJECTED', 'CANCELLED')",
            name="ck_leave_requests_valid_status",
        ),
        CheckConstraint(
            "current_approver_role IS NULL OR "
            "current_approver_role IN ('department_manager', 'hr_officer')",
            name="ck_leave_requests_valid_approver_role",
        ),
        CheckConstraint("version >= 1", name="ck_leave_requests_version_pos"),
        Index(
            "uq_leave_requests_emp_idem",
            "employee_user_id",
            "create_idempotency_key",
            unique=True,
            sqlite_where=text("create_idempotency_key IS NOT NULL"),
            postgresql_where=text("create_idempotency_key IS NOT NULL"),
        ),
        Index(
            "ix_leave_requests_emp_dates",
            "employee_user_id",
            "status",
            "start_date",
            "end_date",
        ),
        Index(
            "ix_leave_requests_dept_status",
            "department_id",
            "status",
            "start_date",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    request_number: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    employee_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "users.id",
            name="fk_leave_requests_employee_user_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    department_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "departments.id",
            name="fk_leave_requests_department_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    leave_type_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "leave_types.id",
            name="fk_leave_requests_leave_type_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    accrual_year: Mapped[int] = mapped_column(Integer, nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    start_half_day: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    end_half_day: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    requested_days: Mapped[Decimal] = mapped_column(ExactDecimal(6, 2), nullable=False)
    calendar_snapshot_json: Mapped[str] = mapped_column(
        Text, nullable=False, default="{}"
    )
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=LeaveRequestStatus.DRAFT.value,
        server_default=LeaveRequestStatus.DRAFT.value,
    )
    current_approver_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    current_approver_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "users.id",
            name="fk_leave_requests_current_approver_user_id",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    reason_safe: Mapped[str] = mapped_column(Text, nullable=False, default="")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    create_idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    create_payload_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    finalized_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    approval_events: Mapped[list[LeaveApprovalEvent]] = relationship(
        "LeaveApprovalEvent",
        back_populates="leave_request",
        order_by="LeaveApprovalEvent.created_at",
    )


class LeaveBalanceLedger(Base):
    """Append-only immutable audit-linked ledger recording every leave balance movement."""

    __tablename__ = "leave_balance_ledger"
    __table_args__ = (
        CheckConstraint(
            "entry_type IN ('ACCRUAL_GRANT', 'CARRYOVER_IN', 'HR_ADJUSTMENT', "
            "'RESERVE_PENDING', 'COMMIT_USED', 'RELEASE_PENDING', 'REFUND_USED')",
            name="ck_leave_ledger_valid_type",
        ),
        Index(
            "ix_leave_ledger_balance_created",
            "balance_id",
            "created_at",
        ),
        Index(
            "ix_leave_ledger_audit_log_id",
            "audit_log_id",
        ),
        Index(
            "uq_leave_ledger_idem",
            "balance_id",
            "entry_type",
            "idempotency_key",
            unique=True,
            sqlite_where=text("idempotency_key IS NOT NULL"),
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    balance_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "leave_balances.id",
            name="fk_leave_ledger_balance_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    leave_request_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "leave_requests.id",
            name="fk_leave_ledger_leave_request_id",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    entry_type: Mapped[str] = mapped_column(String(32), nullable=False)
    delta_entitled: Mapped[Decimal] = mapped_column(
        ExactDecimal(6, 2), nullable=False, default=Decimal("0.00")
    )
    delta_carryover: Mapped[Decimal] = mapped_column(
        ExactDecimal(6, 2), nullable=False, default=Decimal("0.00")
    )
    delta_adjustment: Mapped[Decimal] = mapped_column(
        ExactDecimal(6, 2), nullable=False, default=Decimal("0.00")
    )
    delta_pending: Mapped[Decimal] = mapped_column(
        ExactDecimal(6, 2), nullable=False, default=Decimal("0.00")
    )
    delta_used: Mapped[Decimal] = mapped_column(
        ExactDecimal(6, 2), nullable=False, default=Decimal("0.00")
    )
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "users.id",
            name="fk_leave_ledger_actor_id",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    actor_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    audit_log_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "audit_logs.id",
            name="fk_leave_ledger_audit_log_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payload_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reason_safe: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )


class LeaveApprovalEvent(Base):
    """Append-only immutable audit-linked timeline for leave request lifecycle transitions."""

    __tablename__ = "leave_approval_events"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('CREATED', 'SUBMITTED', 'MANAGER_APPROVED', "
            "'HR_APPROVED', 'REVISION_REQUESTED', 'REJECTED', 'CANCELLED')",
            name="ck_leave_events_valid_type",
        ),
        CheckConstraint(
            "from_status IS NULL OR from_status IN ('DRAFT', 'PENDING_MANAGER', "
            "'PENDING_HR', 'NEEDS_REVISION', 'APPROVED', 'REJECTED', 'CANCELLED')",
            name="ck_leave_events_valid_from_status",
        ),
        CheckConstraint(
            "to_status IN ('DRAFT', 'PENDING_MANAGER', 'PENDING_HR', "
            "'NEEDS_REVISION', 'APPROVED', 'REJECTED', 'CANCELLED')",
            name="ck_leave_events_valid_to_status",
        ),
        Index(
            "ix_leave_events_req_created",
            "leave_request_id",
            "created_at",
        ),
        Index(
            "ix_leave_events_audit_log_id",
            "audit_log_id",
        ),
        Index(
            "uq_leave_events_req_type_idem",
            "leave_request_id",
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
    leave_request_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "leave_requests.id",
            name="fk_leave_events_leave_request_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    to_status: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "users.id",
            name="fk_leave_events_actor_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    actor_role: Mapped[str] = mapped_column(String(32), nullable=False)
    audit_log_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "audit_logs.id",
            name="fk_leave_events_audit_log_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payload_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    comment_safe: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )

    leave_request: Mapped[LeaveRequest] = relationship(
        "LeaveRequest", back_populates="approval_events"
    )
