"""Phase 5 advisory AI job queue, extracted artifacts, analyses, reviews, and summary models."""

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
    false,
    text,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.types import ExactDecimal, UTCDateTime, utc_now
from app.models.base import Base, TimestampMixin


class AIJobType(StrEnum):
    DOCUMENT_ANALYSIS = "DOCUMENT_ANALYSIS"
    REQUEST_SUMMARY = "REQUEST_SUMMARY"


class AIJobStatus(StrEnum):
    QUEUED = "QUEUED"
    EXTRACTING_TEXT = "EXTRACTING_TEXT"
    RUNNING_AI = "RUNNING_AI"
    VALIDATING = "VALIDATING"
    COMPLETED = "COMPLETED"
    STALE = "STALE"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    TIMED_OUT = "TIMED_OUT"


class TextExtractorBackend(StrEnum):
    PYPDF_TEXT = "PYPDF_TEXT"
    TESSERACT_CLI = "TESSERACT_CLI"
    FIXTURE_TEST_OCR = "FIXTURE_TEST_OCR"


class DetectedLanguage(StrEnum):
    TR = "tr"
    EN = "en"
    MIXED = "mixed"
    UNKNOWN = "unknown"


class DocumentClassification(StrEnum):
    QUOTE = "QUOTE"
    INVOICE = "INVOICE"
    PROFORMA = "PROFORMA"
    UNKNOWN = "UNKNOWN"


class DiscrepancySeverity(StrEnum):
    INFO = "INFO"
    WARNING = "WARNING"
    HIGH = "HIGH"


class DiscrepancyDataSource(StrEnum):
    AI_EXTRACTED_VS_DOC_META = "AI_EXTRACTED_VS_DOC_META"
    AI_INTERNAL_MATH = "AI_INTERNAL_MATH"
    AI_SECURITY_SIGNAL = "AI_SECURITY_SIGNAL"


class ExtractionReviewStatus(StrEnum):
    UNVERIFIED = "UNVERIFIED"
    HUMAN_CONFIRMED = "HUMAN_CONFIRMED"
    HUMAN_REJECTED = "HUMAN_REJECTED"
    HUMAN_CORRECTED = "HUMAN_CORRECTED"


class ExtractionReviewProvenance(StrEnum):
    AI_EXTRACTED_UNVERIFIED = "AI_EXTRACTED_UNVERIFIED"
    HUMAN_PROVIDED = "HUMAN_PROVIDED"
    HUMAN_VERIFIED = "HUMAN_VERIFIED"


class ReviewerScope(StrEnum):
    SELF_REQUESTER = "SELF_REQUESTER"
    DEPARTMENT_SCOPED = "DEPARTMENT_SCOPED"
    GLOBAL_PROCUREMENT = "GLOBAL_PROCUREMENT"
    GLOBAL_FINANCE = "GLOBAL_FINANCE"


