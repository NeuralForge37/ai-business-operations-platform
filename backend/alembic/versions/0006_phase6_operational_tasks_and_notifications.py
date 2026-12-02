"""Phase 6 Step 1A: operational tasks, immutable task events, and generalized notifications.

Revision ID: 0006_phase6_tasks_notif
Revises: 0005_phase5_policy_dept_scope
Create Date: 2026-12-01 18:05:00+00:00
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime

import sqlalchemy as sa
from alembic import op
from app.core.types import UTCDateTime, utc_now
from app.models.phase6_ddl import (
    drop_phase6_immutability,
    install_phase6_immutability,
)
from app.services.audit_service import canonical_json, compute_entry_hash

revision: str = "0006_phase6_tasks_notif"
down_revision: str | None = "0005_phase5_policy_dept_scope"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BACKFILL_TAG_FRAGMENT = '"backfilled_by_migration":"0006_phase6_tasks_notif"'


def _record_backfill_audit_entry(
    bind: sa.Connection,
    *,
    request_id: uuid.UUID,
    step_id: uuid.UUID,
    step_order: int,
    now: datetime,
) -> uuid.UUID:
    """Append a valid SHA-256 hash-chained audit entry if a legacy PENDING step lacks one."""
    audit_chain_state = sa.table(
        "audit_chain_state",
        sa.column("id", sa.Integer),
        sa.column("last_sequence_no", sa.BigInteger),
        sa.column("last_entry_hash", sa.String(64)),
        sa.column("updated_at", UTCDateTime),
    )
    audit_logs = sa.table(
        "audit_logs",
        sa.column("id", sa.Uuid(as_uuid=True)),
        sa.column("sequence_no", sa.BigInteger),
        sa.column("event_category", sa.String(32)),
        sa.column("event_type", sa.String(64)),
        sa.column("actor_type", sa.String(16)),
        sa.column("actor_id", sa.Uuid(as_uuid=True)),
        sa.column("actor_role", sa.String(32)),
        sa.column("entity_type", sa.String(64)),
        sa.column("entity_id", sa.String(64)),
        sa.column("correlation_id", sa.String(64)),
        sa.column("ip_address", sa.String(45)),
        sa.column("payload_json", sa.Text),
        sa.column("prev_hash", sa.String(64)),
        sa.column("entry_hash", sa.String(64)),
        sa.column("created_at", UTCDateTime),
    )

    state_stmt = sa.select(
        audit_chain_state.c.last_sequence_no,
        audit_chain_state.c.last_entry_hash,
    ).where(audit_chain_state.c.id == 1)
    if bind.dialect.name == "postgresql":
        state_stmt = state_stmt.with_for_update()
    state_row = bind.execute(state_stmt).one_or_none()
    if state_row is None:
        raise RuntimeError(
            "audit_chain_state singleton row (id=1) is missing during migration 0006 backfill."
        )

    next_seq = int(state_row.last_sequence_no) + 1
    prev_hash = str(state_row.last_entry_hash)
    entry_id = uuid.uuid4()
    correlation_id = f"migration-0006-{entry_id.hex[:12]}"
    payload_json = canonical_json(
        {
            "migration": revision,
            "approval_step_id": str(step_id),
            "step_order": step_order,
        }
    )
    entry_hash = compute_entry_hash(
        sequence_no=next_seq,
        event_category="BUSINESS_OPERATIONS",
        event_type="MIGRATION_0006_TASK_BACKFILL",
        actor_type="SYSTEM",
        actor_id=None,
        actor_role=None,
        entity_type="purchase_request",
        entity_id=str(request_id),
        correlation_id=correlation_id,
        ip_address=None,
        created_at=now,
        payload_json=payload_json,
        prev_hash=prev_hash,
    )
    bind.execute(
        sa.insert(audit_logs).values(
            id=entry_id,
            sequence_no=next_seq,
            event_category="BUSINESS_OPERATIONS",
            event_type="MIGRATION_0006_TASK_BACKFILL",
            actor_type="SYSTEM",
            actor_id=None,
            actor_role=None,
            entity_type="purchase_request",
            entity_id=str(request_id),
            correlation_id=correlation_id,
            ip_address=None,
            payload_json=payload_json,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
            created_at=now,
        )
    )
    bind.execute(
        sa.update(audit_chain_state)
        .where(audit_chain_state.c.id == 1)
        .values(
            last_sequence_no=next_seq,
            last_entry_hash=entry_hash,
            updated_at=now,
        )
    )
    return entry_id


def _backfill_pending_approval_steps(bind: sa.Connection) -> None:
    """Project pre-existing PENDING approval_steps into operational_tasks silently."""
    approval_steps = sa.table(
        "approval_steps",
        sa.column("id", sa.Uuid(as_uuid=True)),
        sa.column("workflow_id", sa.Uuid(as_uuid=True)),
        sa.column("request_id", sa.Uuid(as_uuid=True)),
        sa.column("step_order", sa.Integer),
        sa.column("required_role", sa.String(32)),
        sa.column("target_department_id", sa.Uuid(as_uuid=True)),
        sa.column("status", sa.String(32)),
        sa.column("activated_at", UTCDateTime),
        sa.column("created_at", UTCDateTime),
    )
    approval_workflows = sa.table(
        "approval_workflows",
        sa.column("id", sa.Uuid(as_uuid=True)),
        sa.column("status", sa.String(32)),
    )
    purchase_requests = sa.table(
        "purchase_requests",
        sa.column("id", sa.Uuid(as_uuid=True)),
        sa.column("request_number", sa.String(32)),
        sa.column("requester_id", sa.Uuid(as_uuid=True)),
        sa.column("department_id", sa.Uuid(as_uuid=True)),
        sa.column("title", sa.String(200)),
    )
    approval_events = sa.table(
        "approval_events",
        sa.column("id", sa.Uuid(as_uuid=True)),
        sa.column("workflow_id", sa.Uuid(as_uuid=True)),
        sa.column("step_id", sa.Uuid(as_uuid=True)),
        sa.column("audit_log_id", sa.Uuid(as_uuid=True)),
        sa.column("created_at", UTCDateTime),
    )
    audit_logs = sa.table(
        "audit_logs",
        sa.column("id", sa.Uuid(as_uuid=True)),
        sa.column("entity_id", sa.String(64)),
        sa.column("sequence_no", sa.BigInteger),
    )
    operational_tasks = sa.table(
        "operational_tasks",
        sa.column("id", sa.Uuid(as_uuid=True)),
        sa.column("task_type", sa.String(32)),
        sa.column("source_domain", sa.String(32)),
        sa.column("source_entity_type", sa.String(64)),
        sa.column("source_entity_id", sa.Uuid(as_uuid=True)),
        sa.column("approval_step_id", sa.Uuid(as_uuid=True)),
        sa.column("purchase_request_id", sa.Uuid(as_uuid=True)),
        sa.column("title", sa.String(200)),
        sa.column("description", sa.Text),
        sa.column("status", sa.String(32)),
        sa.column("resolution_code", sa.String(32)),
        sa.column("priority", sa.String(16)),
        sa.column("origin_department_id", sa.Uuid(as_uuid=True)),
        sa.column("assigned_department_id", sa.Uuid(as_uuid=True)),
        sa.column("assigned_user_id", sa.Uuid(as_uuid=True)),
        sa.column("assigned_role", sa.String(32)),
        sa.column("created_by_user_id", sa.Uuid(as_uuid=True)),
        sa.column("completed_by_user_id", sa.Uuid(as_uuid=True)),
        sa.column("due_at", UTCDateTime),
        sa.column("completed_at", UTCDateTime),
        sa.column("version", sa.Integer),
        sa.column("create_idempotency_key", sa.String(64)),
        sa.column("create_payload_hash", sa.String(64)),
        sa.column("created_at", UTCDateTime),
        sa.column("updated_at", UTCDateTime),
    )
    operational_task_events = sa.table(
        "operational_task_events",
        sa.column("id", sa.Uuid(as_uuid=True)),
        sa.column("task_id", sa.Uuid(as_uuid=True)),
        sa.column("event_type", sa.String(48)),
        sa.column("from_status", sa.String(32)),
        sa.column("to_status", sa.String(32)),
        sa.column("from_department_id", sa.Uuid(as_uuid=True)),
        sa.column("to_department_id", sa.Uuid(as_uuid=True)),
        sa.column("from_user_id", sa.Uuid(as_uuid=True)),
        sa.column("to_user_id", sa.Uuid(as_uuid=True)),
        sa.column("actor_id", sa.Uuid(as_uuid=True)),
        sa.column("actor_role", sa.String(32)),
        sa.column("audit_log_id", sa.Uuid(as_uuid=True)),
        sa.column("source_approval_event_id", sa.Uuid(as_uuid=True)),
        sa.column("idempotency_key", sa.String(64)),
        sa.column("payload_hash", sa.String(64)),
        sa.column("note_safe", sa.Text),
        sa.column("metadata_json", sa.Text),
        sa.column("created_at", UTCDateTime),
    )

    pending_rows = bind.execute(
        sa.select(
            approval_steps.c.id.label("step_id"),
            approval_steps.c.workflow_id,
            approval_steps.c.request_id,
            approval_steps.c.step_order,
            approval_steps.c.required_role,
            approval_steps.c.target_department_id,
            approval_steps.c.activated_at,
            approval_steps.c.created_at,
            purchase_requests.c.request_number,
            purchase_requests.c.requester_id,
            purchase_requests.c.department_id.label("origin_department_id"),
            purchase_requests.c.title.label("request_title"),
        )
        .select_from(
            approval_steps.join(
                approval_workflows,
                approval_steps.c.workflow_id == approval_workflows.c.id,
            ).join(
                purchase_requests,
                approval_steps.c.request_id == purchase_requests.c.id,
            )
        )
        .where(
            approval_steps.c.status == "PENDING",
            approval_workflows.c.status == "ACTIVE",
        )
        .order_by(approval_steps.c.created_at.asc(), approval_steps.c.id.asc())
    ).all()

    for row in pending_rows:
        step_id: uuid.UUID = row.step_id
        workflow_id: uuid.UUID = row.workflow_id
        request_id: uuid.UUID = row.request_id
        ts: datetime = row.activated_at or row.created_at or utc_now()

        # Resolve linked approval_event and audit_log_id (preferring exact step match)
        evt_match = bind.execute(
            sa.select(
                approval_events.c.id,
                approval_events.c.audit_log_id,
            )
            .where(
                approval_events.c.workflow_id == workflow_id,
                approval_events.c.audit_log_id.is_not(None),
            )
            .order_by(
                sa.case((approval_events.c.step_id == step_id, 0), else_=1),
                approval_events.c.created_at.desc(),
            )
            .limit(1)
        ).first()

        source_approval_event_id: uuid.UUID | None = None
        resolved_audit_log_id: uuid.UUID | None = None
        if evt_match is not None:
            source_approval_event_id = evt_match.id
            resolved_audit_log_id = evt_match.audit_log_id
        else:
            audit_row = bind.execute(
                sa.select(audit_logs.c.id)
                .where(audit_logs.c.entity_id == str(request_id))
                .order_by(audit_logs.c.sequence_no.desc())
                .limit(1)
            ).first()
            if audit_row is not None:
                resolved_audit_log_id = audit_row.id
            else:
                resolved_audit_log_id = _record_backfill_audit_entry(
                    bind,
                    request_id=request_id,
                    step_id=step_id,
                    step_order=int(row.step_order),
                    now=utc_now(),
                )

        task_id = uuid.uuid4()
        task_title = (
            f"Approval required: {row.request_number} (Step {row.step_order})"
        )[:200]
        bind.execute(
            sa.insert(operational_tasks).values(
                id=task_id,
                task_type="PROCUREMENT_APPROVAL",
                source_domain="PROCUREMENT",
                source_entity_type="approval_step",
                source_entity_id=step_id,
                approval_step_id=step_id,
                purchase_request_id=request_id,
                title=task_title,
                description=str(row.request_title),
                status="OPEN",
                resolution_code=None,
                priority="NORMAL",
                origin_department_id=row.origin_department_id,
                assigned_department_id=row.target_department_id,
                assigned_user_id=None,
                assigned_role=row.required_role,
                created_by_user_id=row.requester_id,
                completed_by_user_id=None,
                due_at=None,
                completed_at=None,
                version=1,
                create_idempotency_key=None,
                create_payload_hash=None,
                created_at=ts,
                updated_at=ts,
            )
        )
        bind.execute(
            sa.insert(operational_task_events).values(
                id=uuid.uuid4(),
                task_id=task_id,
                event_type="SYNCED_FROM_APPROVAL",
                from_status=None,
                to_status="OPEN",
                from_department_id=None,
                to_department_id=row.target_department_id,
                from_user_id=None,
                to_user_id=None,
                actor_id=None,
                actor_role=None,
                audit_log_id=resolved_audit_log_id,
                source_approval_event_id=source_approval_event_id,
                idempotency_key=None,
                payload_hash=None,
                note_safe=(
                    f"Backfilled active approval step {row.step_order} "
                    f"for {row.request_number} during migration 0006."
                ),
                metadata_json=canonical_json(
                    {
                        "backfilled_by_migration": revision,
                        "step_order": int(row.step_order),
                        "workflow_id": str(workflow_id),
                    }
                ),
                created_at=ts,
            )
        )


def _assert_safe_downgrade(bind: sa.Connection) -> None:
    """Abort downgrade explicitly if Phase 6 task or notification data would be lost."""
    unsafe_notif_count = int(
        bind.execute(
            sa.text(
                "SELECT COUNT(*) FROM notifications "
                "WHERE request_id IS NULL OR event_id IS NULL "
                "OR task_id IS NOT NULL OR task_event_id IS NOT NULL"
            )
        ).scalar_one()
    )
    if unsafe_notif_count > 0:
        raise RuntimeError(
            "Unsafe downgrade blocked for migration 0006: notifications contains "
            f"{unsafe_notif_count} Phase 6 task-linked or task-only notification row(s). "
            "No data was silently deleted."
        )

    non_backfill_tasks = int(
        bind.execute(
            sa.text(
                "SELECT COUNT(*) FROM operational_tasks "
                "WHERE task_type != 'PROCUREMENT_APPROVAL' "
                "OR status != 'OPEN' OR version != 1"
            )
        ).scalar_one()
    )
    if non_backfill_tasks > 0:
        raise RuntimeError(
            "Unsafe downgrade blocked for migration 0006: operational_tasks contains "
            f"{non_backfill_tasks} preserved operational or transitioned task row(s). "
            "No data was silently deleted."
        )

    non_backfill_events = int(
        bind.execute(
            sa.text(
                "SELECT COUNT(*) FROM operational_task_events "
                "WHERE event_type != 'SYNCED_FROM_APPROVAL' "
                "OR actor_id IS NOT NULL "
                "OR metadata_json NOT LIKE :tag"
            ),
            {"tag": f"%{_BACKFILL_TAG_FRAGMENT}%"},
        ).scalar_one()
    )
    if non_backfill_events > 0:
        raise RuntimeError(
            "Unsafe downgrade blocked for migration 0006: operational_task_events contains "
            f"{non_backfill_events} runtime task event row(s). "
            "No data was silently deleted."
        )

    untracked_tasks = int(
        bind.execute(
            sa.text(
                "SELECT COUNT(*) FROM operational_tasks t "
                "WHERE NOT EXISTS ("
                "  SELECT 1 FROM operational_task_events e "
                "  WHERE e.task_id = t.id "
                "    AND e.event_type = 'SYNCED_FROM_APPROVAL' "
                "    AND e.actor_id IS NULL "
                "    AND e.metadata_json LIKE :tag"
                ")"
            ),
            {"tag": f"%{_BACKFILL_TAG_FRAGMENT}%"},
        ).scalar_one()
    )
    if untracked_tasks > 0:
        raise RuntimeError(
            "Unsafe downgrade blocked for migration 0006: operational_tasks contains "
            f"{untracked_tasks} non-backfill task row(s). "
            "No data was silently deleted."
        )


def upgrade() -> None:
    bind = op.get_bind()
    dialect_name = bind.dialect.name

    # 1. operational_tasks
    op.create_table(
        "operational_tasks",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("task_type", sa.String(length=32), nullable=False),
        sa.Column("source_domain", sa.String(length=32), nullable=False),
        sa.Column("source_entity_type", sa.String(length=64), nullable=True),
        sa.Column("source_entity_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("approval_step_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("purchase_request_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="OPEN"),
        sa.Column("resolution_code", sa.String(length=32), nullable=True),
        sa.Column("priority", sa.String(length=16), nullable=False, server_default="NORMAL"),
        sa.Column("origin_department_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("assigned_department_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("assigned_user_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("assigned_role", sa.String(length=32), nullable=True),
        sa.Column("created_by_user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("completed_by_user_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("due_at", UTCDateTime(), nullable=True),
        sa.Column("completed_at", UTCDateTime(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("create_idempotency_key", sa.String(length=64), nullable=True),
        sa.Column("create_payload_hash", sa.String(length=64), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["approval_step_id"],
            ["approval_steps.id"],
            name="fk_operational_tasks_approval_step_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["purchase_request_id"],
            ["purchase_requests.id"],
            name="fk_operational_tasks_purchase_request_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["origin_department_id"],
            ["departments.id"],
            name="fk_operational_tasks_origin_dept_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["assigned_department_id"],
            ["departments.id"],
            name="fk_operational_tasks_assigned_dept_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["assigned_user_id"],
            ["users.id"],
            name="fk_operational_tasks_assigned_user_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"],
            ["users.id"],
            name="fk_operational_tasks_created_by_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["completed_by_user_id"],
            ["users.id"],
            name="fk_operational_tasks_completed_by_id",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "task_type IN ('PROCUREMENT_APPROVAL', 'OPERATIONAL_TASK')",
            name="ck_operational_tasks_valid_type",
        ),
        sa.CheckConstraint(
            "source_domain IN ('PROCUREMENT', 'OPERATIONS')",
            name="ck_operational_tasks_valid_domain",
        ),
        sa.CheckConstraint(
            "status IN ('OPEN', 'IN_PROGRESS', 'BLOCKED', 'COMPLETED', 'CANCELLED')",
            name="ck_operational_tasks_valid_status",
        ),
        sa.CheckConstraint(
            "resolution_code IS NULL OR resolution_code IN ("
            "'APPROVED', 'REJECTED', 'REVISION_REQUESTED', "
            "'CANCELLED_BY_REQUESTER', 'INVALIDATED', "
            "'MANUAL_COMPLETED', 'MANUAL_CANCELLED')",
            name="ck_operational_tasks_valid_resolution",
        ),
        sa.CheckConstraint(
            "priority IN ('LOW', 'NORMAL', 'HIGH', 'URGENT')",
            name="ck_operational_tasks_valid_priority",
        ),
        sa.CheckConstraint(
            "assigned_role IS NULL OR assigned_role IN ("
            "'employee', 'department_manager', 'procurement_officer', 'finance_officer')",
            name="ck_operational_tasks_valid_role",
        ),
        sa.CheckConstraint(
            "(task_type != 'PROCUREMENT_APPROVAL') OR ("
            "source_domain = 'PROCUREMENT' AND "
            "approval_step_id IS NOT NULL AND "
            "purchase_request_id IS NOT NULL AND "
            "source_entity_type = 'approval_step' AND "
            "source_entity_id = approval_step_id AND "
            "assigned_role IS NOT NULL AND "
            "assigned_user_id IS NULL"
            ")",
            name="ck_operational_tasks_approval_projection",
        ),
        sa.CheckConstraint(
            "(task_type = 'PROCUREMENT_APPROVAL') OR (approval_step_id IS NULL)",
            name="ck_operational_tasks_non_approval_no_step",
        ),
        sa.CheckConstraint(
            "(source_entity_type IS NULL AND source_entity_id IS NULL) OR "
            "(source_entity_type IS NOT NULL AND source_entity_id IS NOT NULL)",
            name="ck_operational_tasks_source_pair",
        ),
        sa.CheckConstraint(
            "(status IN ('COMPLETED', 'CANCELLED') AND completed_at IS NOT NULL "
            "AND resolution_code IS NOT NULL) OR "
            "(status NOT IN ('COMPLETED', 'CANCELLED') AND completed_at IS NULL "
            "AND resolution_code IS NULL)",
            name="ck_operational_tasks_completion_state",
        ),
        sa.CheckConstraint("version >= 1", name="ck_operational_tasks_version_pos"),
    )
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
    op.create_index(
        "ix_operational_tasks_inbox_user",
        "operational_tasks",
        ["assigned_user_id", "status", "due_at"],
    )
    op.create_index(
        "ix_operational_tasks_inbox_dept_role",
        "operational_tasks",
        ["assigned_department_id", "assigned_role", "status", "due_at"],
    )
    op.create_index(
        "ix_operational_tasks_status_due",
        "operational_tasks",
        ["status", "due_at"],
    )
    op.create_index(
        "ix_operational_tasks_purchase_req",
        "operational_tasks",
        ["purchase_request_id"],
    )
    op.create_index(
        "ix_operational_tasks_origin_dept",
        "operational_tasks",
        ["origin_department_id"],
    )

    # 2. operational_task_events (immutable append-only)
    op.create_table(
        "operational_task_events",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("task_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("event_type", sa.String(length=48), nullable=False),
        sa.Column("from_status", sa.String(length=32), nullable=True),
        sa.Column("to_status", sa.String(length=32), nullable=False),
        sa.Column("from_department_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("to_department_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("from_user_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("to_user_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("actor_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("actor_role", sa.String(length=32), nullable=True),
        sa.Column("audit_log_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("source_approval_event_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("idempotency_key", sa.String(length=64), nullable=True),
        sa.Column("payload_hash", sa.String(length=64), nullable=True),
        sa.Column("note_safe", sa.Text(), nullable=True),
        sa.Column("metadata_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["operational_tasks.id"],
            name="fk_task_events_task_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["from_department_id"],
            ["departments.id"],
            name="fk_task_events_from_dept_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["to_department_id"],
            ["departments.id"],
            name="fk_task_events_to_dept_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["from_user_id"],
            ["users.id"],
            name="fk_task_events_from_user_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["to_user_id"],
            ["users.id"],
            name="fk_task_events_to_user_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name="fk_task_events_actor_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["audit_log_id"],
            ["audit_logs.id"],
            name="fk_task_events_audit_log_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["source_approval_event_id"],
            ["approval_events.id"],
            name="fk_task_events_source_approval_event_id",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "event_type IN ("
            "'TASK_CREATED', 'STATUS_CHANGED', 'ASSIGNED', 'HANDED_OFF', "
            "'PRIORITY_CHANGED', 'DUE_DATE_CHANGED', 'SYNCED_FROM_APPROVAL', "
            "'COMPLETED', 'CANCELLED')",
            name="ck_task_events_valid_type",
        ),
        sa.CheckConstraint(
            "from_status IS NULL OR from_status IN ("
            "'OPEN', 'IN_PROGRESS', 'BLOCKED', 'COMPLETED', 'CANCELLED')",
            name="ck_task_events_valid_from_status",
        ),
        sa.CheckConstraint(
            "to_status IN ('OPEN', 'IN_PROGRESS', 'BLOCKED', 'COMPLETED', 'CANCELLED')",
            name="ck_task_events_valid_to_status",
        ),
    )
    op.create_index(
        "ix_task_events_task_created",
        "operational_task_events",
        ["task_id", "created_at"],
    )
    op.create_index(
        "ix_task_events_audit_log_id",
        "operational_task_events",
        ["audit_log_id"],
    )
    op.create_index(
        "uq_task_events_idem",
        "operational_task_events",
        ["task_id", "event_type", "idempotency_key"],
        unique=True,
        sqlite_where=sa.text("idempotency_key IS NOT NULL"),
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "uq_task_events_approval_evt",
        "operational_task_events",
        ["task_id", "source_approval_event_id"],
        unique=True,
        sqlite_where=sa.text("source_approval_event_id IS NOT NULL"),
        postgresql_where=sa.text("source_approval_event_id IS NOT NULL"),
    )

    install_phase6_immutability(bind)

    # 3. Generalize notifications (backward-compatible with Phase 4)
    if dialect_name == "sqlite":
        with op.batch_alter_table("notifications", recreate="always") as batch_op:
            batch_op.alter_column(
                "request_id", existing_type=sa.Uuid(as_uuid=True), nullable=True
            )
            batch_op.alter_column(
                "event_id", existing_type=sa.Uuid(as_uuid=True), nullable=True
            )
            batch_op.add_column(
                sa.Column(
                    "source_domain",
                    sa.String(length=32),
                    nullable=False,
                    server_default="PROCUREMENT_APPROVAL",
                )
            )
            batch_op.add_column(
                sa.Column("task_id", sa.Uuid(as_uuid=True), nullable=True)
            )
            batch_op.add_column(
                sa.Column("task_event_id", sa.Uuid(as_uuid=True), nullable=True)
            )
            batch_op.add_column(
                sa.Column("dedup_key", sa.String(length=128), nullable=True)
            )
            batch_op.create_foreign_key(
                "fk_notifications_task_id",
                "operational_tasks",
                ["task_id"],
                ["id"],
                ondelete="RESTRICT",
            )
            batch_op.create_foreign_key(
                "fk_notifications_task_event_id",
                "operational_task_events",
                ["task_event_id"],
                ["id"],
                ondelete="RESTRICT",
            )
            batch_op.create_check_constraint(
                "ck_notifications_valid_domain",
                "source_domain IN ('PROCUREMENT_APPROVAL', 'OPERATIONAL_TASK')",
            )
            batch_op.create_check_constraint(
                "ck_notifications_anchor",
                "(request_id IS NOT NULL AND event_id IS NOT NULL) OR "
                "(task_id IS NOT NULL AND task_event_id IS NOT NULL)",
            )
            batch_op.create_index("ix_notifications_task_id", ["task_id"])
    else:
        op.alter_column(
            "notifications",
            "request_id",
            existing_type=sa.Uuid(as_uuid=True),
            nullable=True,
        )
        op.alter_column(
            "notifications",
            "event_id",
            existing_type=sa.Uuid(as_uuid=True),
            nullable=True,
        )
        op.add_column(
            "notifications",
            sa.Column(
                "source_domain",
                sa.String(length=32),
                nullable=False,
                server_default="PROCUREMENT_APPROVAL",
            ),
        )
        op.add_column(
            "notifications",
            sa.Column("task_id", sa.Uuid(as_uuid=True), nullable=True),
        )
        op.add_column(
            "notifications",
            sa.Column("task_event_id", sa.Uuid(as_uuid=True), nullable=True),
        )
        op.add_column(
            "notifications",
            sa.Column("dedup_key", sa.String(length=128), nullable=True),
        )
        op.create_foreign_key(
            "fk_notifications_task_id",
            "notifications",
            "operational_tasks",
            ["task_id"],
            ["id"],
            ondelete="RESTRICT",
        )
        op.create_foreign_key(
            "fk_notifications_task_event_id",
            "notifications",
            "operational_task_events",
            ["task_event_id"],
            ["id"],
            ondelete="RESTRICT",
        )
        op.create_check_constraint(
            "ck_notifications_valid_domain",
            "notifications",
            "source_domain IN ('PROCUREMENT_APPROVAL', 'OPERATIONAL_TASK')",
        )
        op.create_check_constraint(
            "ck_notifications_anchor",
            "notifications",
            "(request_id IS NOT NULL AND event_id IS NOT NULL) OR "
            "(task_id IS NOT NULL AND task_event_id IS NOT NULL)",
        )
        op.create_index("ix_notifications_task_id", "notifications", ["task_id"])

    op.create_index(
        "uq_notifications_recipient_dedup",
        "notifications",
        ["recipient_user_id", "dedup_key"],
        unique=True,
        sqlite_where=sa.text("dedup_key IS NOT NULL"),
        postgresql_where=sa.text("dedup_key IS NOT NULL"),
    )

    # 4. Backfill pre-existing PENDING approval steps into operational_tasks (no notifications)
    _backfill_pending_approval_steps(bind)


def downgrade() -> None:
    bind = op.get_bind()
    dialect_name = bind.dialect.name

    # Fail loudly if any preserved Phase 6 task/event/notification data exists
    _assert_safe_downgrade(bind)

    op.drop_index("uq_notifications_recipient_dedup", table_name="notifications")

    if dialect_name == "sqlite":
        with op.batch_alter_table("notifications", recreate="always") as batch_op:
            batch_op.drop_index("ix_notifications_task_id")
            batch_op.drop_constraint("ck_notifications_anchor", type_="check")
            batch_op.drop_constraint("ck_notifications_valid_domain", type_="check")
            batch_op.drop_constraint("fk_notifications_task_event_id", type_="foreignkey")
            batch_op.drop_constraint("fk_notifications_task_id", type_="foreignkey")
            batch_op.drop_column("dedup_key")
            batch_op.drop_column("task_event_id")
            batch_op.drop_column("task_id")
            batch_op.drop_column("source_domain")
            batch_op.alter_column(
                "request_id", existing_type=sa.Uuid(as_uuid=True), nullable=False
            )
            batch_op.alter_column(
                "event_id", existing_type=sa.Uuid(as_uuid=True), nullable=False
            )
    else:
        op.drop_index("ix_notifications_task_id", table_name="notifications")
        op.drop_constraint("ck_notifications_anchor", "notifications", type_="check")
        op.drop_constraint("ck_notifications_valid_domain", "notifications", type_="check")
        op.drop_constraint(
            "fk_notifications_task_event_id", "notifications", type_="foreignkey"
        )
        op.drop_constraint("fk_notifications_task_id", "notifications", type_="foreignkey")
        op.drop_column("notifications", "dedup_key")
        op.drop_column("notifications", "task_event_id")
        op.drop_column("notifications", "task_id")
        op.drop_column("notifications", "source_domain")
        op.alter_column(
            "notifications",
            "request_id",
            existing_type=sa.Uuid(as_uuid=True),
            nullable=False,
        )
        op.alter_column(
            "notifications",
            "event_id",
            existing_type=sa.Uuid(as_uuid=True),
            nullable=False,
        )

    drop_phase6_immutability(bind)
    op.drop_table("operational_task_events")
    op.drop_table("operational_tasks")
