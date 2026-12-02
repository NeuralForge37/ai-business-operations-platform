"""Phase 5 AI document analysis, async jobs, human reviews, and versioned FTS5 policy search.

Revision ID: 0004_phase5_ai_policy
Revises: 0003_phase4_approvals
Create Date: 2026-11-30 05:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.types import ExactDecimal, UTCDateTime
from app.models.phase5_ddl import (
    assert_sqlite_fts5_available,
    postgresql_immutability_downgrade_statements,
    postgresql_immutability_upgrade_statements,
    sqlite_fts5_downgrade_statements,
    sqlite_fts5_upgrade_statements,
    sqlite_immutability_downgrade_statements,
    sqlite_immutability_upgrade_statements,
)

revision: str = "0004_phase5_ai_policy"
down_revision: str | None = "0003_phase4_approvals"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    dialect_name = bind.dialect.name
    if dialect_name == "sqlite":
        assert_sqlite_fts5_available(bind)

    # 1. Extend documents with metadata_version and policy_rules with AI_PRECHECK_GATE
    with op.batch_alter_table("documents") as batch_op:
        batch_op.add_column(
            sa.Column("metadata_version", sa.Integer(), nullable=False, server_default="1")
        )
        batch_op.create_check_constraint(
            "ck_documents_metadata_version_pos", "metadata_version >= 1"
        )

    with op.batch_alter_table("policy_rules") as batch_op:
        batch_op.drop_constraint("ck_policy_rules_type", type_="check")
        batch_op.create_check_constraint(
            "ck_policy_rules_type",
            "rule_type IN ('QUOTE_THRESHOLDS', 'BUDGET_WARNING', 'SPLIT_PURCHASE', "
            "'FX_STALENESS', 'APPROVAL_THRESHOLDS', 'AI_PRECHECK_GATE')",
        )

    # 2. policy_documents (immutable versioned headers; policy_code is NOT unique alone)
    op.create_table(
        "policy_documents",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("policy_code", sa.String(length=64), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("language", sa.String(length=2), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("superseded_at", UTCDateTime(), nullable=True),
        sa.Column("sha256_hash", sa.String(length=64), nullable=False),
        sa.Column("created_by", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_policy_documents_created_by",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("policy_code", "version", name="uq_policy_documents_code_version"),
        sa.CheckConstraint("version >= 1", name="ck_policy_documents_version_pos"),
        sa.CheckConstraint("language IN ('tr', 'en')", name="ck_policy_documents_valid_language"),
    )
    op.create_index("ix_policy_documents_policy_code", "policy_documents", ["policy_code"])
    op.create_index(
        "uq_policy_documents_single_active",
        "policy_documents",
        ["policy_code"],
        unique=True,
        sqlite_where=sa.text("is_active = 1"),
        postgresql_where=sa.text("is_active IS TRUE"),
    )

    # 3. policy_chunks (immutable version-bound clauses)
    op.create_table(
        "policy_chunks",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("policy_document_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("policy_code", sa.String(length=64), nullable=False),
        sa.Column("policy_version", sa.Integer(), nullable=False),
        sa.Column("section_ref", sa.String(length=64), nullable=False),
        sa.Column("heading", sa.String(length=200), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("search_text_normalized", sa.Text(), nullable=False),
        sa.Column("chunk_sha256", sa.String(length=64), nullable=False),
        sa.Column("language", sa.String(length=2), nullable=False),
        sa.Column("chunk_order", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["policy_document_id"],
            ["policy_documents.id"],
            name="fk_policy_chunks_policy_doc_id",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("policy_document_id", "chunk_order", name="uq_policy_chunks_doc_order"),
        sa.CheckConstraint("policy_version >= 1", name="ck_policy_chunks_version_pos"),
        sa.CheckConstraint("chunk_order >= 0", name="ck_policy_chunks_order_nonneg"),
        sa.CheckConstraint("language IN ('tr', 'en')", name="ck_policy_chunks_valid_language"),
    )
    op.create_index("ix_policy_chunks_policy_document_id", "policy_chunks", ["policy_document_id"])
    op.create_index("ix_policy_chunks_policy_code", "policy_chunks", ["policy_code"])
    op.create_index("ix_policy_chunks_section_ref", "policy_chunks", ["section_ref"])
    op.create_index(
        "ix_policy_chunks_active_lang",
        "policy_chunks",
        ["is_active", "language", "policy_code"],
    )

    # 4. ai_analysis_jobs
    op.create_table(
        "ai_analysis_jobs",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("job_type", sa.String(length=32), nullable=False),
        sa.Column("request_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("document_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("document_sha256", sa.String(length=64), nullable=True),
        sa.Column("document_metadata_version", sa.Integer(), nullable=True),
        sa.Column("request_version_at_enqueue", sa.Integer(), nullable=False),
        sa.Column("documents_digest_at_enqueue", sa.String(length=64), nullable=False),
        sa.Column("rule_evaluation_id_at_enqueue", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("analyses_digest_at_enqueue", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("provider_name", sa.String(length=64), nullable=False),
        sa.Column("model_name", sa.String(length=128), nullable=False),
        sa.Column("prompt_version", sa.String(length=32), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("next_retry_at", UTCDateTime(), nullable=True),
        sa.Column("idempotency_key", sa.String(length=64), nullable=True),
        sa.Column("payload_hash", sa.String(length=64), nullable=True),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_detail_safe", sa.Text(), nullable=True),
        sa.Column("requested_by", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("worker_lease_owner", sa.String(length=128), nullable=True),
        sa.Column("lease_generation", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("lease_expires_at", UTCDateTime(), nullable=True),
        sa.Column("deadline_at", UTCDateTime(), nullable=True),
        sa.Column("started_at", UTCDateTime(), nullable=True),
        sa.Column("completed_at", UTCDateTime(), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["purchase_requests.id"],
            name="fk_ai_jobs_request_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            name="fk_ai_jobs_document_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["rule_evaluation_id_at_enqueue"],
            ["rule_evaluations.id"],
            name="fk_ai_jobs_rule_eval_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["requested_by"],
            ["users.id"],
            name="fk_ai_jobs_requested_by",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "job_type IN ('DOCUMENT_ANALYSIS', 'REQUEST_SUMMARY')",
            name="ck_ai_jobs_valid_type",
        ),
        sa.CheckConstraint(
            "status IN ('QUEUED', 'EXTRACTING_TEXT', 'RUNNING_AI', 'VALIDATING', "
            "'COMPLETED', 'STALE', 'FAILED', 'CANCELLED', 'TIMED_OUT')",
            name="ck_ai_jobs_valid_status",
        ),
        sa.CheckConstraint("request_version_at_enqueue >= 1", name="ck_ai_jobs_req_ver_pos"),
        sa.CheckConstraint(
            "document_metadata_version IS NULL OR document_metadata_version >= 1",
            name="ck_ai_jobs_doc_meta_ver_pos",
        ),
        sa.CheckConstraint(
            "attempt_count >= 0 AND max_attempts >= 1 AND lease_generation >= 0",
            name="ck_ai_jobs_counters_valid",
        ),
        sa.CheckConstraint(
            "(job_type = 'DOCUMENT_ANALYSIS' AND document_id IS NOT NULL) "
            "OR (job_type = 'REQUEST_SUMMARY' AND document_id IS NULL)",
            name="ck_ai_jobs_target_by_type",
        ),
    )
    op.create_index("ix_ai_analysis_jobs_request_id", "ai_analysis_jobs", ["request_id"])
    op.create_index("ix_ai_analysis_jobs_document_id", "ai_analysis_jobs", ["document_id"])
    op.create_index("ix_ai_analysis_jobs_status", "ai_analysis_jobs", ["status"])
    op.create_index(
        "uq_ai_jobs_active_doc",
        "ai_analysis_jobs",
        ["document_id"],
        unique=True,
        sqlite_where=sa.text(
            "job_type = 'DOCUMENT_ANALYSIS' AND "
            "status IN ('QUEUED', 'EXTRACTING_TEXT', 'RUNNING_AI', 'VALIDATING')"
        ),
        postgresql_where=sa.text(
            "job_type = 'DOCUMENT_ANALYSIS' AND "
            "status IN ('QUEUED', 'EXTRACTING_TEXT', 'RUNNING_AI', 'VALIDATING')"
        ),
    )
    op.create_index(
        "uq_ai_jobs_active_req_summary",
        "ai_analysis_jobs",
        ["request_id"],
        unique=True,
        sqlite_where=sa.text(
            "job_type = 'REQUEST_SUMMARY' AND "
            "status IN ('QUEUED', 'EXTRACTING_TEXT', 'RUNNING_AI', 'VALIDATING')"
        ),
        postgresql_where=sa.text(
            "job_type = 'REQUEST_SUMMARY' AND "
            "status IN ('QUEUED', 'EXTRACTING_TEXT', 'RUNNING_AI', 'VALIDATING')"
        ),
    )
    op.create_index(
        "uq_ai_jobs_idempotency",
        "ai_analysis_jobs",
        ["requested_by", "job_type", "idempotency_key"],
        unique=True,
        sqlite_where=sa.text("idempotency_key IS NOT NULL"),
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "ix_ai_jobs_queue_poll",
        "ai_analysis_jobs",
        ["status", "next_retry_at", "created_at"],
    )
    op.create_index(
        "ix_ai_jobs_lease_expiry",
        "ai_analysis_jobs",
        ["status", "lease_expires_at", "deadline_at"],
    )

    # 5. document_text_artifacts (append-only)
    op.create_table(
        "document_text_artifacts",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("document_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("document_sha256", sa.String(length=64), nullable=False),
        sa.Column("extractor_backend", sa.String(length=32), nullable=False),
        sa.Column("extractor_version", sa.String(length=32), nullable=False),
        sa.Column("detected_language", sa.String(length=16), nullable=False),
        sa.Column("ocr_used", sa.Boolean(), nullable=False),
        sa.Column("page_count", sa.Integer(), nullable=False),
        sa.Column("pages_processed", sa.Integer(), nullable=False),
        sa.Column("truncated", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("char_count", sa.Integer(), nullable=False),
        sa.Column("mean_ocr_confidence", ExactDecimal(5, 4), nullable=True),
        sa.Column("pages_json", sa.Text(), nullable=False),
        sa.Column("injection_signals_json", sa.Text(), nullable=False),
        sa.Column("extracted_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            name="fk_doc_text_artifacts_doc_id",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "document_id",
            "document_sha256",
            "extractor_version",
            name="uq_doc_text_artifacts_doc_hash_ver",
        ),
        sa.CheckConstraint(
            "extractor_backend IN ('PYPDF_TEXT', 'TESSERACT_CLI', 'FIXTURE_TEST_OCR')",
            name="ck_doc_text_artifacts_backend",
        ),
        sa.CheckConstraint(
            "detected_language IN ('tr', 'en', 'mixed', 'unknown')",
            name="ck_doc_text_artifacts_language",
        ),
        sa.CheckConstraint(
            "page_count >= 1 AND pages_processed >= 0 AND pages_processed <= page_count "
            "AND char_count >= 0",
            name="ck_doc_text_artifacts_counts",
        ),
    )
    op.create_index(
        "ix_document_text_artifacts_document_id", "document_text_artifacts", ["document_id"]
    )

    # 6. document_ai_analyses (immutable payload; controlled is_latest 1->0 supersede)
    op.create_table(
        "document_ai_analyses",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("job_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("document_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("request_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("text_artifact_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("document_sha256", sa.String(length=64), nullable=False),
        sa.Column("document_metadata_version", sa.Integer(), nullable=False),
        sa.Column("analysis_seq", sa.Integer(), nullable=False),
        sa.Column("is_latest", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("superseded_at", UTCDateTime(), nullable=True),
        sa.Column("superseded_reason", sa.String(length=64), nullable=True),
        sa.Column("provider_name", sa.String(length=64), nullable=False),
        sa.Column("model_name", sa.String(length=128), nullable=False),
        sa.Column("prompt_version", sa.String(length=32), nullable=False),
        sa.Column("schema_version", sa.String(length=16), nullable=False),
        sa.Column("detected_language", sa.String(length=16), nullable=False),
        sa.Column("document_classification", sa.String(length=32), nullable=False),
        sa.Column("overall_confidence", ExactDecimal(5, 4), nullable=False),
        sa.Column("extracted_payload_json", sa.Text(), nullable=False),
        sa.Column("normalized_totals_json", sa.Text(), nullable=False),
        sa.Column(
            "prompt_injection_flagged", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("prompt_injection_details_json", sa.Text(), nullable=False),
        sa.Column("token_usage_json", sa.Text(), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["ai_analysis_jobs.id"],
            name="fk_doc_ai_analyses_job_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            name="fk_doc_ai_analyses_document_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["purchase_requests.id"],
            name="fk_doc_ai_analyses_request_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["text_artifact_id"],
            ["document_text_artifacts.id"],
            name="fk_doc_ai_analyses_artifact_id",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("job_id", name="uq_doc_ai_analyses_job_id"),
        sa.UniqueConstraint("document_id", "analysis_seq", name="uq_doc_ai_analyses_doc_seq"),
        sa.CheckConstraint("analysis_seq >= 1", name="ck_doc_ai_analyses_seq_pos"),
        sa.CheckConstraint(
            "document_metadata_version >= 1", name="ck_doc_ai_analyses_meta_ver_pos"
        ),
        sa.CheckConstraint(
            "detected_language IN ('tr', 'en', 'mixed', 'unknown')",
            name="ck_doc_ai_analyses_language",
        ),
        sa.CheckConstraint(
            "document_classification IN ('QUOTE', 'INVOICE', 'PROFORMA', 'UNKNOWN')",
            name="ck_doc_ai_analyses_classification",
        ),
        sa.CheckConstraint("latency_ms >= 0", name="ck_doc_ai_analyses_latency_nonneg"),
    )
    op.create_index("ix_document_ai_analyses_document_id", "document_ai_analyses", ["document_id"])
    op.create_index("ix_document_ai_analyses_request_id", "document_ai_analyses", ["request_id"])
    op.create_index(
        "uq_doc_ai_analyses_latest",
        "document_ai_analyses",
        ["document_id"],
        unique=True,
        sqlite_where=sa.text("is_latest = 1"),
        postgresql_where=sa.text("is_latest IS TRUE"),
    )

    # 7. document_discrepancies (append-only)
    op.create_table(
        "document_discrepancies",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("analysis_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("request_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("document_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("discrepancy_code", sa.String(length=64), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("field_path", sa.String(length=120), nullable=False),
        sa.Column("user_declared_value", sa.Text(), nullable=True),
        sa.Column("ai_extracted_value", sa.Text(), nullable=True),
        sa.Column("evidence_quote", sa.Text(), nullable=True),
        sa.Column("evidence_page", sa.Integer(), nullable=True),
        sa.Column("ai_confidence", ExactDecimal(5, 4), nullable=True),
        sa.Column("data_source", sa.String(length=32), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["analysis_id"],
            ["document_ai_analyses.id"],
            name="fk_doc_discrepancies_analysis_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["purchase_requests.id"],
            name="fk_doc_discrepancies_request_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            name="fk_doc_discrepancies_document_id",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "severity IN ('INFO', 'WARNING', 'HIGH')",
            name="ck_doc_discrepancies_severity",
        ),
        sa.CheckConstraint(
            "data_source IN "
            "('AI_EXTRACTED_VS_DOC_META', 'AI_INTERNAL_MATH', 'AI_SECURITY_SIGNAL')",
            name="ck_doc_discrepancies_data_source",
        ),
        sa.CheckConstraint(
            "evidence_page IS NULL OR evidence_page >= 1",
            name="ck_doc_discrepancies_page_pos",
        ),
    )
    op.create_index(
        "ix_document_discrepancies_analysis_id", "document_discrepancies", ["analysis_id"]
    )
    op.create_index(
        "ix_document_discrepancies_request_id", "document_discrepancies", ["request_id"]
    )
    op.create_index(
        "ix_document_discrepancies_document_id", "document_discrepancies", ["document_id"]
    )
    op.create_index(
        "ix_document_discrepancies_discrepancy_code",
        "document_discrepancies",
        ["discrepancy_code"],
    )

    # 8. document_extraction_reviews (append-only HUMAN_PROVIDED | HUMAN_VERIFIED)
    op.create_table(
        "document_extraction_reviews",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("analysis_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("document_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("request_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("request_version_at_review", sa.Integer(), nullable=False),
        sa.Column("request_status_at_review", sa.String(length=32), nullable=False),
        sa.Column("previous_review_status", sa.String(length=32), nullable=True),
        sa.Column("new_review_status", sa.String(length=32), nullable=False),
        sa.Column("previous_provenance", sa.String(length=32), nullable=True),
        sa.Column("provenance", sa.String(length=32), nullable=False),
        sa.Column("reviewer_scope", sa.String(length=32), nullable=False),
        sa.Column("reviewer_department_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("corrected_fields_json", sa.Text(), nullable=True),
        sa.Column("review_note", sa.Text(), nullable=False),
        sa.Column("reviewed_by", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("reviewer_role", sa.String(length=32), nullable=False),
        sa.Column("audit_log_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["analysis_id"],
            ["document_ai_analyses.id"],
            name="fk_doc_ext_reviews_analysis_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            name="fk_doc_ext_reviews_document_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["purchase_requests.id"],
            name="fk_doc_ext_reviews_request_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["reviewer_department_id"],
            ["departments.id"],
            name="fk_doc_ext_reviews_dept_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["reviewed_by"],
            ["users.id"],
            name="fk_doc_ext_reviews_reviewed_by",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["audit_log_id"],
            ["audit_logs.id"],
            name="fk_doc_ext_reviews_audit_log_id",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "request_version_at_review >= 1", name="ck_doc_ext_reviews_req_ver_pos"
        ),
        sa.CheckConstraint(
            "previous_review_status IS NULL OR previous_review_status IN "
            "('UNVERIFIED', 'HUMAN_CONFIRMED', 'HUMAN_REJECTED', 'HUMAN_CORRECTED')",
            name="ck_doc_ext_reviews_prev_status",
        ),
        sa.CheckConstraint(
            "new_review_status IN ('HUMAN_CONFIRMED', 'HUMAN_REJECTED', 'HUMAN_CORRECTED')",
            name="ck_doc_ext_reviews_new_status",
        ),
        sa.CheckConstraint(
            "previous_provenance IS NULL OR previous_provenance IN "
            "('AI_EXTRACTED_UNVERIFIED', 'HUMAN_PROVIDED', 'HUMAN_VERIFIED')",
            name="ck_doc_ext_reviews_prev_prov",
        ),
        sa.CheckConstraint(
            "provenance IN ('HUMAN_PROVIDED', 'HUMAN_VERIFIED')",
            name="ck_doc_ext_reviews_provenance",
        ),
        sa.CheckConstraint(
            "reviewer_scope IN ('SELF_REQUESTER', 'DEPARTMENT_SCOPED', "
            "'GLOBAL_PROCUREMENT', 'GLOBAL_FINANCE')",
            name="ck_doc_ext_reviews_scope",
        ),
    )
    op.create_index(
        "ix_document_extraction_reviews_analysis_id",
        "document_extraction_reviews",
        ["analysis_id"],
    )
    op.create_index(
        "ix_document_extraction_reviews_document_id",
        "document_extraction_reviews",
        ["document_id"],
    )
    op.create_index(
        "ix_document_extraction_reviews_request_id",
        "document_extraction_reviews",
        ["request_id"],
    )
    op.create_index(
        "ix_document_extraction_reviews_reviewed_by",
        "document_extraction_reviews",
        ["reviewed_by"],
    )

    # 9. request_ai_summaries (immutable content; controlled is_latest 1->0 supersede)
    op.create_table(
        "request_ai_summaries",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("job_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("request_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("request_version_at_run", sa.Integer(), nullable=False),
        sa.Column("documents_digest_at_run", sa.String(length=64), nullable=False),
        sa.Column("rule_evaluation_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("analyses_digest_at_run", sa.String(length=64), nullable=False),
        sa.Column("summary_seq", sa.Integer(), nullable=False),
        sa.Column("is_latest", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("superseded_at", UTCDateTime(), nullable=True),
        sa.Column("superseded_reason", sa.String(length=64), nullable=True),
        sa.Column("provider_name", sa.String(length=64), nullable=False),
        sa.Column("model_name", sa.String(length=128), nullable=False),
        sa.Column("prompt_version", sa.String(length=32), nullable=False),
        sa.Column("language", sa.String(length=2), nullable=False),
        sa.Column("summary_text", sa.Text(), nullable=False),
        sa.Column("key_findings_json", sa.Text(), nullable=False),
        sa.Column("discrepancy_highlights_json", sa.Text(), nullable=False),
        sa.Column("recommended_human_checks_json", sa.Text(), nullable=False),
        sa.Column("disclaimer", sa.Text(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["ai_analysis_jobs.id"],
            name="fk_req_ai_summaries_job_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["purchase_requests.id"],
            name="fk_req_ai_summaries_request_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["rule_evaluation_id"],
            ["rule_evaluations.id"],
            name="fk_req_ai_summaries_eval_id",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("job_id", name="uq_req_ai_summaries_job_id"),
        sa.UniqueConstraint("request_id", "summary_seq", name="uq_req_ai_summaries_req_seq"),
        sa.CheckConstraint("request_version_at_run >= 1", name="ck_req_ai_summaries_req_ver_pos"),
        sa.CheckConstraint("summary_seq >= 1", name="ck_req_ai_summaries_seq_pos"),
        sa.CheckConstraint("language IN ('tr', 'en')", name="ck_req_ai_summaries_language"),
    )
    op.create_index("ix_request_ai_summaries_request_id", "request_ai_summaries", ["request_id"])
    op.create_index(
        "uq_req_ai_summaries_latest",
        "request_ai_summaries",
        ["request_id"],
        unique=True,
        sqlite_where=sa.text("is_latest = 1"),
        postgresql_where=sa.text("is_latest IS TRUE"),
    )

    # 10. request_ai_summary_citations (append-only)
    op.create_table(
        "request_ai_summary_citations",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("summary_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("policy_document_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("policy_chunk_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("policy_code", sa.String(length=64), nullable=False),
        sa.Column("policy_version", sa.Integer(), nullable=False),
        sa.Column("section_ref", sa.String(length=64), nullable=False),
        sa.Column("heading", sa.String(length=200), nullable=False),
        sa.Column("chunk_sha256", sa.String(length=64), nullable=False),
        sa.Column("quoted_excerpt", sa.Text(), nullable=False),
        sa.Column("citation_order", sa.Integer(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["summary_id"],
            ["request_ai_summaries.id"],
            name="fk_req_ai_citations_summary_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["policy_document_id"],
            ["policy_documents.id"],
            name="fk_req_ai_citations_policy_doc_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["policy_chunk_id"],
            ["policy_chunks.id"],
            name="fk_req_ai_citations_chunk_id",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "summary_id", "policy_chunk_id", name="uq_req_ai_summary_citations_sum_chunk"
        ),
        sa.UniqueConstraint(
            "summary_id", "citation_order", name="uq_req_ai_summary_citations_sum_order"
        ),
        sa.CheckConstraint(
            "policy_version >= 1 AND citation_order >= 0",
            name="ck_req_ai_summary_citations_bounds",
        ),
    )
    op.create_index(
        "ix_request_ai_summary_citations_summary_id",
        "request_ai_summary_citations",
        ["summary_id"],
    )
    op.create_index(
        "ix_request_ai_summary_citations_policy_document_id",
        "request_ai_summary_citations",
        ["policy_document_id"],
    )
    op.create_index(
        "ix_request_ai_summary_citations_policy_chunk_id",
        "request_ai_summary_citations",
        ["policy_chunk_id"],
    )

    # 11. SQLite FTS5 + cross-dialect immutability triggers
    if dialect_name == "sqlite":
        for stmt in sqlite_fts5_upgrade_statements():
            op.execute(stmt)
        for stmt in sqlite_immutability_upgrade_statements():
            op.execute(stmt)
    elif dialect_name == "postgresql":
        for stmt in postgresql_immutability_upgrade_statements():
            op.execute(stmt)


def downgrade() -> None:
    dialect_name = op.get_bind().dialect.name
    if dialect_name == "sqlite":
        for stmt in sqlite_fts5_downgrade_statements():
            op.execute(stmt)
        for stmt in sqlite_immutability_downgrade_statements():
            op.execute(stmt)
    elif dialect_name == "postgresql":
        for stmt in postgresql_immutability_downgrade_statements():
            op.execute(stmt)

    op.drop_table("request_ai_summary_citations")
    op.drop_table("request_ai_summaries")
    op.drop_table("document_extraction_reviews")
    op.drop_table("document_discrepancies")
    op.drop_table("document_ai_analyses")
    op.drop_table("document_text_artifacts")
    op.drop_table("ai_analysis_jobs")
    op.drop_table("policy_chunks")
    op.drop_table("policy_documents")

    with op.batch_alter_table("policy_rules") as batch_op:
        batch_op.drop_constraint("ck_policy_rules_type", type_="check")
        batch_op.create_check_constraint(
            "ck_policy_rules_type",
            "rule_type IN ('QUOTE_THRESHOLDS', 'BUDGET_WARNING', 'SPLIT_PURCHASE', "
            "'FX_STALENESS', 'APPROVAL_THRESHOLDS')",
        )

    with op.batch_alter_table("documents") as batch_op:
        batch_op.drop_constraint("ck_documents_metadata_version_pos", type_="check")
        batch_op.drop_column("metadata_version")