"""Strict Pydantic schemas for publishing AI document analyses and request summaries."""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.ai.document_processor import DocumentExtractionResult
from app.models.ai import (
    DetectedLanguage,
    DiscrepancyDataSource,
    DiscrepancySeverity,
    DocumentClassification,
    ExtractionReviewStatus,
    TextExtractorBackend,
)
from app.models.policy import PolicyLanguage
from app.schemas.ai import (
    ReconciledDocumentExtraction,
    StrictAIModel,
    StrictDecimalOpt,
    TokenUsage,
    parse_strict_json_object,
)
from app.schemas.ai_jobs import AIJobRead

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _normalize_sha256_hex(value: str, *, field_name: str) -> str:
    cleaned = value.strip()
    if not _SHA256_HEX_RE.fullmatch(cleaned):
        raise ValueError(f"{field_name} must be a 64-character SHA-256 hex digest.")
    return cleaned.lower()


def _clean_nonempty_str(value: str, *, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be empty.")
    return cleaned


class TextArtifactPublishInput(StrictAIModel):
    """Append-only OCR/text artifact snapshot produced before AI extraction."""

    document_sha256: str = Field(min_length=64, max_length=64)
    extractor_backend: TextExtractorBackend
    extractor_version: str = Field(min_length=1, max_length=32)
    detected_language: DetectedLanguage
    ocr_used: bool
    page_count: int = Field(ge=1)
    pages_processed: int = Field(ge=0)
    truncated: bool = False
    char_count: int = Field(ge=0)
    mean_ocr_confidence: StrictDecimalOpt = None
    pages_json: str = Field(min_length=2)
    injection_signals_json: str = Field(default="[]", min_length=2)

    @field_validator("document_sha256")
    @classmethod
    def validate_sha256(cls, value: str) -> str:
        return _normalize_sha256_hex(value, field_name="document_sha256")

    @field_validator("extractor_version")
    @classmethod
    def validate_extractor_version(cls, value: str) -> str:
        return _clean_nonempty_str(value, field_name="extractor_version")

    @field_validator("mean_ocr_confidence")
    @classmethod
    def validate_ocr_confidence(cls, value: Decimal | None) -> Decimal | None:
        if value is None:
            return None
        if value < Decimal("0") or value > Decimal("1"):
            raise ValueError("mean_ocr_confidence must be between 0 and 1.")
        return value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

    @field_validator("pages_json")
    @classmethod
    def validate_pages_json(cls, value: str) -> str:
        parse_strict_json_object(value)
        return value

    @field_validator("injection_signals_json")
    @classmethod
    def validate_injection_signals_json(cls, value: str) -> str:
        parsed = json.loads(value)
        if not isinstance(parsed, list):
            raise ValueError("injection_signals_json must serialize a JSON list.")
        return value

    @model_validator(mode="after")
    def validate_page_bounds(self) -> TextArtifactPublishInput:
        if self.pages_processed > self.page_count:
            raise ValueError("pages_processed must not exceed page_count.")
        return self

    @classmethod
    def from_extraction_result(
        cls, result: DocumentExtractionResult
    ) -> TextArtifactPublishInput:
        """Convert an ADIM 3 DocumentExtractionResult into a strict publish DTO."""
        return cls(
            document_sha256=result.document_sha256,
            extractor_backend=result.extractor_backend,
            extractor_version=result.extractor_version,
            detected_language=result.detected_language,
            ocr_used=result.ocr_used,
            page_count=result.page_count,
            pages_processed=result.pages_processed,
            truncated=result.truncated,
            char_count=result.char_count,
            mean_ocr_confidence=result.mean_ocr_confidence,
            pages_json=result.to_pages_json(),
            injection_signals_json=result.to_injection_signals_json(),
        )


class DocumentAnalysisPublishInput(StrictAIModel):
    """Worker output payload for atomic document analysis publishing."""

    document_id: uuid.UUID
    document_sha256: str = Field(min_length=64, max_length=64)
    document_metadata_version: int = Field(ge=1)
    text_artifact: TextArtifactPublishInput
    reconciled_extraction: ReconciledDocumentExtraction
    token_usage: TokenUsage = Field(default_factory=TokenUsage)
    latency_ms: int = Field(ge=0)

    @field_validator("document_sha256")
    @classmethod
    def validate_sha256(cls, value: str) -> str:
        return _normalize_sha256_hex(value, field_name="document_sha256")


class SummaryCitationPublishInput(StrictAIModel):
    """Version-pinned policy chunk citation attached to an executive request summary."""

    policy_document_id: uuid.UUID
    policy_chunk_id: uuid.UUID
    policy_code: str = Field(min_length=1, max_length=64)
    policy_version: int = Field(ge=1)
    section_ref: str = Field(min_length=1, max_length=64)
    heading: str = Field(min_length=1, max_length=200)
    chunk_sha256: str = Field(min_length=64, max_length=64)
    quoted_excerpt: str = Field(min_length=1, max_length=1000)
    citation_order: int = Field(ge=0)

    @field_validator("chunk_sha256")
    @classmethod
    def validate_chunk_sha256(cls, value: str) -> str:
        return _normalize_sha256_hex(value, field_name="chunk_sha256")

    @field_validator("policy_code", "section_ref", "heading", "quoted_excerpt")
    @classmethod
    def validate_clean_strings(cls, value: str, info: Any) -> str:
        return _clean_nonempty_str(value, field_name=str(info.field_name))


class RequestSummaryPublishInput(StrictAIModel):
    """Worker output payload for atomic advisory request summary publishing."""

    request_id: uuid.UUID
    request_version_at_run: int = Field(ge=1)
    documents_digest_at_run: str = Field(min_length=64, max_length=64)
    rule_evaluation_id: uuid.UUID | None = None
    analyses_digest_at_run: str = Field(min_length=64, max_length=64)
    language: PolicyLanguage
    summary_text: str = Field(min_length=10, max_length=8000)
    key_findings: list[str] = Field(default_factory=list, max_length=50)
    discrepancy_highlights: list[str] = Field(default_factory=list, max_length=50)
    recommended_human_checks: list[str] = Field(default_factory=list, max_length=50)
    disclaimer: str = Field(min_length=10, max_length=1000)
    citations: list[SummaryCitationPublishInput] = Field(default_factory=list, max_length=30)

    @field_validator("documents_digest_at_run", "analyses_digest_at_run")
    @classmethod
    def validate_digests(cls, value: str, info: Any) -> str:
        return _normalize_sha256_hex(value, field_name=str(info.field_name))

    @field_validator("summary_text", "disclaimer")
    @classmethod
    def validate_nonempty_prose(cls, value: str, info: Any) -> str:
        return _clean_nonempty_str(value, field_name=str(info.field_name))

    @model_validator(mode="after")
    def validate_unique_citations(self) -> RequestSummaryPublishInput:
        chunk_ids = [c.policy_chunk_id for c in self.citations]
        orders = [c.citation_order for c in self.citations]
        if len(set(chunk_ids)) != len(chunk_ids):
            raise ValueError("citations must not reference duplicate policy_chunk_id values.")
        if len(set(orders)) != len(orders):
            raise ValueError("citations must use unique citation_order values.")
        return self


class DocumentDiscrepancyRead(BaseModel):
    """Persisted deterministic discrepancy finding attached to a document AI analysis."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    analysis_id: uuid.UUID
    request_id: uuid.UUID
    document_id: uuid.UUID
    discrepancy_code: str
    severity: DiscrepancySeverity
    field_path: str
    user_declared_value: str | None
    ai_extracted_value: str | None
    evidence_quote: str | None
    evidence_page: int | None
    ai_confidence: Decimal | None
    data_source: DiscrepancyDataSource
    detail: str
    created_at: datetime


class DocumentAIAnalysisRead(BaseModel):
    """Persisted immutable document AI analysis snapshot."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    job_id: uuid.UUID
    document_id: uuid.UUID
    request_id: uuid.UUID
    text_artifact_id: uuid.UUID
    document_sha256: str
    document_metadata_version: int
    analysis_seq: int
    is_latest: bool
    superseded_at: datetime | None
    superseded_reason: str | None
    provider_name: str
    model_name: str
    prompt_version: str
    schema_version: str
    detected_language: DetectedLanguage
    document_classification: DocumentClassification
    overall_confidence: Decimal
    extracted_payload_json: str
    normalized_totals_json: str
    prompt_injection_flagged: bool
    prompt_injection_details_json: str
    token_usage_json: str
    latency_ms: int
    created_at: datetime
    discrepancies: list[DocumentDiscrepancyRead] = Field(default_factory=list)


class DocumentAnalysisPublishResult(BaseModel):
    """Outcome envelope returned by atomic document analysis publishing."""

    published: bool
    outcome: Literal["PUBLISHED", "STALE"]
    stale_reason: str | None = None
    job: AIJobRead
    analysis: DocumentAIAnalysisRead | None = None
    text_artifact_id: uuid.UUID | None = None
    superseded_analysis_id: uuid.UUID | None = None
    discrepancy_count: int = 0


class RequestAISummaryCitationRead(BaseModel):
    """Persisted version-pinned policy citation linked to a request summary."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    summary_id: uuid.UUID
    policy_document_id: uuid.UUID
    policy_chunk_id: uuid.UUID
    policy_code: str
    policy_version: int
    section_ref: str
    heading: str
    chunk_sha256: str
    quoted_excerpt: str
    citation_order: int
    created_at: datetime


class RequestAISummaryRead(BaseModel):
    """Persisted advisory request AI summary snapshot with linked policy citations."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    job_id: uuid.UUID
    request_id: uuid.UUID
    request_version_at_run: int
    documents_digest_at_run: str
    rule_evaluation_id: uuid.UUID | None
    analyses_digest_at_run: str
    summary_seq: int
    is_latest: bool
    superseded_at: datetime | None
    superseded_reason: str | None
    provider_name: str
    model_name: str
    prompt_version: str
    language: PolicyLanguage
    summary_text: str
    key_findings_json: str
    discrepancy_highlights_json: str
    recommended_human_checks_json: str
    disclaimer: str
    created_at: datetime
    citations: list[RequestAISummaryCitationRead] = Field(default_factory=list)


class RequestSummaryPublishResult(BaseModel):
    """Outcome envelope returned by atomic request summary publishing."""

    published: bool
    outcome: Literal["PUBLISHED", "STALE"]
    stale_reason: str | None = None
    job: AIJobRead
    summary: RequestAISummaryRead | None = None
    superseded_summary_id: uuid.UUID | None = None
    citation_count: int = 0


class RequestSummarySnapshot(BaseModel):
    """Point-in-time request snapshot used when enqueueing or publishing summary jobs."""

    request_id: uuid.UUID
    request_version: int
    documents_digest: str
    latest_rule_evaluation_id: uuid.UUID | None
    analyses_digest: str


class DocumentAIAnalysisView(BaseModel):
    """Safe API view for a current, published document AI analysis with review flags."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    job_id: uuid.UUID
    document_id: uuid.UUID
    request_id: uuid.UUID
    document_sha256: str
    document_metadata_version: int
    analysis_seq: int
    is_current: Literal[True] = True
    provider_name: str
    model_name: str
    prompt_version: str
    schema_version: str
    detected_language: DetectedLanguage
    document_classification: DocumentClassification
    overall_confidence: Decimal
    extracted_fields: dict[str, Any] = Field(default_factory=dict)
    normalized_totals: dict[str, Any] = Field(default_factory=dict)
    prompt_injection_flagged: bool
    discrepancies: list[DocumentDiscrepancyRead] = Field(default_factory=list)
    human_review_status: ExtractionReviewStatus
    human_verified: bool
    needs_human_review: bool
    review_reasons: list[str] = Field(default_factory=list)
    advisory_only: Literal[True] = True
    advisory_disclaimer: str
    created_at: datetime


class RequestAISummaryView(BaseModel):
    """Safe API view for a current, published non-binding advisory request AI summary."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    job_id: uuid.UUID
    request_id: uuid.UUID
    request_version_at_run: int
    rule_evaluation_id: uuid.UUID | None
    summary_seq: int
    is_current: Literal[True] = True
    provider_name: str
    model_name: str
    prompt_version: str
    language: PolicyLanguage
    summary_text: str
    key_findings: list[str] = Field(default_factory=list)
    discrepancy_highlights: list[str] = Field(default_factory=list)
    recommended_human_checks: list[str] = Field(default_factory=list)
    advisory_only: Literal[True] = True
    is_binding_decision: Literal[False] = False
    disclaimer: str
    citations: list[RequestAISummaryCitationRead] = Field(default_factory=list)
    created_at: datetime
