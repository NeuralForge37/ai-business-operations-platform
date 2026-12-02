"""Phase 2 core tables, RBAC schema, refresh sessions, and immutable audit chain.

Revision ID: 0001_phase2_core
Revises: None
Create Date: 2026-11-30 00:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.database import AUDIT_GENESIS_HASH
from app.core.types import UTCDateTime, utc_now

revision: str = "0001_phase2_core"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. departments (strictly acyclic DAG; no manager_user_id FK)
    op.create_table(
        "departments",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("cost_center", sa.String(length=32), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.UniqueConstraint("code", name="uq_departments_code"),
    )
    op.create_index("ix_departments_code", "departments", ["code"], unique=True)

    # 2. users
    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("full_name", sa.String(length=150), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column("department_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("token_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "failed_login_attempts", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.Column("locked_until", UTCDateTime(), nullable=True),
        sa.Column("last_login_at", UTCDateTime(), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["department_id"],
            ["departments.id"],
            name="fk_users_department_id_departments",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "role IN ('employee', 'department_manager', 'procurement_officer', "
            "'finance_officer', 'system_admin')",
            name="ck_users_valid_role",
        ),
        sa.UniqueConstraint("email", name="uq_users_email"),
    )
    op.create_index("ix_users_email", "users", ["email"], unique=True)
    op.create_index("ix_users_department_id", "users", ["department_id"], unique=False)

    # 3. refresh_sessions
    op.create_table(
        "refresh_sessions",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("token_family_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", UTCDateTime(), nullable=False),
        sa.Column("revoked_at", UTCDateTime(), nullable=True),
        sa.Column("revoked_reason", sa.String(length=64), nullable=True),
        sa.Column("replaced_by_session_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("ip_address", sa.String(length=45), nullable=True),
        sa.Column("user_agent", sa.String(length=255), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_refresh_sessions_user_id_users",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["replaced_by_session_id"],
            ["refresh_sessions.id"],
            name="fk_refresh_sessions_replaced_by",
            ondelete="SET NULL",
        ),
        sa.UniqueConstraint("token_hash", name="uq_refresh_sessions_token_hash"),
    )
    op.create_index(
        "ix_refresh_sessions_user_id", "refresh_sessions", ["user_id"], unique=False
    )
    op.create_index(
        "ix_refresh_sessions_token_family_id",
        "refresh_sessions",
        ["token_family_id"],
        unique=False,
    )

    # 4. audit_chain_state (single-row serializer)
    op.create_table(
        "audit_chain_state",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column(
            "last_sequence_no", sa.BigInteger(), nullable=False, server_default="0"
        ),
        sa.Column("last_entry_hash", sa.String(length=64), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_audit_chain_singleton"),
    )

    audit_chain_table = sa.table(
        "audit_chain_state",
        sa.column("id", sa.Integer()),
        sa.column("last_sequence_no", sa.BigInteger()),
        sa.column("last_entry_hash", sa.String(length=64)),
        sa.column("updated_at", UTCDateTime()),
    )
    op.bulk_insert(
        audit_chain_table,
        [
            {
                "id": 1,
                "last_sequence_no": 0,
                "last_entry_hash": AUDIT_GENESIS_HASH,
                "updated_at": utc_now(),
            }
        ],
    )

    # 5. audit_logs (append-only hash-chained ledger)
    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("sequence_no", sa.BigInteger(), nullable=False),
        sa.Column("event_category", sa.String(length=32), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("actor_type", sa.String(length=16), nullable=False),
        sa.Column("actor_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("actor_role", sa.String(length=32), nullable=True),
        sa.Column("entity_type", sa.String(length=64), nullable=False),
        sa.Column("entity_id", sa.String(length=64), nullable=False),
        sa.Column("correlation_id", sa.String(length=64), nullable=False),
        sa.Column("ip_address", sa.String(length=45), nullable=True),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("prev_hash", sa.String(length=64), nullable=False),
        sa.Column("entry_hash", sa.String(length=64), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name="fk_audit_logs_actor_id_users",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "event_category IN ('AUTH_SECURITY', 'IDENTITY_ADMIN', 'BUSINESS_OPERATIONS')",
            name="ck_audit_event_category",
        ),
        sa.CheckConstraint(
            "actor_type IN ('USER', 'SYSTEM')",
            name="ck_audit_actor_type",
        ),
        sa.UniqueConstraint("sequence_no", name="uq_audit_logs_sequence_no"),
        sa.UniqueConstraint("entry_hash", name="uq_audit_logs_entry_hash"),
    )
    op.create_index(
        "ix_audit_logs_sequence_no", "audit_logs", ["sequence_no"], unique=True
    )
    op.create_index(
        "ix_audit_logs_event_category", "audit_logs", ["event_category"], unique=False
    )
    op.create_index(
        "ix_audit_logs_event_type", "audit_logs", ["event_type"], unique=False
    )
    op.create_index("ix_audit_logs_actor_id", "audit_logs", ["actor_id"], unique=False)
    op.create_index(
        "ix_audit_logs_entity_type", "audit_logs", ["entity_type"], unique=False
    )
    op.create_index(
        "ix_audit_logs_entity_id", "audit_logs", ["entity_id"], unique=False
    )
    op.create_index(
        "ix_audit_logs_correlation_id", "audit_logs", ["correlation_id"], unique=False
    )
    op.create_index(
        "ix_audit_logs_created_at", "audit_logs", ["created_at"], unique=False
    )

    # Dialect-specific DB immutability triggers on audit_logs
    dialect_name = op.get_bind().dialect.name
    if dialect_name == "sqlite":
        op.execute(
            """
            CREATE TRIGGER trg_audit_logs_prevent_update
            BEFORE UPDATE ON audit_logs
            BEGIN
                SELECT RAISE(ABORT, 'audit_logs is immutable: UPDATE is forbidden');
            END;
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_audit_logs_prevent_delete
            BEFORE DELETE ON audit_logs
            BEGIN
                SELECT RAISE(ABORT, 'audit_logs is immutable: DELETE is forbidden');
            END;
            """
        )
    elif dialect_name == "postgresql":
        op.execute(
            """
            CREATE OR REPLACE FUNCTION fn_audit_logs_immutable()
            RETURNS TRIGGER AS $$
            BEGIN
                RAISE EXCEPTION 'audit_logs is immutable: % is forbidden', TG_OP;
            END;
            $$ LANGUAGE plpgsql;
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_audit_logs_prevent_update_delete
            BEFORE UPDATE OR DELETE ON audit_logs
            FOR EACH ROW
            EXECUTE FUNCTION fn_audit_logs_immutable();
            """
        )


def downgrade() -> None:
    dialect_name = op.get_bind().dialect.name
    if dialect_name == "sqlite":
        op.execute("DROP TRIGGER IF EXISTS trg_audit_logs_prevent_update;")
        op.execute("DROP TRIGGER IF EXISTS trg_audit_logs_prevent_delete;")
    elif dialect_name == "postgresql":
        op.execute(
            "DROP TRIGGER IF EXISTS trg_audit_logs_prevent_update_delete ON audit_logs;"
        )
        op.execute("DROP FUNCTION IF EXISTS fn_audit_logs_immutable();")

    op.drop_table("audit_logs")
    op.drop_table("audit_chain_state")
    op.drop_table("refresh_sessions")
    op.drop_table("users")
    op.drop_table("departments")
