"""Phase 4 approval workflows, steps, immutable decisions/events, and notifications.

Revision ID: 0003_phase4_approvals
Revises: 0002_phase3_procurement
Create Date: 2026-11-30 04:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.types import ExactDecimal, UTCDateTime

revision: str = "0003_phase4_approvals"
down_revision: str | None = "0002_phase3_procurement"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Extend purchase_requests with ANALYZING state and lifecycle timestamps
    with op.batch_alter_table("purchase_requests") as batch_op:
        batch_op.drop_constraint("ck_purchase_requests_status", type_="check")
        batch_op.add_column(sa.Column("submitted_at", UTCDateTime(), nullable=True))
        batch_op.add_column(sa.Column("finalized_at", UTCDateTime(), nullable=True))
        batch_op.create_check_constraint(
            "ck_purchase_requests_status",
            "status IN ('DRAFT', 'SUBMITTED', 'ANALYZING', 'IN_REVIEW', "
            "'NEEDS_REVISION', 'APPROVED', 'REJECTED', 'CANCELLED')",
        )

    # 2. approval_workflows
    op.create_table(
        "approval_workflows",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("request_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("cycle_no", sa.Integer(), nullable=False),
        sa.Column("evaluation_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("request_version_at_submit", sa.Integer(), nullable=False),
        sa.Column("current_request_version", sa.Integer(), nullable=False),
        sa.Column("documents_digest_at_submit", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("current_step_order", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("total_steps", sa.Integer(), nullable=False),
        sa.Column("chain_snapshot_json", sa.Text(), nullable=False),
        sa.Column("reserved_budget_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("reserved_amount", ExactDecimal(14, 2), nullable=True),
        sa.Column("reservation_status", sa.String(length=16), nullable=False),
        sa.Column("reserved_at", UTCDateTime(), nullable=True),
        sa.Column("released_at", UTCDateTime(), nullable=True),
        sa.Column("release_reason", sa.Text(), nullable=True),
        sa.Column("release_idempotency_key", sa.String(length=64), nullable=True),
        sa.Column("release_payload_hash", sa.String(length=64), nullable=True),
        sa.Column("started_by", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("started_at", UTCDateTime(), nullable=False),
        sa.Column("completed_at", UTCDateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["purchase_requests.id"],
            name="fk_approval_workflows_request_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["evaluation_id"],
            ["rule_evaluations.id"],
            name="fk_approval_workflows_evaluation_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["reserved_budget_id"],
            ["department_budgets.id"],
            name="fk_approval_workflows_budget_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["started_by"],
            ["users.id"],
            name="fk_approval_workflows_started_by",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("request_id", "cycle_no", name="uq_approval_workflows_req_cycle"),
        sa.CheckConstraint("cycle_no >= 1", name="ck_approval_workflows_cycle_pos"),
        sa.CheckConstraint(
            "current_step_order >= 1", name="ck_approval_workflows_step_order_pos"
        ),
        sa.CheckConstraint("total_steps >= 1", name="ck_approval_workflows_total_steps_pos"),
        sa.CheckConstraint(
            "current_request_version >= request_version_at_submit",
            name="ck_approval_workflows_version_monotonic",
        ),
        sa.CheckConstraint(
            "status IN ('ACTIVE', 'APPROVED', 'REJECTED', 'REVISION_REQUESTED', 'CANCELLED')",
            name="ck_approval_workflows_valid_status",
        ),
        sa.CheckConstraint(
            "reservation_status IN ('NONE', 'COMMITTED', 'RELEASED')",
            name="ck_approval_workflows_valid_reservation_status",
        ),
    )
    op.create_index("ix_approval_workflows_request_id", "approval_workflows", ["request_id"])
    op.create_index("ix_approval_workflows_status", "approval_workflows", ["status"])
    op.create_index(
        "uq_approval_workflows_single_active",
        "approval_workflows",
        ["request_id"],
        unique=True,
        sqlite_where=sa.text("status = 'ACTIVE'"),
        postgresql_where=sa.text("status = 'ACTIVE'"),
    )

    # 3. approval_steps
    op.create_table(
        "approval_steps",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("workflow_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("request_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("step_order", sa.Integer(), nullable=False),
        sa.Column("required_role", sa.String(length=32), nullable=False),
        sa.Column("target_department_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column(
            "is_final_step", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("activated_at", UTCDateTime(), nullable=True),
        sa.Column("decided_at", UTCDateTime(), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["workflow_id"],
            ["approval_workflows.id"],
            name="fk_approval_steps_workflow_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["purchase_requests.id"],
            name="fk_approval_steps_request_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["target_department_id"],
            ["departments.id"],
            name="fk_approval_steps_dept_id",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "workflow_id", "step_order", name="uq_approval_steps_workflow_order"
        ),
        sa.CheckConstraint("step_order >= 1", name="ck_approval_steps_order_pos"),
        sa.CheckConstraint(
            "required_role IN ('department_manager', 'procurement_officer', 'finance_officer')",
            name="ck_approval_steps_valid_role",
        ),
        sa.CheckConstraint(
            "status IN ('WAITING', 'PENDING', 'APPROVED', 'REJECTED', "
            "'REVISION_REQUESTED', 'INVALIDATED', 'CANCELLED')",
            name="ck_approval_steps_valid_status",
        ),
    )
    op.create_index("ix_approval_steps_workflow_id", "approval_steps", ["workflow_id"])
    op.create_index("ix_approval_steps_request_id", "approval_steps", ["request_id"])
    op.create_index(
        "uq_approval_steps_single_pending",
        "approval_steps",
        ["workflow_id"],
        unique=True,
        sqlite_where=sa.text("status = 'PENDING'"),
        postgresql_where=sa.text("status = 'PENDING'"),
    )
    op.create_index(
        "ix_approval_steps_inbox",
        "approval_steps",
        ["status", "required_role", "target_department_id"],
    )

    # 4. approval_decisions (immutable)
    op.create_table(
        "approval_decisions",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("workflow_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("step_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("request_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("evaluation_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("decided_by", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("actor_role_at_decision", sa.String(length=32), nullable=False),
        sa.Column("decision", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("request_version", sa.Integer(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=64), nullable=True),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column("budget_reserved_amount", ExactDecimal(14, 2), nullable=True),
        sa.Column("decided_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["workflow_id"],
            ["approval_workflows.id"],
            name="fk_approval_decisions_workflow_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["step_id"],
            ["approval_steps.id"],
            name="fk_approval_decisions_step_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["purchase_requests.id"],
            name="fk_approval_decisions_request_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["evaluation_id"],
            ["rule_evaluations.id"],
            name="fk_approval_decisions_evaluation_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["decided_by"],
            ["users.id"],
            name="fk_approval_decisions_decided_by",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("step_id", name="uq_approval_decisions_step_id"),
        sa.UniqueConstraint(
            "workflow_id", "decided_by", name="uq_approval_decisions_workflow_actor"
        ),
        sa.CheckConstraint(
            "actor_role_at_decision IN "
            "('department_manager', 'procurement_officer', 'finance_officer')",
            name="ck_approval_decisions_valid_role",
        ),
        sa.CheckConstraint(
            "decision IN ('APPROVE', 'REJECT', 'REQUEST_REVISION')",
            name="ck_approval_decisions_valid_decision",
        ),
    )
    op.create_index("ix_approval_decisions_workflow_id", "approval_decisions", ["workflow_id"])
    op.create_index("ix_approval_decisions_request_id", "approval_decisions", ["request_id"])
    op.create_index("ix_approval_decisions_decided_by", "approval_decisions", ["decided_by"])
    op.create_index(
        "uq_approval_decisions_step_idem",
        "approval_decisions",
        ["step_id", "idempotency_key"],
        unique=True,
        sqlite_where=sa.text("idempotency_key IS NOT NULL"),
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )

    # 5. approval_events (immutable)
    op.create_table(
        "approval_events",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("request_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("workflow_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("step_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("from_status", sa.String(length=32), nullable=True),
        sa.Column("to_status", sa.String(length=32), nullable=False),
        sa.Column("actor_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("actor_role", sa.String(length=32), nullable=True),
        sa.Column("audit_log_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("idempotency_key", sa.String(length=64), nullable=True),
        sa.Column("payload_hash", sa.String(length=64), nullable=True),
        sa.Column("metadata_json", sa.Text(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["purchase_requests.id"],
            name="fk_approval_events_request_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["workflow_id"],
            ["approval_workflows.id"],
            name="fk_approval_events_workflow_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["step_id"],
            ["approval_steps.id"],
            name="fk_approval_events_step_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name="fk_approval_events_actor_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["audit_log_id"],
            ["audit_logs.id"],
            name="fk_approval_events_audit_log_id",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_approval_events_request_id", "approval_events", ["request_id"])
    op.create_index("ix_approval_events_event_type", "approval_events", ["event_type"])
    op.create_index(
        "ix_approval_events_request_created",
        "approval_events",
        ["request_id", "created_at"],
    )
    op.create_index(
        "uq_approval_events_req_type_idem",
        "approval_events",
        ["request_id", "event_type", "idempotency_key"],
        unique=True,
        sqlite_where=sa.text("idempotency_key IS NOT NULL"),
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )

    # 6. notifications
    op.create_table(
        "notifications",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("recipient_user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("request_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("event_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("notification_type", sa.String(length=64), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("body_safe", sa.Text(), nullable=False),
        sa.Column("is_read", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("read_at", UTCDateTime(), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["recipient_user_id"],
            ["users.id"],
            name="fk_notifications_recipient_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["purchase_requests.id"],
            name="fk_notifications_request_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["event_id"],
            ["approval_events.id"],
            name="fk_notifications_event_id",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_notifications_recipient_user_id", "notifications", ["recipient_user_id"])
    op.create_index("ix_notifications_request_id", "notifications", ["request_id"])
    op.create_index(
        "ix_notifications_recipient_unread",
        "notifications",
        ["recipient_user_id", "is_read", "created_at"],
    )

    # 7. Database-level immutability triggers for approval_decisions and approval_events
    dialect_name = op.get_bind().dialect.name
    if dialect_name == "sqlite":
        op.execute(
            """
            CREATE TRIGGER trg_approval_decisions_prevent_update
            BEFORE UPDATE ON approval_decisions
            BEGIN
                SELECT RAISE(ABORT, 'approval_decisions is immutable: UPDATE is forbidden');
            END;
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_approval_decisions_prevent_delete
            BEFORE DELETE ON approval_decisions
            BEGIN
                SELECT RAISE(ABORT, 'approval_decisions is immutable: DELETE is forbidden');
            END;
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_approval_events_prevent_update
            BEFORE UPDATE ON approval_events
            BEGIN
                SELECT RAISE(ABORT, 'approval_events is immutable: UPDATE is forbidden');
            END;
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_approval_events_prevent_delete
            BEFORE DELETE ON approval_events
            BEGIN
                SELECT RAISE(ABORT, 'approval_events is immutable: DELETE is forbidden');
            END;
            """
        )
    elif dialect_name == "postgresql":
        op.execute(
            """
            CREATE OR REPLACE FUNCTION fn_phase4_append_only_immutable()
            RETURNS TRIGGER AS $$
            BEGIN
                RAISE EXCEPTION '% is immutable: % is forbidden', TG_TABLE_NAME, TG_OP;
            END;
            $$ LANGUAGE plpgsql;
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_approval_decisions_prevent_update_delete
            BEFORE UPDATE OR DELETE ON approval_decisions
            FOR EACH ROW
            EXECUTE FUNCTION fn_phase4_append_only_immutable();
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_approval_events_prevent_update_delete
            BEFORE UPDATE OR DELETE ON approval_events
            FOR EACH ROW
            EXECUTE FUNCTION fn_phase4_append_only_immutable();
            """
        )


def downgrade() -> None:
    dialect_name = op.get_bind().dialect.name
    if dialect_name == "sqlite":
        op.execute("DROP TRIGGER IF EXISTS trg_approval_events_prevent_update;")
        op.execute("DROP TRIGGER IF EXISTS trg_approval_events_prevent_delete;")
        op.execute("DROP TRIGGER IF EXISTS trg_approval_decisions_prevent_update;")
        op.execute("DROP TRIGGER IF EXISTS trg_approval_decisions_prevent_delete;")
    elif dialect_name == "postgresql":
        op.execute(
            "DROP TRIGGER IF EXISTS trg_approval_events_prevent_update_delete "
            "ON approval_events;"
        )
        op.execute(
            "DROP TRIGGER IF EXISTS trg_approval_decisions_prevent_update_delete "
            "ON approval_decisions;"
        )
        op.execute("DROP FUNCTION IF EXISTS fn_phase4_append_only_immutable();")

    op.drop_table("notifications")
    op.drop_table("approval_events")
    op.drop_table("approval_decisions")
    op.drop_table("approval_steps")
    op.drop_table("approval_workflows")

    with op.batch_alter_table("purchase_requests") as batch_op:
        batch_op.drop_constraint("ck_purchase_requests_status", type_="check")
        batch_op.drop_column("finalized_at")
        batch_op.drop_column("submitted_at")
        batch_op.create_check_constraint(
            "ck_purchase_requests_status",
            "status IN ('DRAFT', 'SUBMITTED', 'IN_REVIEW', 'NEEDS_REVISION', "
            "'APPROVED', 'REJECTED', 'CANCELLED')",
        )