class AIAnalysisJob(TimestampMixin, Base):
    """Persistent DB-backed async AI job queue with monotonic lease fencing tokens."""

    __tablename__ = "ai_analysis_jobs"
    __table_args__ = (
        CheckConstraint(
            "job_type IN ('DOCUMENT_ANALYSIS', 'REQUEST_SUMMARY')",
            name="ck_ai_jobs_valid_type",
        ),
        CheckConstraint(
            "status IN ('QUEUED', 'EXTRACTING_TEXT', 'RUNNING_AI', 'VALIDATING', "
            "'COMPLETED', 'STALE', 'FAILED', 'CANCELLED', 'TIMED_OUT')",
            name="ck_ai_jobs_valid_status",
        ),
        CheckConstraint("request_version_at_enqueue >= 1", name="ck_ai_jobs_req_ver_pos"),
        CheckConstraint(
            "document_metadata_version IS NULL OR document_metadata_version >= 1",
            name="ck_ai_jobs_doc_meta_ver_pos",
        ),
        CheckConstraint(
            "attempt_count >= 0 AND max_attempts >= 1 AND lease_generation >= 0",
            name="ck_ai_jobs_counters_valid",
        ),
        CheckConstraint(
            "(job_type = 'DOCUMENT_ANALYSIS' AND document_id IS NOT NULL) "
            "OR (job_type = 'REQUEST_SUMMARY' AND document_id IS NULL)",
            name="ck_ai_jobs_target_by_type",
        ),
        Index(
            "uq_ai_jobs_active_doc",
            "document_id",
            unique=True,
            sqlite_where=text(
                "job_type = 'DOCUMENT_ANALYSIS' AND "
                "status IN ('QUEUED', 'EXTRACTING_TEXT', 'RUNNING_AI', 'VALIDATING')"
            ),
            postgresql_where=text(
                "job_type = 'DOCUMENT_ANALYSIS' AND "
                "status IN ('QUEUED', 'EXTRACTING_TEXT', 'RUNNING_AI', 'VALIDATING')"
            ),
        ),
        Index(
            "uq_ai_jobs_active_req_summary",
            "request_id",
            unique=True,
            sqlite_where=text(
                "job_type = 'REQUEST_SUMMARY' AND "
                "status IN ('QUEUED', 'EXTRACTING_TEXT', 'RUNNING_AI', 'VALIDATING')"
            ),
            postgresql_where=text(
                "job_type = 'REQUEST_SUMMARY' AND "
                "status IN ('QUEUED', 'EXTRACTING_TEXT', 'RUNNING_AI', 'VALIDATING')"
            ),
        ),
        Index(
            "uq_ai_jobs_idempotency",
            "requested_by",
            "job_type",
            "idempotency_key",
            unique=True,
            sqlite_where=text("idempotency_key IS NOT NULL"),
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        Index("ix_ai_jobs_queue_poll", "status", "next_retry_at", "created_at"),
        Index("ix_ai_jobs_lease_expiry", "status", "lease_expires_at", "deadline_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    job_type: Mapped[str] = mapped_column(String(32), nullable=False)
    request_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("purchase_requests.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("documents.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )

    document_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    document_metadata_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    request_version_at_enqueue: Mapped[int] = mapped_column(Integer, nullable=False)
    documents_digest_at_enqueue: Mapped[str] = mapped_column(String(64), nullable=False)
    rule_evaluation_id_at_enqueue: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("rule_evaluations.id", ondelete="RESTRICT"),
        nullable=True,
    )
    analyses_digest_at_enqueue: Mapped[str | None] = mapped_column(String(64), nullable=True)

    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=AIJobStatus.QUEUED.value, index=True
    )
    provider_name: Mapped[str] = mapped_column(String(64), nullable=False)
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False)

    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=3, server_default="3"
    )
    next_retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payload_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_detail_safe: Mapped[str | None] = mapped_column(Text, nullable=True)
    requested_by: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )

    worker_lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    deadline_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class DocumentTextArtifact(Base):
    """Append-only text/OCR artifact produced inside isolated subprocess before AI runs."""

    __tablename__ = "document_text_artifacts"
    __table_args__ = (
        UniqueConstraint(
            "document_id",
            "document_sha256",
            "extractor_version",
            name="uq_doc_text_artifacts_doc_hash_ver",
        ),
        CheckConstraint(
            "extractor_backend IN ('PYPDF_TEXT', 'TESSERACT_CLI', 'FIXTURE_TEST_OCR')",
            name="ck_doc_text_artifacts_backend",
        ),
        CheckConstraint(
            "detected_language IN ('tr', 'en', 'mixed', 'unknown')",
            name="ck_doc_text_artifacts_language",
        ),
        CheckConstraint(
            "page_count >= 1 AND pages_processed >= 0 AND pages_processed <= page_count "
            "AND char_count >= 0",
            name="ck_doc_text_artifacts_counts",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("documents.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    document_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    extractor_backend: Mapped[str] = mapped_column(String(32), nullable=False)
    extractor_version: Mapped[str] = mapped_column(String(32), nullable=False)
    detected_language: Mapped[str] = mapped_column(String(16), nullable=False)
    ocr_used: Mapped[bool] = mapped_column(Boolean, nullable=False)
    page_count: Mapped[int] = mapped_column(Integer, nullable=False)
    pages_processed: Mapped[int] = mapped_column(Integer, nullable=False)
    truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    char_count: Mapped[int] = mapped_column(Integer, nullable=False)
    mean_ocr_confidence: Mapped[Decimal | None] = mapped_column(
        ExactDecimal(5, 4), nullable=True
    )
    pages_json: Mapped[str] = mapped_column(Text, nullable=False)
    injection_signals_json: Mapped[str] = mapped_column(Text, nullable=False)
    extracted_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )


class DocumentAIAnalysis(Base):
    """Immutable AI extraction snapshot; only controlled is_latest 1 -> 0 supersede is permitted."""

    __tablename__ = "document_ai_analyses"
    __table_args__ = (
        UniqueConstraint("document_id", "analysis_seq", name="uq_doc_ai_analyses_doc_seq"),
        CheckConstraint("analysis_seq >= 1", name="ck_doc_ai_analyses_seq_pos"),
        CheckConstraint(
            "document_metadata_version >= 1", name="ck_doc_ai_analyses_meta_ver_pos"
        ),
        CheckConstraint(
            "detected_language IN ('tr', 'en', 'mixed', 'unknown')",
            name="ck_doc_ai_analyses_language",
        ),
        CheckConstraint(
            "document_classification IN ('QUOTE', 'INVOICE', 'PROFORMA', 'UNKNOWN')",
            name="ck_doc_ai_analyses_classification",
        ),
        CheckConstraint("latency_ms >= 0", name="ck_doc_ai_analyses_latency_nonneg"),
        Index(
            "uq_doc_ai_analyses_latest",
            "document_id",
            unique=True,
            sqlite_where=text("is_latest = 1"),
            postgresql_where=text("is_latest IS TRUE"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    job_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("ai_analysis_jobs.id", ondelete="RESTRICT"),
        unique=True,
        nullable=False,
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("documents.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    request_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("purchase_requests.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    text_artifact_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("document_text_artifacts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    document_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    document_metadata_version: Mapped[int] = mapped_column(Integer, nullable=False)
    analysis_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    is_latest: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    superseded_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    superseded_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)

    provider_name: Mapped[str] = mapped_column(String(64), nullable=False)
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(16), nullable=False)
    detected_language: Mapped[str] = mapped_column(String(16), nullable=False)
    document_classification: Mapped[str] = mapped_column(String(32), nullable=False)
    overall_confidence: Mapped[Decimal] = mapped_column(ExactDecimal(5, 4), nullable=False)

    extracted_payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_totals_json: Mapped[str] = mapped_column(Text, nullable=False)
    prompt_injection_flagged: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    prompt_injection_details_json: Mapped[str] = mapped_column(Text, nullable=False)
    token_usage_json: Mapped[str] = mapped_column(Text, nullable=False)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )

    discrepancies: Mapped[list[DocumentDiscrepancy]] = relationship(
        "DocumentDiscrepancy",
        back_populates="analysis",
        order_by="DocumentDiscrepancy.created_at",
        lazy="selectin",
    )
    reviews: Mapped[list[DocumentExtractionReview]] = relationship(
        "DocumentExtractionReview",
        back_populates="analysis",
        order_by="DocumentExtractionReview.created_at",
        lazy="selectin",
    )


class DocumentDiscrepancy(Base):
    """Append-only deterministic mismatch finding from ExtractionReconciler."""

    __tablename__ = "document_discrepancies"
    __table_args__ = (
        CheckConstraint(
            "severity IN ('INFO', 'WARNING', 'HIGH')",
            name="ck_doc_discrepancies_severity",
        ),
        CheckConstraint(
            "data_source IN "
            "('AI_EXTRACTED_VS_DOC_META', 'AI_INTERNAL_MATH', 'AI_SECURITY_SIGNAL')",
            name="ck_doc_discrepancies_data_source",
        ),
        CheckConstraint(
            "evidence_page IS NULL OR evidence_page >= 1",
            name="ck_doc_discrepancies_page_pos",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    analysis_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("document_ai_analyses.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    request_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("purchase_requests.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("documents.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    discrepancy_code: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    field_path: Mapped[str] = mapped_column(String(120), nullable=False)
    user_declared_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    ai_extracted_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    evidence_quote: Mapped[str | None] = mapped_column(Text, nullable=True)
    evidence_page: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ai_confidence: Mapped[Decimal | None] = mapped_column(ExactDecimal(5, 4), nullable=True)
    data_source: Mapped[str] = mapped_column(String(32), nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )

    analysis: Mapped[DocumentAIAnalysis] = relationship(
        "DocumentAIAnalysis", back_populates="discrepancies"
    )


class DocumentExtractionReview(Base):
    """Append-only human verification or requester correction linked to an AI analysis."""

    __tablename__ = "document_extraction_reviews"
    __table_args__ = (
        CheckConstraint(
            "request_version_at_review >= 1", name="ck_doc_ext_reviews_req_ver_pos"
        ),
        CheckConstraint(
            "previous_review_status IS NULL OR previous_review_status IN "
            "('UNVERIFIED', 'HUMAN_CONFIRMED', 'HUMAN_REJECTED', 'HUMAN_CORRECTED')",
            name="ck_doc_ext_reviews_prev_status",
        ),
        CheckConstraint(
            "new_review_status IN ('HUMAN_CONFIRMED', 'HUMAN_REJECTED', 'HUMAN_CORRECTED')",
            name="ck_doc_ext_reviews_new_status",
        ),
        CheckConstraint(
            "previous_provenance IS NULL OR previous_provenance IN "
            "('AI_EXTRACTED_UNVERIFIED', 'HUMAN_PROVIDED', 'HUMAN_VERIFIED')",
            name="ck_doc_ext_reviews_prev_prov",
        ),
        CheckConstraint(
            "provenance IN ('HUMAN_PROVIDED', 'HUMAN_VERIFIED')",
            name="ck_doc_ext_reviews_provenance",
        ),
        CheckConstraint(
            "reviewer_scope IN ('SELF_REQUESTER', 'DEPARTMENT_SCOPED', "
            "'GLOBAL_PROCUREMENT', 'GLOBAL_FINANCE')",
            name="ck_doc_ext_reviews_scope",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    analysis_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("document_ai_analyses.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("documents.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    request_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("purchase_requests.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    request_version_at_review: Mapped[int] = mapped_column(Integer, nullable=False)
    request_status_at_review: Mapped[str] = mapped_column(String(32), nullable=False)
    previous_review_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    new_review_status: Mapped[str] = mapped_column(String(32), nullable=False)
    previous_provenance: Mapped[str | None] = mapped_column(String(32), nullable=True)
    provenance: Mapped[str] = mapped_column(String(32), nullable=False)
    reviewer_scope: Mapped[str] = mapped_column(String(32), nullable=False)
    reviewer_department_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    corrected_fields_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    review_note: Mapped[str] = mapped_column(Text, nullable=False)
    reviewed_by: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    reviewer_role: Mapped[str] = mapped_column(String(32), nullable=False)
    audit_log_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("audit_logs.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )

    analysis: Mapped[DocumentAIAnalysis] = relationship(
        "DocumentAIAnalysis", back_populates="reviews"
    )


class RequestAISummary(Base):
    """Advisory executive summary locked to request version, docs digest, eval & analyses."""

    __tablename__ = "request_ai_summaries"
    __table_args__ = (
        UniqueConstraint("request_id", "summary_seq", name="uq_req_ai_summaries_req_seq"),
        CheckConstraint("request_version_at_run >= 1", name="ck_req_ai_summaries_req_ver_pos"),
        CheckConstraint("summary_seq >= 1", name="ck_req_ai_summaries_seq_pos"),
        CheckConstraint("language IN ('tr', 'en')", name="ck_req_ai_summaries_language"),
        Index(
            "uq_req_ai_summaries_latest",
            "request_id",
            unique=True,
            sqlite_where=text("is_latest = 1"),
            postgresql_where=text("is_latest IS TRUE"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    job_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("ai_analysis_jobs.id", ondelete="RESTRICT"),
        unique=True,
        nullable=False,
    )
    request_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("purchase_requests.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    request_version_at_run: Mapped[int] = mapped_column(Integer, nullable=False)
    documents_digest_at_run: Mapped[str] = mapped_column(String(64), nullable=False)
    rule_evaluation_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("rule_evaluations.id", ondelete="RESTRICT"),
        nullable=True,
    )
    analyses_digest_at_run: Mapped[str] = mapped_column(String(64), nullable=False)
    summary_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    is_latest: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    superseded_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    superseded_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)

    provider_name: Mapped[str] = mapped_column(String(64), nullable=False)
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False)
    language: Mapped[str] = mapped_column(String(2), nullable=False)
    summary_text: Mapped[str] = mapped_column(Text, nullable=False)
    key_findings_json: Mapped[str] = mapped_column(Text, nullable=False)
    discrepancy_highlights_json: Mapped[str] = mapped_column(Text, nullable=False)
    recommended_human_checks_json: Mapped[str] = mapped_column(Text, nullable=False)
    disclaimer: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )

    citations: Mapped[list[RequestAISummaryCitation]] = relationship(
        "RequestAISummaryCitation",
        back_populates="summary",
        order_by="RequestAISummaryCitation.citation_order",
        lazy="selectin",
    )


class RequestAISummaryCitation(Base):
    """Append-only version-pinned policy citation linking summary text to PolicyChunk."""

    __tablename__ = "request_ai_summary_citations"
    __table_args__ = (
        UniqueConstraint(
            "summary_id", "policy_chunk_id", name="uq_req_ai_summary_citations_sum_chunk"
        ),
        UniqueConstraint(
            "summary_id", "citation_order", name="uq_req_ai_summary_citations_sum_order"
        ),
        CheckConstraint(
            "policy_version >= 1 AND citation_order >= 0",
            name="ck_req_ai_summary_citations_bounds",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    summary_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("request_ai_summaries.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    policy_document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("policy_documents.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    policy_chunk_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("policy_chunks.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    policy_code: Mapped[str] = mapped_column(String(64), nullable=False)
    policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    section_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    heading: Mapped[str] = mapped_column(String(200), nullable=False)
    chunk_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    quoted_excerpt: Mapped[str] = mapped_column(Text, nullable=False)
    citation_order: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )

    summary: Mapped[RequestAISummary] = relationship(
        "RequestAISummary", back_populates="citations"
    )