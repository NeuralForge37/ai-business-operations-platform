"""Phase 3 procurement requests, budgets, FX, vendors, documents, and deterministic rules.

Revision ID: 0002_phase3_procurement
Revises: 0001_phase2_core
Create Date: 2026-11-30 03:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.types import ExactDecimal, UTCDateTime

revision: str = "0002_phase3_procurement"
down_revision: str | None = "0001_phase2_core"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. request_sequences
    op.create_table(
        "request_sequences",
        sa.Column("fiscal_year", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("last_number", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
    )

    # 2. fx_rates
    op.create_table(
        "fx_rates",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("from_currency", sa.String(length=3), nullable=False),
        sa.Column("to_currency", sa.String(length=3), nullable=False),
        sa.Column("rate", ExactDecimal(12, 6), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("created_by", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_fx_rates_created_by_users",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "from_currency",
            "to_currency",
            "effective_date",
            name="uq_fx_rates_pair_date",
        ),
        sa.CheckConstraint(
            "from_currency IN ('TRY', 'USD', 'EUR') AND to_currency IN ('TRY', 'USD', 'EUR')",
            name="ck_fx_rates_valid_currencies",
        ),
    )
    op.create_index("ix_fx_rates_from_currency", "fx_rates", ["from_currency"])
    op.create_index("ix_fx_rates_to_currency", "fx_rates", ["to_currency"])
    op.create_index("ix_fx_rates_effective_date", "fx_rates", ["effective_date"])

    # 3. vendors
    op.create_table(
        "vendors",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("tax_id", sa.String(length=32), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("default_currency", sa.String(length=3), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_by", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_vendors_created_by_users",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("tax_id", name="uq_vendors_tax_id"),
        sa.CheckConstraint(
            "status IN ('APPROVED', 'UNVERIFIED', 'BLOCKED')",
            name="ck_vendors_valid_status",
        ),
        sa.CheckConstraint(
            "default_currency IN ('TRY', 'USD', 'EUR')",
            name="ck_vendors_valid_currency",
        ),
    )
    op.create_index("ix_vendors_name", "vendors", ["name"])
    op.create_index("ix_vendors_tax_id", "vendors", ["tax_id"], unique=True)

    # 4. department_budgets
    op.create_table(
        "department_budgets",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("department_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("fiscal_year", sa.Integer(), nullable=False),
        sa.Column("fiscal_quarter", sa.Integer(), nullable=False),
        sa.Column("category", sa.String(length=64), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("allocated_amount", ExactDecimal(14, 2), nullable=False),
        sa.Column("committed_amount", ExactDecimal(14, 2), nullable=False),
        sa.Column("spent_amount", ExactDecimal(14, 2), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["department_id"],
            ["departments.id"],
            name="fk_department_budgets_dept",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "department_id",
            "fiscal_year",
            "fiscal_quarter",
            "category",
            name="uq_department_budgets_scope",
        ),
        sa.CheckConstraint(
            "fiscal_quarter BETWEEN 1 AND 4",
            name="ck_department_budgets_quarter",
        ),
        sa.CheckConstraint(
            "currency IN ('TRY', 'USD', 'EUR')",
            name="ck_department_budgets_currency",
        ),
    )
    op.create_index(
        "ix_department_budgets_department_id", "department_budgets", ["department_id"]
    )
    op.create_index(
        "ix_department_budgets_fiscal_year", "department_budgets", ["fiscal_year"]
    )
    op.create_index(
        "ix_department_budgets_category", "department_budgets", ["category"]
    )

    # 5. policy_rules
    op.create_table(
        "policy_rules",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("rule_code", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("rule_type", sa.String(length=64), nullable=False),
        sa.Column("config_json", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("updated_by", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["updated_by"],
            ["users.id"],
            name="fk_policy_rules_updated_by_users",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("rule_code", name="uq_policy_rules_rule_code"),
        sa.CheckConstraint(
            "rule_type IN ('QUOTE_THRESHOLDS', 'BUDGET_WARNING', 'SPLIT_PURCHASE', "
            "'FX_STALENESS', 'APPROVAL_THRESHOLDS')",
            name="ck_policy_rules_type",
        ),
    )
    op.create_index("ix_policy_rules_rule_code", "policy_rules", ["rule_code"], unique=True)

    # 6. purchase_requests
    op.create_table(
        "purchase_requests",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("request_number", sa.String(length=32), nullable=False),
        sa.Column("requester_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("department_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("vendor_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("vendor_name_input", sa.String(length=160), nullable=True),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("category", sa.String(length=64), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("declared_amount", ExactDecimal(14, 2), nullable=False),
        sa.Column("computed_subtotal", ExactDecimal(14, 2), nullable=False),
        sa.Column("computed_tax_total", ExactDecimal(14, 2), nullable=False),
        sa.Column("computed_total", ExactDecimal(14, 2), nullable=False),
        sa.Column("base_currency", sa.String(length=3), nullable=False),
        sa.Column("fx_rate_used", ExactDecimal(12, 6), nullable=True),
        sa.Column("fx_rate_date", sa.Date(), nullable=True),
        sa.Column("base_currency_amount", ExactDecimal(14, 2), nullable=True),
        sa.Column("fiscal_year", sa.Integer(), nullable=False),
        sa.Column("fiscal_quarter", sa.Integer(), nullable=False),
        sa.Column("needed_by_date", sa.Date(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("risk_level", sa.String(length=16), nullable=True),
        sa.Column("risk_score", sa.Integer(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["requester_id"],
            ["users.id"],
            name="fk_purchase_requests_requester_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["department_id"],
            ["departments.id"],
            name="fk_purchase_requests_department_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["vendor_id"],
            ["vendors.id"],
            name="fk_purchase_requests_vendor_id",
            ondelete="SET NULL",
        ),
        sa.UniqueConstraint("request_number", name="uq_purchase_requests_number"),
        sa.CheckConstraint(
            "currency IN ('TRY', 'USD', 'EUR') AND base_currency IN ('TRY', 'USD', 'EUR')",
            name="ck_purchase_requests_currencies",
        ),
        sa.CheckConstraint(
            "fiscal_quarter BETWEEN 1 AND 4",
            name="ck_purchase_requests_quarter",
        ),
        sa.CheckConstraint(
            "status IN ('DRAFT', 'SUBMITTED', 'IN_REVIEW', 'NEEDS_REVISION', "
            "'APPROVED', 'REJECTED', 'CANCELLED')",
            name="ck_purchase_requests_status",
        ),
        sa.CheckConstraint(
            "risk_level IS NULL OR risk_level IN ('LOW', 'MEDIUM', 'HIGH', 'CRITICAL')",
            name="ck_purchase_requests_risk_level",
        ),
    )
    op.create_index(
        "ix_purchase_requests_request_number",
        "purchase_requests",
        ["request_number"],
        unique=True,
    )
    op.create_index(
        "ix_purchase_requests_requester_id", "purchase_requests", ["requester_id"]
    )
    op.create_index(
        "ix_purchase_requests_department_id", "purchase_requests", ["department_id"]
    )
    op.create_index(
        "ix_purchase_requests_vendor_id", "purchase_requests", ["vendor_id"]
    )
    op.create_index(
        "ix_purchase_requests_category", "purchase_requests", ["category"]
    )
    op.create_index(
        "ix_purchase_requests_fiscal_year", "purchase_requests", ["fiscal_year"]
    )
    op.create_index("ix_purchase_requests_status", "purchase_requests", ["status"])

    # 7. purchase_request_items
    op.create_table(
        "purchase_request_items",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("request_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("description", sa.String(length=255), nullable=False),
        sa.Column("quantity", ExactDecimal(12, 3), nullable=False),
        sa.Column("unit", sa.String(length=32), nullable=False),
        sa.Column("unit_price", ExactDecimal(14, 2), nullable=False),
        sa.Column("tax_rate", ExactDecimal(5, 4), nullable=False),
        sa.Column("line_subtotal", ExactDecimal(14, 2), nullable=False),
        sa.Column("line_tax", ExactDecimal(14, 2), nullable=False),
        sa.Column("line_total", ExactDecimal(14, 2), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["purchase_requests.id"],
            name="fk_purchase_request_items_req",
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "ix_purchase_request_items_request_id",
        "purchase_request_items",
        ["request_id"],
    )

    # 8. documents
    op.create_table(
        "documents",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("request_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("uploaded_by", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("doc_type", sa.String(length=16), nullable=False),
        sa.Column("metadata_source", sa.String(length=32), nullable=False),
        sa.Column("original_filename_sanitized", sa.String(length=255), nullable=False),
        sa.Column("storage_key", sa.String(length=255), nullable=False),
        sa.Column("mime_type_verified", sa.String(length=64), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256_hash", sa.String(length=64), nullable=False),
        sa.Column("page_count", sa.Integer(), nullable=True),
        sa.Column("image_width", sa.Integer(), nullable=True),
        sa.Column("image_height", sa.Integer(), nullable=True),
        sa.Column("document_number", sa.String(length=64), nullable=True),
        sa.Column("document_number_normalized", sa.String(length=64), nullable=True),
        sa.Column("vendor_tax_id_declared", sa.String(length=32), nullable=True),
        sa.Column("document_amount", ExactDecimal(14, 2), nullable=True),
        sa.Column("document_currency", sa.String(length=3), nullable=True),
        sa.Column("document_date", sa.Date(), nullable=True),
        sa.Column("valid_until", sa.Date(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("uploaded_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["purchase_requests.id"],
            name="fk_documents_request_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["uploaded_by"],
            ["users.id"],
            name="fk_documents_uploaded_by",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("storage_key", name="uq_documents_storage_key"),
        sa.CheckConstraint(
            "doc_type IN ('QUOTE', 'INVOICE', 'SPEC', 'CONTRACT', 'OTHER')",
            name="ck_documents_valid_type",
        ),
        sa.CheckConstraint(
            "metadata_source IN ('USER_DECLARED', 'AI_EXTRACTED', 'HUMAN_VERIFIED')",
            name="ck_documents_metadata_source",
        ),
        sa.CheckConstraint(
            "document_currency IS NULL OR document_currency IN ('TRY', 'USD', 'EUR')",
            name="ck_documents_valid_currency",
        ),
    )
    op.create_index("ix_documents_request_id", "documents", ["request_id"])
    op.create_index("ix_documents_sha256_hash", "documents", ["sha256_hash"])
    op.create_index(
        "ix_documents_document_number_normalized",
        "documents",
        ["document_number_normalized"],
    )
    op.create_index(
        "ix_documents_vendor_tax_id_declared",
        "documents",
        ["vendor_tax_id_declared"],
    )

    # 9. rule_evaluations
    op.create_table(
        "rule_evaluations",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("request_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("triggered_by", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("request_version", sa.Integer(), nullable=False),
        sa.Column("documents_digest", sa.String(length=64), nullable=False),
        sa.Column("input_snapshot_json", sa.Text(), nullable=False),
        sa.Column("has_blocking_findings", sa.Boolean(), nullable=False),
        sa.Column("risk_score", sa.Integer(), nullable=False),
        sa.Column("risk_level", sa.String(length=16), nullable=False),
        sa.Column("recommended_approval_chain_json", sa.Text(), nullable=False),
        sa.Column("evaluated_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["purchase_requests.id"],
            name="fk_rule_evaluations_request_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["triggered_by"],
            ["users.id"],
            name="fk_rule_evaluations_triggered_by",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "risk_level IN ('LOW', 'MEDIUM', 'HIGH', 'CRITICAL')",
            name="ck_rule_evaluations_risk_level",
        ),
    )
    op.create_index(
        "ix_rule_evaluations_request_id", "rule_evaluations", ["request_id"]
    )
    op.create_index(
        "ix_rule_evaluations_evaluated_at", "rule_evaluations", ["evaluated_at"]
    )

    # 10. validation_findings
    op.create_table(
        "validation_findings",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("evaluation_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("request_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("rule_code", sa.String(length=64), nullable=False),
        sa.Column("passed", sa.Boolean(), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("data_source", sa.String(length=32), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("policy_ref", sa.String(length=64), nullable=False),
        sa.Column("field_path", sa.String(length=120), nullable=True),
        sa.Column("evidence_json", sa.Text(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["evaluation_id"],
            ["rule_evaluations.id"],
            name="fk_validation_findings_eval_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["purchase_requests.id"],
            name="fk_validation_findings_request_id",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "severity IN ('INFO', 'WARNING', 'HIGH', 'BLOCKING')",
            name="ck_validation_findings_severity",
        ),
        sa.CheckConstraint(
            "data_source IN ('SYSTEM_RECORD', 'COMPUTED', 'USER_DECLARED')",
            name="ck_validation_findings_data_source",
        ),
    )
    op.create_index(
        "ix_validation_findings_evaluation_id",
        "validation_findings",
        ["evaluation_id"],
    )
    op.create_index(
        "ix_validation_findings_request_id", "validation_findings", ["request_id"]
    )
    op.create_index(
        "ix_validation_findings_rule_code", "validation_findings", ["rule_code"]
    )


def downgrade() -> None:
    op.drop_table("validation_findings")
    op.drop_table("rule_evaluations")
    op.drop_table("documents")
    op.drop_table("purchase_request_items")
    op.drop_table("purchase_requests")
    op.drop_table("policy_rules")
    op.drop_table("department_budgets")
    op.drop_table("vendors")
    op.drop_table("fx_rates")
    op.drop_table("request_sequences")
