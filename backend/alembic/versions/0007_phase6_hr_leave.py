"""Phase 6 Step 2A: HR profiles, leave policies, balances, workflows, and hr_officer role.

Revision ID: 0007_phase6_hr_leave
Revises: 0006_phase6_tasks_notif
Create Date: 2026-12-01 19:15:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.types import ExactDecimal, UTCDateTime
from app.models.phase6_hr_ddl import (
    drop_phase6_hr_immutability,
    install_phase6_hr_immutability,
)

revision: str = "0007_phase6_hr_leave"
down_revision: str | None = "0006_phase6_tasks_notif"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_HR_TABLES_FOR_SAFE_DOWNGRADE: tuple[str, ...] = (
    "leave_approval_events",
    "leave_balance_ledger",
    "leave_requests",
    "leave_request_sequences",
    "leave_balances",
    "leave_policies",
    "leave_types",
    "employee_profiles",
    "public_holidays",
    "work_calendar_configs",
)


def _assert_sqlite_fk_clean(bind: sa.Connection, stage: str) -> None:
    """Verify PRAGMA foreign_key_check reports zero violations on SQLite."""
    if bind.dialect.name != "sqlite":
        return
    violations = bind.execute(sa.text("PRAGMA foreign_key_check")).fetchall()
    if violations:
        raise RuntimeError(
            f"SQLite PRAGMA foreign_key_check failed ({stage}) in migration 0007: {violations}"
        )


def _assert_safe_downgrade(bind: sa.Connection) -> None:
    """Abort downgrade loudly if any HR user, HR data, or HR task/notification exists."""
    hr_users = int(
        bind.execute(
            sa.text("SELECT COUNT(*) FROM users WHERE role = 'hr_officer'")
        ).scalar_one()
    )
    if hr_users > 0:
        raise RuntimeError(
            "Unsafe downgrade blocked for migration 0007: users table contains "
            f"{hr_users} row(s) with role='hr_officer'. No data was silently deleted."
        )

    hr_notifs = int(
        bind.execute(
            sa.text("SELECT COUNT(*) FROM notifications WHERE source_domain = 'HR_LEAVE'")
        ).scalar_one()
    )
    if hr_notifs > 0:
        raise RuntimeError(
            "Unsafe downgrade blocked for migration 0007: notifications contains "
            f"{hr_notifs} HR_LEAVE notification row(s). No data was silently deleted."
        )

    hr_tasks = int(
        bind.execute(
            sa.text(
                "SELECT COUNT(*) FROM operational_tasks "
                "WHERE task_type = 'LEAVE_APPROVAL' "
                "OR source_domain = 'HR' "
                "OR leave_request_id IS NOT NULL "
                "OR assigned_role = 'hr_officer'"
            )
        ).scalar_one()
    )
    if hr_tasks > 0:
        raise RuntimeError(
            "Unsafe downgrade blocked for migration 0007: operational_tasks contains "
            f"{hr_tasks} HR/leave task row(s). No data was silently deleted."
        )

    for tbl in _HR_TABLES_FOR_SAFE_DOWNGRADE:
        row_count = int(
            bind.execute(
                sa.select(sa.func.count()).select_from(sa.table(tbl))
            ).scalar_one()
        )
        if row_count > 0:
            raise RuntimeError(
                f"Unsafe downgrade blocked for migration 0007: {tbl} contains "
                f"{row_count} preserved HR row(s). No data was silently deleted."
            )


def upgrade() -> None:
    bind = op.get_bind()
    dialect_name = bind.dialect.name
    _assert_sqlite_fk_clean(bind, "pre-upgrade")

    # 1. Extend users.ck_users_valid_role with hr_officer
    if dialect_name == "sqlite":
        with op.batch_alter_table("users", recreate="always") as batch_op:
            batch_op.drop_constraint("ck_users_valid_role", type_="check")
            batch_op.create_check_constraint(
                "ck_users_valid_role",
                "role IN ('employee', 'department_manager', 'procurement_officer', "
                "'finance_officer', 'hr_officer', 'system_admin')",
            )
    else:
        op.drop_constraint("ck_users_valid_role", "users", type_="check")
        op.create_check_constraint(
            "ck_users_valid_role",
            "users",
            "role IN ('employee', 'department_manager', 'procurement_officer', "
            "'finance_officer', 'hr_officer', 'system_admin')",
        )

    # 2. work_calendar_configs
    op.create_table(
        "work_calendar_configs",
        sa.Column("code", sa.String(length=32), primary_key=True, nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("weekend_days_json", sa.Text(), nullable=False, server_default="[5,6]"),
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
    )
    op.create_index(
        "uq_work_calendar_single_default",
        "work_calendar_configs",
        ["is_default"],
        unique=True,
        sqlite_where=sa.text("is_default = 1"),
        postgresql_where=sa.text("is_default IS TRUE"),
    )

    # 3. public_holidays
    op.create_table(
        "public_holidays",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("calendar_code", sa.String(length=32), nullable=False),
        sa.Column("holiday_date", sa.Date(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column(
            "day_fraction",
            ExactDecimal(3, 2),
            nullable=False,
            server_default="1.00",
        ),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["calendar_code"],
            ["work_calendar_configs.code"],
            name="fk_public_holidays_calendar_code",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "calendar_code", "holiday_date", name="uq_public_holidays_cal_date"
        ),
        sa.CheckConstraint(
            "day_fraction IN ('0.50', '1.00')",
            name="ck_public_holidays_valid_fraction",
        ),
    )
    op.create_index(
        "ix_public_holidays_cal_active_date",
        "public_holidays",
        ["calendar_code", "is_active", "holiday_date"],
    )

    # 4. employee_profiles (1:1 extension of users; no salary/IBAN/TCKN/medical data)
    op.create_table(
        "employee_profiles",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("employee_number", sa.String(length=32), nullable=False),
        sa.Column("manager_user_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("calendar_code", sa.String(length=32), nullable=False),
        sa.Column("job_title", sa.String(length=120), nullable=False),
        sa.Column(
            "employment_status",
            sa.String(length=32),
            nullable=False,
            server_default="ACTIVE",
        ),
        sa.Column("hire_date", sa.Date(), nullable=False),
        sa.Column("termination_date", sa.Date(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_employee_profiles_user_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["manager_user_id"],
            ["users.id"],
            name="fk_employee_profiles_manager_user_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["calendar_code"],
            ["work_calendar_configs.code"],
            name="fk_employee_profiles_calendar_code",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("user_id", name="uq_employee_profiles_user_id"),
        sa.UniqueConstraint("employee_number", name="uq_employee_profiles_emp_no"),
        sa.CheckConstraint(
            "employment_status IN ('ACTIVE', 'ON_LEAVE', 'SUSPENDED', 'TERMINATED')",
            name="ck_employee_profiles_valid_status",
        ),
        sa.CheckConstraint(
            "manager_user_id IS NULL OR manager_user_id != user_id",
            name="ck_employee_profiles_no_self_manager",
        ),
        sa.CheckConstraint(
            "termination_date IS NULL OR termination_date >= hire_date",
            name="ck_employee_profiles_term_after_hire",
        ),
        sa.CheckConstraint("version >= 1", name="ck_employee_profiles_version_pos"),
    )
    op.create_index(
        "ix_employee_profiles_manager_user_id",
        "employee_profiles",
        ["manager_user_id"],
    )
    op.create_index(
        "ix_employee_profiles_status",
        "employee_profiles",
        ["employment_status"],
    )

    # 5. leave_types
    op.create_table(
        "leave_types",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column("name_tr", sa.String(length=120), nullable=False),
        sa.Column("name_en", sa.String(length=120), nullable=False),
        sa.Column("is_paid", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column(
            "deducts_from_balance", sa.Boolean(), nullable=False, server_default=sa.true()
        ),
        sa.Column(
            "requires_second_approval",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column("second_approval_role", sa.String(length=32), nullable=True),
        sa.Column(
            "allow_half_day", sa.Boolean(), nullable=False, server_default=sa.true()
        ),
        sa.Column("min_notice_days", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_consecutive_days", sa.Integer(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.UniqueConstraint("code", name="uq_leave_types_code"),
        sa.CheckConstraint(
            "second_approval_role IS NULL OR second_approval_role = 'hr_officer'",
            name="ck_leave_types_valid_second_role",
        ),
        sa.CheckConstraint(
            "(NOT requires_second_approval) OR (second_approval_role IS NOT NULL)",
            name="ck_leave_types_second_role_required",
        ),
        sa.CheckConstraint("min_notice_days >= 0", name="ck_leave_types_min_notice_nonneg"),
        sa.CheckConstraint(
            "max_consecutive_days IS NULL OR max_consecutive_days >= 1",
            name="ck_leave_types_max_consec_pos",
        ),
        sa.CheckConstraint("version >= 1", name="ck_leave_types_version_pos"),
    )

    # 6. leave_policies
    op.create_table(
        "leave_policies",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("policy_code", sa.String(length=64), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("leave_type_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("min_tenure_months", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_tenure_months", sa.Integer(), nullable=True),
        sa.Column("annual_entitlement_days", ExactDecimal(6, 2), nullable=False),
        sa.Column("carryover_cap_days", ExactDecimal(6, 2), nullable=True),
        sa.Column(
            "accrual_mode",
            sa.String(length=32),
            nullable=False,
            server_default="ANNUAL_GRANT",
        ),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("effective_to", sa.Date(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_by_user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["leave_type_id"],
            ["leave_types.id"],
            name="fk_leave_policies_leave_type_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"],
            ["users.id"],
            name="fk_leave_policies_created_by_id",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "policy_code", "version", name="uq_leave_policies_code_version"
        ),
        sa.CheckConstraint("version >= 1", name="ck_leave_policies_version_pos"),
        sa.CheckConstraint(
            "min_tenure_months >= 0", name="ck_leave_policies_min_tenure_nonneg"
        ),
        sa.CheckConstraint(
            "max_tenure_months IS NULL OR max_tenure_months > min_tenure_months",
            name="ck_leave_policies_tenure_range",
        ),
        sa.CheckConstraint(
            "accrual_mode IN ('ANNUAL_GRANT', 'MONTHLY_PRORATA')",
            name="ck_leave_policies_valid_mode",
        ),
        sa.CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from",
            name="ck_leave_policies_effective_range",
        ),
    )
    op.create_index(
        "ix_leave_policies_type_active_eff",
        "leave_policies",
        ["leave_type_id", "is_active", "effective_from"],
    )

    # 7. leave_balances
    op.create_table(
        "leave_balances",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("employee_user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("leave_type_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("accrual_year", sa.Integer(), nullable=False),
        sa.Column(
            "entitled_days", ExactDecimal(6, 2), nullable=False, server_default="0.00"
        ),
        sa.Column(
            "carryover_days", ExactDecimal(6, 2), nullable=False, server_default="0.00"
        ),
        sa.Column(
            "adjustment_days", ExactDecimal(6, 2), nullable=False, server_default="0.00"
        ),
        sa.Column(
            "pending_days", ExactDecimal(6, 2), nullable=False, server_default="0.00"
        ),
        sa.Column("used_days", ExactDecimal(6, 2), nullable=False, server_default="0.00"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["employee_user_id"],
            ["users.id"],
            name="fk_leave_balances_employee_user_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["leave_type_id"],
            ["leave_types.id"],
            name="fk_leave_balances_leave_type_id",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "employee_user_id",
            "leave_type_id",
            "accrual_year",
            name="uq_leave_balances_emp_type_year",
        ),
        sa.CheckConstraint(
            "accrual_year >= 2000 AND accrual_year <= 2200",
            name="ck_leave_balances_valid_year",
        ),
        sa.CheckConstraint("version >= 1", name="ck_leave_balances_version_pos"),
    )
    op.create_index(
        "ix_leave_balances_emp_year",
        "leave_balances",
        ["employee_user_id", "accrual_year"],
    )

    # 8. leave_request_sequences
    op.create_table(
        "leave_request_sequences",
        sa.Column("fiscal_year", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("last_number", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint("last_number >= 0", name="ck_leave_req_seq_nonneg"),
    )

    # 9. leave_requests
    op.create_table(
        "leave_requests",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("request_number", sa.String(length=32), nullable=False),
        sa.Column("employee_user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("department_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("leave_type_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("accrual_year", sa.Integer(), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=False),
        sa.Column(
            "start_half_day", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column(
            "end_half_day", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("requested_days", ExactDecimal(6, 2), nullable=False),
        sa.Column("calendar_snapshot_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column(
            "status", sa.String(length=32), nullable=False, server_default="DRAFT"
        ),
        sa.Column("current_approver_role", sa.String(length=32), nullable=True),
        sa.Column("current_approver_user_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("reason_safe", sa.Text(), nullable=False, server_default=""),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("create_idempotency_key", sa.String(length=64), nullable=True),
        sa.Column("create_payload_hash", sa.String(length=64), nullable=True),
        sa.Column("submitted_at", UTCDateTime(), nullable=True),
        sa.Column("finalized_at", UTCDateTime(), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["employee_user_id"],
            ["users.id"],
            name="fk_leave_requests_employee_user_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["department_id"],
            ["departments.id"],
            name="fk_leave_requests_department_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["leave_type_id"],
            ["leave_types.id"],
            name="fk_leave_requests_leave_type_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["current_approver_user_id"],
            ["users.id"],
            name="fk_leave_requests_current_approver_user_id",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("request_number", name="uq_leave_requests_request_number"),
        sa.CheckConstraint("end_date >= start_date", name="ck_leave_requests_valid_dates"),
        sa.CheckConstraint(
            "accrual_year >= 2000 AND accrual_year <= 2200",
            name="ck_leave_requests_valid_year",
        ),
        sa.CheckConstraint(
            "status IN ('DRAFT', 'PENDING_MANAGER', 'PENDING_HR', "
            "'NEEDS_REVISION', 'APPROVED', 'REJECTED', 'CANCELLED')",
            name="ck_leave_requests_valid_status",
        ),
        sa.CheckConstraint(
            "current_approver_role IS NULL OR "
            "current_approver_role IN ('department_manager', 'hr_officer')",
            name="ck_leave_requests_valid_approver_role",
        ),
        sa.CheckConstraint("version >= 1", name="ck_leave_requests_version_pos"),
    )
    op.create_index(
        "uq_leave_requests_emp_idem",
        "leave_requests",
        ["employee_user_id", "create_idempotency_key"],
        unique=True,
        sqlite_where=sa.text("create_idempotency_key IS NOT NULL"),
        postgresql_where=sa.text("create_idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "ix_leave_requests_emp_dates",
        "leave_requests",
        ["employee_user_id", "status", "start_date", "end_date"],
    )
    op.create_index(
        "ix_leave_requests_dept_status",
        "leave_requests",
        ["department_id", "status", "start_date"],
    )

    # 10. leave_balance_ledger (append-only immutable)
    op.create_table(
        "leave_balance_ledger",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("balance_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("leave_request_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("entry_type", sa.String(length=32), nullable=False),
        sa.Column(
            "delta_entitled", ExactDecimal(6, 2), nullable=False, server_default="0.00"
        ),
        sa.Column(
            "delta_carryover", ExactDecimal(6, 2), nullable=False, server_default="0.00"
        ),
        sa.Column(
            "delta_adjustment", ExactDecimal(6, 2), nullable=False, server_default="0.00"
        ),
        sa.Column(
            "delta_pending", ExactDecimal(6, 2), nullable=False, server_default="0.00"
        ),
        sa.Column(
            "delta_used", ExactDecimal(6, 2), nullable=False, server_default="0.00"
        ),
        sa.Column("actor_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("actor_role", sa.String(length=32), nullable=True),
        sa.Column("audit_log_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("idempotency_key", sa.String(length=64), nullable=True),
        sa.Column("payload_hash", sa.String(length=64), nullable=True),
        sa.Column("reason_safe", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["balance_id"],
            ["leave_balances.id"],
            name="fk_leave_ledger_balance_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["leave_request_id"],
            ["leave_requests.id"],
            name="fk_leave_ledger_leave_request_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name="fk_leave_ledger_actor_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["audit_log_id"],
            ["audit_logs.id"],
            name="fk_leave_ledger_audit_log_id",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "entry_type IN ('ACCRUAL_GRANT', 'CARRYOVER_IN', 'HR_ADJUSTMENT', "
            "'RESERVE_PENDING', 'COMMIT_USED', 'RELEASE_PENDING', 'REFUND_USED')",
            name="ck_leave_ledger_valid_type",
        ),
    )
    op.create_index(
        "ix_leave_ledger_balance_created",
        "leave_balance_ledger",
        ["balance_id", "created_at"],
    )
    op.create_index(
        "ix_leave_ledger_audit_log_id",
        "leave_balance_ledger",
        ["audit_log_id"],
    )
    op.create_index(
        "uq_leave_ledger_idem",
        "leave_balance_ledger",
        ["balance_id", "entry_type", "idempotency_key"],
        unique=True,
        sqlite_where=sa.text("idempotency_key IS NOT NULL"),
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )

    # 11. leave_approval_events (append-only immutable)
    op.create_table(
        "leave_approval_events",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("leave_request_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("from_status", sa.String(length=32), nullable=True),
        sa.Column("to_status", sa.String(length=32), nullable=False),
        sa.Column("actor_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("actor_role", sa.String(length=32), nullable=False),
        sa.Column("audit_log_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("idempotency_key", sa.String(length=64), nullable=True),
        sa.Column("payload_hash", sa.String(length=64), nullable=True),
        sa.Column("comment_safe", sa.Text(), nullable=True),
        sa.Column("metadata_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["leave_request_id"],
            ["leave_requests.id"],
            name="fk_leave_events_leave_request_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name="fk_leave_events_actor_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["audit_log_id"],
            ["audit_logs.id"],
            name="fk_leave_events_audit_log_id",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "event_type IN ('CREATED', 'SUBMITTED', 'MANAGER_APPROVED', "
            "'HR_APPROVED', 'REVISION_REQUESTED', 'REJECTED', 'CANCELLED')",
            name="ck_leave_events_valid_type",
        ),
        sa.CheckConstraint(
            "from_status IS NULL OR from_status IN ('DRAFT', 'PENDING_MANAGER', "
            "'PENDING_HR', 'NEEDS_REVISION', 'APPROVED', 'REJECTED', 'CANCELLED')",
            name="ck_leave_events_valid_from_status",
        ),
        sa.CheckConstraint(
            "to_status IN ('DRAFT', 'PENDING_MANAGER', 'PENDING_HR', "
            "'NEEDS_REVISION', 'APPROVED', 'REJECTED', 'CANCELLED')",
            name="ck_leave_events_valid_to_status",
        ),
    )
    op.create_index(
        "ix_leave_events_req_created",
        "leave_approval_events",
        ["leave_request_id", "created_at"],
    )
    op.create_index(
        "ix_leave_events_audit_log_id",
        "leave_approval_events",
        ["audit_log_id"],
    )
    op.create_index(
        "uq_leave_events_req_type_idem",
        "leave_approval_events",
        ["leave_request_id", "event_type", "idempotency_key"],
        unique=True,
        sqlite_where=sa.text("idempotency_key IS NOT NULL"),
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )

    install_phase6_hr_immutability(bind)

    # 12. Extend operational_tasks for LEAVE_APPROVAL / HR / hr_officer / leave_request_id
    if dialect_name == "sqlite":
        op.execute("DROP INDEX IF EXISTS uq_operational_tasks_approval_step;")
        op.execute("DROP INDEX IF EXISTS uq_operational_tasks_creator_idem;")
        with op.batch_alter_table("operational_tasks", recreate="always") as batch_op:
            batch_op.add_column(
                sa.Column("leave_request_id", sa.Uuid(as_uuid=True), nullable=True)
            )
            batch_op.create_foreign_key(
                "fk_operational_tasks_leave_request_id",
                "leave_requests",
                ["leave_request_id"],
                ["id"],
                ondelete="RESTRICT",
            )
            batch_op.drop_constraint("ck_operational_tasks_valid_type", type_="check")
            batch_op.create_check_constraint(
                "ck_operational_tasks_valid_type",
                "task_type IN ('PROCUREMENT_APPROVAL', 'OPERATIONAL_TASK', 'LEAVE_APPROVAL')",
            )
            batch_op.drop_constraint("ck_operational_tasks_valid_domain", type_="check")
            batch_op.create_check_constraint(
                "ck_operational_tasks_valid_domain",
                "source_domain IN ('PROCUREMENT', 'OPERATIONS', 'HR')",
            )
            batch_op.drop_constraint("ck_operational_tasks_valid_role", type_="check")
            batch_op.create_check_constraint(
                "ck_operational_tasks_valid_role",
                "assigned_role IS NULL OR assigned_role IN ("
                "'employee', 'department_manager', 'procurement_officer', "
                "'finance_officer', 'hr_officer')",
            )
            batch_op.drop_constraint(
                "ck_operational_tasks_approval_projection", type_="check"
            )
            batch_op.create_check_constraint(
                "ck_operational_tasks_approval_projection",
                "(task_type != 'PROCUREMENT_APPROVAL') OR ("
                "source_domain = 'PROCUREMENT' AND "
                "approval_step_id IS NOT NULL AND "
                "purchase_request_id IS NOT NULL AND "
                "leave_request_id IS NULL AND "
                "source_entity_type = 'approval_step' AND "
                "source_entity_id = approval_step_id AND "
                "assigned_role IS NOT NULL AND "
                "assigned_user_id IS NULL)",
            )
            batch_op.create_check_constraint(
                "ck_operational_tasks_leave_projection",
                "(task_type != 'LEAVE_APPROVAL') OR ("
                "source_domain = 'HR' AND "
                "leave_request_id IS NOT NULL AND "
                "approval_step_id IS NULL AND "
                "purchase_request_id IS NULL AND "
                "source_entity_type = 'leave_request' AND "
                "source_entity_id = leave_request_id AND "
                "assigned_role IN ('department_manager', 'hr_officer'))",
            )
            batch_op.create_check_constraint(
                "ck_operational_tasks_non_leave_no_leave_req",
                "(task_type = 'LEAVE_APPROVAL') OR (leave_request_id IS NULL)",
            )
            batch_op.create_index("ix_operational_tasks_leave_req", ["leave_request_id"])

        op.create_index(
            "uq_operational_tasks_approval_step",
            "operational_tasks",
            ["approval_step_id"],
            unique=True,
            sqlite_where=sa.text("approval_step_id IS NOT NULL"),
            postgresql_where=sa.text("approval_step_id IS NOT NULL"),
        )
        op.create_index(
            "uq_operational_tasks_creator_idem",
            "operational_tasks",
            ["created_by_user_id", "create_idempotency_key"],
            unique=True,
            sqlite_where=sa.text("create_idempotency_key IS NOT NULL"),
            postgresql_where=sa.text("create_idempotency_key IS NOT NULL"),
        )
    else:
        op.add_column(
            "operational_tasks",
            sa.Column("leave_request_id", sa.Uuid(as_uuid=True), nullable=True),
        )
        op.create_foreign_key(
            "fk_operational_tasks_leave_request_id",
            "operational_tasks",
            "leave_requests",
            ["leave_request_id"],
            ["id"],
            ondelete="RESTRICT",
        )
        op.drop_constraint(
            "ck_operational_tasks_valid_type", "operational_tasks", type_="check"
        )
        op.create_check_constraint(
            "ck_operational_tasks_valid_type",
            "operational_tasks",
            "task_type IN ('PROCUREMENT_APPROVAL', 'OPERATIONAL_TASK', 'LEAVE_APPROVAL')",
        )
        op.drop_constraint(
            "ck_operational_tasks_valid_domain", "operational_tasks", type_="check"
        )
        op.create_check_constraint(
            "ck_operational_tasks_valid_domain",
            "operational_tasks",
            "source_domain IN ('PROCUREMENT', 'OPERATIONS', 'HR')",
        )
        op.drop_constraint(
            "ck_operational_tasks_valid_role", "operational_tasks", type_="check"
        )
        op.create_check_constraint(
            "ck_operational_tasks_valid_role",
            "operational_tasks",
            "assigned_role IS NULL OR assigned_role IN ("
            "'employee', 'department_manager', 'procurement_officer', "
            "'finance_officer', 'hr_officer')",
        )
        op.drop_constraint(
            "ck_operational_tasks_approval_projection", "operational_tasks", type_="check"
        )
        op.create_check_constraint(
            "ck_operational_tasks_approval_projection",
            "operational_tasks",
            "(task_type != 'PROCUREMENT_APPROVAL') OR ("
            "source_domain = 'PROCUREMENT' AND "
            "approval_step_id IS NOT NULL AND "
            "purchase_request_id IS NOT NULL AND "
            "leave_request_id IS NULL AND "
            "source_entity_type = 'approval_step' AND "
            "source_entity_id = approval_step_id AND "
            "assigned_role IS NOT NULL AND "
            "assigned_user_id IS NULL)",
        )
        op.create_check_constraint(
            "ck_operational_tasks_leave_projection",
            "operational_tasks",
            "(task_type != 'LEAVE_APPROVAL') OR ("
            "source_domain = 'HR' AND "
            "leave_request_id IS NOT NULL AND "
            "approval_step_id IS NULL AND "
            "purchase_request_id IS NULL AND "
            "source_entity_type = 'leave_request' AND "
            "source_entity_id = leave_request_id AND "
            "assigned_role IN ('department_manager', 'hr_officer'))",
        )
        op.create_check_constraint(
            "ck_operational_tasks_non_leave_no_leave_req",
            "operational_tasks",
            "(task_type = 'LEAVE_APPROVAL') OR (leave_request_id IS NULL)",
        )
        op.create_index(
            "ix_operational_tasks_leave_req", "operational_tasks", ["leave_request_id"]
        )

    op.create_index(
        "uq_operational_tasks_leave_active",
        "operational_tasks",
        ["leave_request_id", "assigned_role"],
        unique=True,
        sqlite_where=sa.text(
            "leave_request_id IS NOT NULL AND status IN ('OPEN', 'IN_PROGRESS', 'BLOCKED')"
        ),
        postgresql_where=sa.text(
            "leave_request_id IS NOT NULL AND status IN ('OPEN', 'IN_PROGRESS', 'BLOCKED')"
        ),
    )

    # 13. Extend notifications.ck_notifications_valid_domain with HR_LEAVE
    if dialect_name == "sqlite":
        op.execute("DROP INDEX IF EXISTS uq_notifications_recipient_dedup;")
        with op.batch_alter_table("notifications", recreate="always") as batch_op:
            batch_op.drop_constraint("ck_notifications_valid_domain", type_="check")
            batch_op.create_check_constraint(
                "ck_notifications_valid_domain",
                "source_domain IN ('PROCUREMENT_APPROVAL', 'OPERATIONAL_TASK', 'HR_LEAVE')",
            )
        op.create_index(
            "uq_notifications_recipient_dedup",
            "notifications",
            ["recipient_user_id", "dedup_key"],
            unique=True,
            sqlite_where=sa.text("dedup_key IS NOT NULL"),
            postgresql_where=sa.text("dedup_key IS NOT NULL"),
        )
    else:
        op.drop_constraint(
            "ck_notifications_valid_domain", "notifications", type_="check"
        )
        op.create_check_constraint(
            "ck_notifications_valid_domain",
            "notifications",
            "source_domain IN ('PROCUREMENT_APPROVAL', 'OPERATIONAL_TASK', 'HR_LEAVE')",
        )

    _assert_sqlite_fk_clean(bind, "post-upgrade")


def downgrade() -> None:
    bind = op.get_bind()
    dialect_name = bind.dialect.name
    _assert_sqlite_fk_clean(bind, "pre-downgrade")

    # Fail loudly before mutating anything if any HR user, data, or task/notif exists
    _assert_safe_downgrade(bind)

    # 1. Revert notifications domain check
    if dialect_name == "sqlite":
        op.execute("DROP INDEX IF EXISTS uq_notifications_recipient_dedup;")
        with op.batch_alter_table("notifications", recreate="always") as batch_op:
            batch_op.drop_constraint("ck_notifications_valid_domain", type_="check")
            batch_op.create_check_constraint(
                "ck_notifications_valid_domain",
                "source_domain IN ('PROCUREMENT_APPROVAL', 'OPERATIONAL_TASK')",
            )
        op.create_index(
            "uq_notifications_recipient_dedup",
            "notifications",
            ["recipient_user_id", "dedup_key"],
            unique=True,
            sqlite_where=sa.text("dedup_key IS NOT NULL"),
            postgresql_where=sa.text("dedup_key IS NOT NULL"),
        )
    else:
        op.drop_constraint(
            "ck_notifications_valid_domain", "notifications", type_="check"
        )
        op.create_check_constraint(
            "ck_notifications_valid_domain",
            "notifications",
            "source_domain IN ('PROCUREMENT_APPROVAL', 'OPERATIONAL_TASK')",
        )

    # 2. Revert operational_tasks
    op.drop_index("uq_operational_tasks_leave_active", table_name="operational_tasks")
    if dialect_name == "sqlite":
        op.execute("DROP INDEX IF EXISTS uq_operational_tasks_approval_step;")
        op.execute("DROP INDEX IF EXISTS uq_operational_tasks_creator_idem;")
        with op.batch_alter_table("operational_tasks", recreate="always") as batch_op:
            batch_op.drop_index("ix_operational_tasks_leave_req")
            batch_op.drop_constraint(
                "ck_operational_tasks_non_leave_no_leave_req", type_="check"
            )
            batch_op.drop_constraint(
                "ck_operational_tasks_leave_projection", type_="check"
            )
            batch_op.drop_constraint(
                "ck_operational_tasks_approval_projection", type_="check"
            )
            batch_op.create_check_constraint(
                "ck_operational_tasks_approval_projection",
                "(task_type != 'PROCUREMENT_APPROVAL') OR ("
                "source_domain = 'PROCUREMENT' AND "
                "approval_step_id IS NOT NULL AND "
                "purchase_request_id IS NOT NULL AND "
                "source_entity_type = 'approval_step' AND "
                "source_entity_id = approval_step_id AND "
                "assigned_role IS NOT NULL AND "
                "assigned_user_id IS NULL)",
            )
            batch_op.drop_constraint("ck_operational_tasks_valid_role", type_="check")
            batch_op.create_check_constraint(
                "ck_operational_tasks_valid_role",
                "assigned_role IS NULL OR assigned_role IN ("
                "'employee', 'department_manager', 'procurement_officer', 'finance_officer')",
            )
            batch_op.drop_constraint("ck_operational_tasks_valid_domain", type_="check")
            batch_op.create_check_constraint(
                "ck_operational_tasks_valid_domain",
                "source_domain IN ('PROCUREMENT', 'OPERATIONS')",
            )
            batch_op.drop_constraint("ck_operational_tasks_valid_type", type_="check")
            batch_op.create_check_constraint(
                "ck_operational_tasks_valid_type",
                "task_type IN ('PROCUREMENT_APPROVAL', 'OPERATIONAL_TASK')",
            )
            batch_op.drop_constraint(
                "fk_operational_tasks_leave_request_id", type_="foreignkey"
            )
            batch_op.drop_column("leave_request_id")

        op.create_index(
            "uq_operational_tasks_approval_step",
            "operational_tasks",
            ["approval_step_id"],
            unique=True,
            sqlite_where=sa.text("approval_step_id IS NOT NULL"),
            postgresql_where=sa.text("approval_step_id IS NOT NULL"),
        )
        op.create_index(
            "uq_operational_tasks_creator_idem",
            "operational_tasks",
            ["created_by_user_id", "create_idempotency_key"],
            unique=True,
            sqlite_where=sa.text("create_idempotency_key IS NOT NULL"),
            postgresql_where=sa.text("create_idempotency_key IS NOT NULL"),
        )
    else:
        op.drop_index("ix_operational_tasks_leave_req", table_name="operational_tasks")
        op.drop_constraint(
            "ck_operational_tasks_non_leave_no_leave_req",
            "operational_tasks",
            type_="check",
        )
        op.drop_constraint(
            "ck_operational_tasks_leave_projection", "operational_tasks", type_="check"
        )
        op.drop_constraint(
            "ck_operational_tasks_approval_projection",
            "operational_tasks",
            type_="check",
        )
        op.create_check_constraint(
            "ck_operational_tasks_approval_projection",
            "operational_tasks",
            "(task_type != 'PROCUREMENT_APPROVAL') OR ("
            "source_domain = 'PROCUREMENT' AND "
            "approval_step_id IS NOT NULL AND "
            "purchase_request_id IS NOT NULL AND "
            "source_entity_type = 'approval_step' AND "
            "source_entity_id = approval_step_id AND "
            "assigned_role IS NOT NULL AND "
            "assigned_user_id IS NULL)",
        )
        op.drop_constraint(
            "ck_operational_tasks_valid_role", "operational_tasks", type_="check"
        )
        op.create_check_constraint(
            "ck_operational_tasks_valid_role",
            "operational_tasks",
            "assigned_role IS NULL OR assigned_role IN ("
            "'employee', 'department_manager', 'procurement_officer', 'finance_officer')",
        )
        op.drop_constraint(
            "ck_operational_tasks_valid_domain", "operational_tasks", type_="check"
        )
        op.create_check_constraint(
            "ck_operational_tasks_valid_domain",
            "operational_tasks",
            "source_domain IN ('PROCUREMENT', 'OPERATIONS')",
        )
        op.drop_constraint(
            "ck_operational_tasks_valid_type", "operational_tasks", type_="check"
        )
        op.create_check_constraint(
            "ck_operational_tasks_valid_type",
            "operational_tasks",
            "task_type IN ('PROCUREMENT_APPROVAL', 'OPERATIONAL_TASK')",
        )
        op.drop_constraint(
            "fk_operational_tasks_leave_request_id",
            "operational_tasks",
            type_="foreignkey",
        )
        op.drop_column("operational_tasks", "leave_request_id")

    # 3. Drop HR immutability triggers and tables
    drop_phase6_hr_immutability(bind)
    for tbl in _HR_TABLES_FOR_SAFE_DOWNGRADE:
        op.drop_table(tbl)

    # 4. Revert users.ck_users_valid_role
    if dialect_name == "sqlite":
        with op.batch_alter_table("users", recreate="always") as batch_op:
            batch_op.drop_constraint("ck_users_valid_role", type_="check")
            batch_op.create_check_constraint(
                "ck_users_valid_role",
                "role IN ('employee', 'department_manager', 'procurement_officer', "
                "'finance_officer', 'system_admin')",
            )
    else:
        op.drop_constraint("ck_users_valid_role", "users", type_="check")
        op.create_check_constraint(
            "ck_users_valid_role",
            "users",
            "role IN ('employee', 'department_manager', 'procurement_officer', "
            "'finance_officer', 'system_admin')",
        )

    _assert_sqlite_fk_clean(bind, "post-downgrade")
