"""Add department_id scope on policy_documents and PostgreSQL tsvector GIN index.

Revision ID: 0005_phase5_policy_dept_scope
Revises: 0004_phase5_ai_policy
Create Date: 2026-12-01 00:25:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.models.phase5_ddl import (
    postgresql_policy_chunks_fts_downgrade_statements,
    postgresql_policy_chunks_fts_upgrade_statements,
    postgresql_policy_document_immutability_function_statement,
    sqlite_policy_document_immutability_drop_statements,
    sqlite_policy_document_immutability_trigger_statements,
)

revision: str = "0005_phase5_policy_dept_scope"
down_revision: str | None = "0004_phase5_ai_policy"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    dialect_name = bind.dialect.name

    if dialect_name == "sqlite":
        for stmt in sqlite_policy_document_immutability_drop_statements():
            op.execute(stmt)
        op.execute("DROP INDEX IF EXISTS uq_policy_documents_single_active;")

        with op.batch_alter_table("policy_documents") as batch_op:
            batch_op.add_column(sa.Column("department_id", sa.Uuid(as_uuid=True), nullable=True))
            batch_op.create_foreign_key(
                "fk_policy_documents_department_id",
                "departments",
                ["department_id"],
                ["id"],
                ondelete="RESTRICT",
            )
            batch_op.create_index("ix_policy_documents_department_id", ["department_id"])

        op.create_index(
            "uq_policy_documents_single_active",
            "policy_documents",
            ["policy_code"],
            unique=True,
            sqlite_where=sa.text("is_active = 1"),
            postgresql_where=sa.text("is_active IS TRUE"),
        )
        for stmt in sqlite_policy_document_immutability_trigger_statements(
            include_department_id=True
        ):
            op.execute(stmt)
        return

    op.add_column(
        "policy_documents",
        sa.Column("department_id", sa.Uuid(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_policy_documents_department_id",
        "policy_documents",
        "departments",
        ["department_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index(
        "ix_policy_documents_department_id",
        "policy_documents",
        ["department_id"],
    )
    if dialect_name == "postgresql":
        op.execute(
            postgresql_policy_document_immutability_function_statement(
                include_department_id=True
            )
        )
        for stmt in postgresql_policy_chunks_fts_upgrade_statements():
            op.execute(stmt)


def downgrade() -> None:
    bind = op.get_bind()
    dialect_name = bind.dialect.name

    if dialect_name == "sqlite":
        for stmt in sqlite_policy_document_immutability_drop_statements():
            op.execute(stmt)
        op.execute("DROP INDEX IF EXISTS uq_policy_documents_single_active;")

        with op.batch_alter_table("policy_documents") as batch_op:
            batch_op.drop_index("ix_policy_documents_department_id")
            batch_op.drop_constraint("fk_policy_documents_department_id", type_="foreignkey")
            batch_op.drop_column("department_id")

        op.create_index(
            "uq_policy_documents_single_active",
            "policy_documents",
            ["policy_code"],
            unique=True,
            sqlite_where=sa.text("is_active = 1"),
            postgresql_where=sa.text("is_active IS TRUE"),
        )
        for stmt in sqlite_policy_document_immutability_trigger_statements(
            include_department_id=False
        ):
            op.execute(stmt)
        return

    if dialect_name == "postgresql":
        for stmt in postgresql_policy_chunks_fts_downgrade_statements():
            op.execute(stmt)
        op.execute(
            postgresql_policy_document_immutability_function_statement(
                include_department_id=False
            )
        )

    op.drop_index("ix_policy_documents_department_id", table_name="policy_documents")
    op.drop_constraint(
        "fk_policy_documents_department_id", "policy_documents", type_="foreignkey"
    )
    op.drop_column("policy_documents", "department_id")
