"""End-to-end advisory AI worker orchestration combining queue, OCR/text, AI, and publisher."""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, selectinload

from app.ai.document_processor import DocumentProcessor
from app.ai.exceptions import (
    AIProviderError,
    DocumentProcessingError,
    sanitize_processing_error_message,
)
from app.ai.prompt_security import build_document_extraction_prompt
from app.ai.providers import AIProvider
from app.ai.reconciler import ExtractionReconciler
from app.core.authorization import (
    CurrentUser,
    assert_can_read_ai_result,
    assert_can_trigger_ai_job,
    resolve_ai_review_queue_scope,
)
from app.core.config import Settings
from app.core.exceptions import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ServiceUnavailableError,
    UnauthorizedError,
    ValidationDomainError,
)
from app.core.types import ensure_utc, utc_now
from app.models.ai import (
    AIAnalysisJob,
    AIJobStatus,
    AIJobType,
    DetectedLanguage,
    DiscrepancySeverity,
    DocumentAIAnalysis,
    DocumentClassification,
    ExtractionReviewStatus,
    RequestAISummary,
)
from app.models.document import Document
from app.models.evaluation import RuleEvaluation
from app.models.policy import PolicyLanguage
from app.models.procurement import PurchaseRequest
from app.models.user import Role, User
from app.schemas.ai import UserDeclaredDocumentSnapshot
from app.schemas.ai_jobs import (
    AIJobEnqueueRequest,
    AIJobEnqueueResult,
    AIJobRead,
    AIJobReapSummary,
)
from app.schemas.ai_results import (
    DocumentAIAnalysisView,
    DocumentAnalysisPublishInput,
    DocumentAnalysisPublishResult,
    DocumentDiscrepancyRead,
    RequestAISummaryCitationRead,
    RequestAISummaryView,
    RequestSummaryPublishInput,
    RequestSummaryPublishResult,
    SummaryCitationPublishInput,
    TextArtifactPublishInput,
)
from app.services.ai_job_queue import AIJobQueueService, normalize_worker_id
from app.services.ai_result_publisher import (
    AIResultPublisherService,
    capture_request_summary_snapshot,
)
from app.services.policy_chunking import extract_safe_search_tokens
from app.services.policy_service import PolicyService

WorkerExecutionOutcome = Literal["COMPLETED", "STALE", "REQUEUED", "FAILED", "FENCED"]

_FENCING_ERROR_CODES: frozenset[str] = frozenset(
    {
        "JOB_FENCING_CANCELLED",
        "JOB_FENCING_STALE_GENERATION",
        "JOB_FENCING_OWNER_MISMATCH",
        "JOB_LEASE_EXPIRED",
        "JOB_HARD_DEADLINE_EXCEEDED",
        "JOB_FENCING_CONFLICT",
        "INVALID_JOB_STATE_TRANSITION",
    }
)


@dataclass(frozen=True)
class WorkerExecutionResult:
    """Structured result describing the outcome of executing one claimed AI job."""

    job: AIJobRead
    outcome: WorkerExecutionOutcome
    document_publish: DocumentAnalysisPublishResult | None = None
    summary_publish: RequestSummaryPublishResult | None = None
    error_code: str | None = None


_LOW_CONFIDENCE_REVIEW_THRESHOLD = Decimal("0.8000")
_UNVERIFIED_DISCLAIMER = (
    "Bu AI belge cikarimi insan tarafindan dogrulanmamistir; "
    "yalnizca danisma amaclidir ve onay veya butce karari yerine gecmez."
)
_VERIFIED_DISCLAIMER = (
    "Bu AI belge cikarimi insan incelemesinden gecmistir; "
    "yalnizca destekleyici bilgi sunar ve nihai karar yetkili onayciya aittir."
)


def _parse_json_object(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
    except ValueError:  # pragma: no cover
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _parse_json_str_list(raw: str) -> list[str]:
    try:
        parsed = json.loads(raw)
    except ValueError:  # pragma: no cover
        return []
    if not isinstance(parsed, list):  # pragma: no cover
        return []
    return [str(item) for item in parsed]


def _assert_non_admin_ai_reader(actor: CurrentUser) -> None:
    if not actor.is_active:
        raise UnauthorizedError("Inactive account.", error_code="INACTIVE_ACCOUNT")
    if actor.role == Role.SYSTEM_ADMIN:
        raise ForbiddenError(
            "System administrators cannot view commercial AI document extraction "
            "or summary results.",
            error_code="INSUFFICIENT_ROLE",
        )


def _is_document_analysis_current(
    doc: Document,
    ana: DocumentAIAnalysis,
    job: AIAnalysisJob | None,
) -> bool:
    return bool(
        doc.is_active
        and ana.is_latest
        and ana.document_sha256 == doc.sha256_hash
        and ana.document_metadata_version == doc.metadata_version
        and job is not None
        and not job.cancel_requested
        and job.status == AIJobStatus.COMPLETED.value
    )


def _build_document_analysis_view(ana: DocumentAIAnalysis) -> DocumentAIAnalysisView:
    ordered_reviews = sorted(ana.reviews, key=lambda r: (ensure_utc(r.created_at), r.id))
    if ordered_reviews:
        review_status = ExtractionReviewStatus(ordered_reviews[-1].new_review_status)
    else:
        review_status = ExtractionReviewStatus.UNVERIFIED

    human_verified = review_status in {
        ExtractionReviewStatus.HUMAN_CONFIRMED,
        ExtractionReviewStatus.HUMAN_CORRECTED,
    }
    needs_human_review = not human_verified

    reasons: list[str] = []
    if review_status == ExtractionReviewStatus.UNVERIFIED:
        reasons.append("UNVERIFIED_AI_EXTRACTION")
    elif review_status == ExtractionReviewStatus.HUMAN_REJECTED:
        reasons.append("HUMAN_REVIEW_REJECTED")
    if ana.prompt_injection_flagged:
        reasons.append("PROMPT_INJECTION_SIGNAL")
    if any(d.severity == DiscrepancySeverity.HIGH.value for d in ana.discrepancies):
        reasons.append("HIGH_SEVERITY_DISCREPANCY")
    elif ana.discrepancies:
        reasons.append("DISCREPANCIES_PRESENT")
    if ana.overall_confidence < _LOW_CONFIDENCE_REVIEW_THRESHOLD:
        reasons.append("LOW_OVERALL_CONFIDENCE")

    return DocumentAIAnalysisView(
        id=ana.id,
        job_id=ana.job_id,
        document_id=ana.document_id,
        request_id=ana.request_id,
        document_sha256=ana.document_sha256,
        document_metadata_version=ana.document_metadata_version,
        analysis_seq=ana.analysis_seq,
        provider_name=ana.provider_name,
        model_name=ana.model_name,
        prompt_version=ana.prompt_version,
        schema_version=ana.schema_version,
        detected_language=DetectedLanguage(ana.detected_language),
        document_classification=DocumentClassification(ana.document_classification),
        overall_confidence=ana.overall_confidence,
        extracted_fields=_parse_json_object(ana.extracted_payload_json),
        normalized_totals=_parse_json_object(ana.normalized_totals_json),
        prompt_injection_flagged=bool(ana.prompt_injection_flagged),
        discrepancies=[
            DocumentDiscrepancyRead.model_validate(d) for d in ana.discrepancies
        ],
        human_review_status=review_status,
        human_verified=human_verified,
        needs_human_review=needs_human_review,
        review_reasons=reasons,
        advisory_disclaimer=(
            _VERIFIED_DISCLAIMER if human_verified else _UNVERIFIED_DISCLAIMER
        ),
        created_at=ana.created_at,
    )


def _build_request_summary_view(summary: RequestAISummary) -> RequestAISummaryView:
    ordered_citations = sorted(summary.citations, key=lambda c: c.citation_order)
    return RequestAISummaryView(
        id=summary.id,
        job_id=summary.job_id,
        request_id=summary.request_id,
        request_version_at_run=summary.request_version_at_run,
        rule_evaluation_id=summary.rule_evaluation_id,
        summary_seq=summary.summary_seq,
        provider_name=summary.provider_name,
        model_name=summary.model_name,
        prompt_version=summary.prompt_version,
        language=PolicyLanguage(summary.language),
        summary_text=summary.summary_text,
        key_findings=_parse_json_str_list(summary.key_findings_json),
        discrepancy_highlights=_parse_json_str_list(summary.discrepancy_highlights_json),
        recommended_human_checks=_parse_json_str_list(
            summary.recommended_human_checks_json
        ),
        disclaimer=summary.disclaimer,
        citations=[
            RequestAISummaryCitationRead.model_validate(c) for c in ordered_citations
        ],
        created_at=summary.created_at,
    )


def classify_worker_exception(exc: Exception) -> tuple[str, str, bool]:
    """Classify worker runtime exceptions into `(error_code, safe_detail, retryable)`."""
    if isinstance(exc, DocumentProcessingError):
        return (
            exc.error_code,
            sanitize_processing_error_message(exc.message),
            bool(exc.retryable),
        )
    if isinstance(exc, AIProviderError):
        return (
            exc.error_code,
            sanitize_processing_error_message(exc.message),
            bool(exc.retryable),
        )
    if isinstance(exc, TimeoutError):
        raw = str(exc) or "Worker execution timed out."
        return (
            "WORKER_EXECUTION_TIMEOUT",
            sanitize_processing_error_message(raw),
            True,
        )
    raw_msg = str(exc) or "Unexpected AI worker processing error."
    return (
        "WORKER_INTERNAL_ERROR",
        sanitize_processing_error_message(raw_msg),
        False,
    )


class AIAnalysisService:
    """Coordinates enqueueing, claimed worker processing, and fenced atomic publishing."""

    def __init__(
        self,
        *,
        settings: Settings,
        engine: Engine,
        job_queue: AIJobQueueService,
        result_publisher: AIResultPublisherService,
        document_processor: DocumentProcessor,
        ai_provider: AIProvider,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.settings = settings
        self.engine = engine
        self.job_queue = job_queue
        self.result_publisher = result_publisher
        self.document_processor = document_processor
        self.ai_provider = ai_provider
        self._clock = clock

    def _now(self) -> datetime:
        return ensure_utc(self._clock())

    def enqueue_document_analysis(
        self,
        actor: CurrentUser,
        *,
        request_id: uuid.UUID,
        document_id: uuid.UUID,
        prompt_version: str = "v1",
        max_attempts: int | None = None,
        idempotency_key: str | None = None,
        client_ip: str | None = None,
    ) -> AIJobEnqueueResult:
        """Enqueue a bounded document analysis job via AIJobQueueService."""
        payload = AIJobEnqueueRequest(
            job_type=AIJobType.DOCUMENT_ANALYSIS,
            request_id=request_id,
            document_id=document_id,
            provider_name=self.ai_provider.provider_name,
            model_name=self.ai_provider.model_name,
            prompt_version=prompt_version,
            max_attempts=max_attempts,
            idempotency_key=idempotency_key,
        )
        return self.job_queue.enqueue_job(actor, payload, client_ip=client_ip)

    def enqueue_request_summary(
        self,
        actor: CurrentUser,
        *,
        request_id: uuid.UUID,
        prompt_version: str = "v1",
        max_attempts: int | None = None,
        idempotency_key: str | None = None,
        client_ip: str | None = None,
    ) -> AIJobEnqueueResult:
        """Capture authoritative snapshot digests and enqueue a request summary job."""
        if not actor.is_active:  # pragma: no cover
            raise UnauthorizedError("Inactive account.", error_code="INACTIVE_ACCOUNT")
        if self.settings.AI_PROVIDER == "disabled":
            raise ServiceUnavailableError(
                "AI analysis is currently disabled by configuration.",
                error_code="AI_PROVIDER_DISABLED",
            )
        with Session(bind=self.engine, autoflush=False, expire_on_commit=False) as db:
            req = db.execute(
                select(PurchaseRequest).where(PurchaseRequest.id == request_id)
            ).scalar_one_or_none()
            if req is None:
                raise NotFoundError(
                    "Purchase request not found.",
                    error_code="REQUEST_NOT_FOUND",
                )
            assert_can_trigger_ai_job(
                actor,
                requester_id=req.requester_id,
                department_id=req.department_id,
            )
            snap = capture_request_summary_snapshot(db, request_id=request_id)

        payload = AIJobEnqueueRequest(
            job_type=AIJobType.REQUEST_SUMMARY,
            request_id=request_id,
            document_id=None,
            provider_name=self.ai_provider.provider_name,
            model_name=self.ai_provider.model_name,
            prompt_version=prompt_version,
            rule_evaluation_id_at_enqueue=snap.latest_rule_evaluation_id,
            analyses_digest_at_enqueue=snap.analyses_digest,
            max_attempts=max_attempts,
            idempotency_key=idempotency_key,
        )
        return self.job_queue.enqueue_job(actor, payload, client_ip=client_ip)

    def cancel_job(
        self,
        actor: CurrentUser,
        *,
        job_id: uuid.UUID,
        reason: str | None = None,
        client_ip: str | None = None,
    ) -> AIJobRead:
        """Atomically cancel a queued or active AI analysis job."""
        return self.job_queue.cancel_job(
            actor, job_id=job_id, reason=reason, client_ip=client_ip
        )

    def reap_expired_jobs(
        self,
        *,
        reaper_id: str,
        batch_size: int = 20,
    ) -> AIJobReapSummary:
        """Trigger one concurrent-safe reaper pass over expired or hard-deadlined jobs."""
        return self.job_queue.reap_expired_jobs(reaper_id=reaper_id, batch_size=batch_size)

    def process_next_job(
        self,
        *,
        worker_id: str,
        job_type: AIJobType | None = None,
        cancel_event: threading.Event | None = None,
    ) -> WorkerExecutionResult | None:
        """Claim the next eligible queued job and run the fenced execution pipeline."""
        owner = normalize_worker_id(worker_id, field_name="worker_id")
        claimed = self.job_queue.claim_next_job(worker_id=owner, job_type=job_type)
        if claimed is None:
            return None
        return self.execute_claimed_job(
            job=claimed,
            worker_id=owner,
            cancel_event=cancel_event,
        )

    def _read_job_snapshot(self, job_id: uuid.UUID) -> AIJobRead | None:
        with Session(bind=self.engine, autoflush=False, expire_on_commit=False) as db:
            row = db.execute(
                select(AIAnalysisJob).where(AIAnalysisJob.id == job_id)
            ).scalar_one_or_none()
            return AIJobRead.model_validate(row) if row is not None else None

    def execute_claimed_job(
        self,
        *,
        job: AIJobRead,
        worker_id: str,
        cancel_event: threading.Event | None = None,
    ) -> WorkerExecutionResult:
        """Execute one already-claimed job strictly honoring queue and publisher fencing."""
        owner = normalize_worker_id(worker_id, field_name="worker_id")
        try:
            if job.job_type == AIJobType.DOCUMENT_ANALYSIS:
                return self._execute_document_analysis_job(
                    job=job,
                    worker_id=owner,
                    cancel_event=cancel_event,
                )
            if job.job_type == AIJobType.REQUEST_SUMMARY:
                return self._execute_request_summary_job(
                    job=job,
                    worker_id=owner,
                )
            raise ValidationDomainError(  # pragma: no cover
                f"Unsupported AI job type: {job.job_type}",
                error_code="INVALID_JOB_TYPE",
            )
        except ConflictError as exc:
            if exc.error_code in _FENCING_ERROR_CODES:
                latest = self._read_job_snapshot(job.id) or job
                return WorkerExecutionResult(
                    job=latest,
                    outcome="FENCED",
                    error_code=exc.error_code,
                )
            return self._record_worker_failure(
                job=job,
                worker_id=owner,
                exc=exc,
            )
        except Exception as exc:
            return self._record_worker_failure(
                job=job,
                worker_id=owner,
                exc=exc,
            )

    def _record_worker_failure(
        self,
        *,
        job: AIJobRead,
        worker_id: str,
        exc: Exception,
    ) -> WorkerExecutionResult:
        err_code, err_detail, retryable = classify_worker_exception(exc)
        try:
            updated = self.job_queue.fail_job(
                job_id=job.id,
                worker_id=worker_id,
                lease_generation=job.lease_generation,
                error_code=err_code,
                error_detail=err_detail,
                retryable=retryable,
            )
        except ConflictError as fence_exc:
            if fence_exc.error_code in _FENCING_ERROR_CODES:
                latest = self._read_job_snapshot(job.id) or job
                return WorkerExecutionResult(
                    job=latest,
                    outcome="FENCED",
                    error_code=fence_exc.error_code,
                )
            raise  # pragma: no cover

        outcome: WorkerExecutionOutcome = (
            "REQUEUED" if updated.status == AIJobStatus.QUEUED else "FAILED"
        )
        return WorkerExecutionResult(
            job=updated,
            outcome=outcome,
            error_code=updated.error_code or err_code,
        )

    def _execute_document_analysis_job(
        self,
        *,
        job: AIJobRead,
        worker_id: str,
        cancel_event: threading.Event | None,
    ) -> WorkerExecutionResult:
        with Session(bind=self.engine, autoflush=False, expire_on_commit=False) as db:
            doc = (
                db.execute(
                    select(Document).where(
                        Document.id == job.document_id,
                        Document.request_id == job.request_id,
                    )
                ).scalar_one_or_none()
                if job.document_id is not None
                else None
            )

        if (
            doc is None
            or job.document_id is None
            or job.document_sha256 is None
            or job.document_metadata_version is None
        ):
            stale_job = self.job_queue.complete_job(
                job_id=job.id,
                worker_id=worker_id,
                lease_generation=job.lease_generation,
                terminal_status=AIJobStatus.STALE,
            )
            return WorkerExecutionResult(
                job=stale_job,
                outcome="STALE",
                error_code="DOCUMENT_NOT_FOUND",
            )

        user_declared = UserDeclaredDocumentSnapshot(
            document_number=doc.document_number,
            vendor_tax_id_declared=doc.vendor_tax_id_declared,
            document_amount=doc.document_amount,
            document_currency=doc.document_currency,
            document_date=doc.document_date,
            valid_until=doc.valid_until,
        )

        # Stage 1 (EXTRACTING_TEXT): verify SHA-256 and parse inside isolated subprocess
        extraction_source = self.document_processor.extract_document_text(
            storage_key=doc.storage_key,
            expected_sha256=job.document_sha256,
            expected_mime_type=doc.mime_type_verified,
            cancel_event=cancel_event,
        )

        # Confirm fencing before advancing into AI invocation stage
        self.job_queue.heartbeat_job(
            job_id=job.id,
            worker_id=worker_id,
            lease_generation=job.lease_generation,
        )
        self.job_queue.advance_job_stage(
            job_id=job.id,
            worker_id=worker_id,
            lease_generation=job.lease_generation,
            target_status=AIJobStatus.RUNNING_AI,
        )

        # Stage 2 (RUNNING_AI): prompt hygiene + configured AIProvider extraction
        redact_pii = (
            self.settings.AI_REDACT_PII_BEFORE_EXTERNAL_LLM
            if self.ai_provider.provider_name != "mock"
            else False
        )
        built_prompt = build_document_extraction_prompt(
            extraction_source,
            redact_pii=redact_pii,
            max_input_chars=self.settings.AI_MAX_INPUT_CHARS,
        )
        provider_resp = self.ai_provider.extract_document_fields(
            extraction_source,
            prompt=built_prompt,
        )

        self.job_queue.heartbeat_job(
            job_id=job.id,
            worker_id=worker_id,
            lease_generation=job.lease_generation,
        )
        self.job_queue.advance_job_stage(
            job_id=job.id,
            worker_id=worker_id,
            lease_generation=job.lease_generation,
            target_status=AIJobStatus.VALIDATING,
        )

        # Stage 3 (VALIDATING): evidence quote verification, normalization & math reconciliation
        locale_hint: Literal["tr", "en"] | None = (
            "tr"
            if extraction_source.detected_language == DetectedLanguage.TR
            else (
                "en"
                if extraction_source.detected_language == DetectedLanguage.EN
                else None
            )
        )
        reconciled = ExtractionReconciler.reconcile(
            raw_extraction=provider_resp.parsed_extraction,
            extraction_source=extraction_source,
            user_declared_metadata=user_declared,
            date_locale_hint=locale_hint,
        )

        publish_input = DocumentAnalysisPublishInput(
            document_id=job.document_id,
            document_sha256=job.document_sha256,
            document_metadata_version=job.document_metadata_version,
            text_artifact=TextArtifactPublishInput.from_extraction_result(extraction_source),
            reconciled_extraction=reconciled,
            token_usage=provider_resp.token_usage,
            latency_ms=provider_resp.latency_ms,
        )

        # Stage 4: atomic publish via AIResultPublisherService (fencing + stale + supersede)
        pub_result = self.result_publisher.publish_document_analysis(
            job_id=job.id,
            worker_id=worker_id,
            lease_generation=job.lease_generation,
            payload=publish_input,
        )
        return WorkerExecutionResult(
            job=pub_result.job,
            outcome="COMPLETED" if pub_result.published else "STALE",
            document_publish=pub_result,
            error_code=pub_result.stale_reason,
        )

    def _collect_policy_citations(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        req: PurchaseRequest,
        evaluation: RuleEvaluation | None,
    ) -> list[SummaryCitationPublishInput]:
        candidate_queries: list[str] = []
        if evaluation is not None:
            for finding in evaluation.findings:
                if not finding.passed and finding.policy_ref:
                    candidate_queries.append(finding.policy_ref)
        candidate_queries.extend([req.category, req.title])

        citations: list[SummaryCitationPublishInput] = []
        seen_chunks: set[uuid.UUID] = set()
        for raw_query in candidate_queries:
            try:
                tokens = extract_safe_search_tokens(raw_query)
            except ValidationDomainError:  # pragma: no cover
                continue
            if not tokens:  # pragma: no cover
                continue
            search_query = " ".join(tokens[:6])
            search_res = PolicyService.search_policies(
                db,
                actor=actor,
                query=search_query,
                department_id=None,
                include_inactive=False,
                limit=3,
            )
            for hit in search_res.hits:
                if hit.policy_chunk_id in seen_chunks:  # pragma: no cover
                    continue
                seen_chunks.add(hit.policy_chunk_id)
                excerpt = hit.content.strip()[:240]
                if not excerpt:  # pragma: no cover
                    continue
                citations.append(
                    SummaryCitationPublishInput(
                        policy_document_id=hit.policy_document_id,
                        policy_chunk_id=hit.policy_chunk_id,
                        policy_code=hit.policy_code,
                        policy_version=hit.policy_version,
                        section_ref=hit.section_ref,
                        heading=hit.heading,
                        chunk_sha256=hit.chunk_sha256,
                        quoted_excerpt=excerpt,
                        citation_order=len(citations),
                    )
                )
                if len(citations) >= 3:
                    return citations
        return citations

    def _execute_request_summary_job(
        self,
        *,
        job: AIJobRead,
        worker_id: str,
    ) -> WorkerExecutionResult:
        with Session(bind=self.engine, autoflush=False, expire_on_commit=False) as db:
            req = db.execute(
                select(PurchaseRequest).where(PurchaseRequest.id == job.request_id)
            ).scalar_one_or_none()
            user_row = db.execute(
                select(User).where(User.id == job.requested_by)
            ).scalar_one_or_none()
            if req is None or user_row is None:  # pragma: no cover
                stale_job = self.job_queue.complete_job(
                    job_id=job.id,
                    worker_id=worker_id,
                    lease_generation=job.lease_generation,
                    terminal_status=AIJobStatus.STALE,
                )
                return WorkerExecutionResult(
                    job=stale_job,
                    outcome="STALE",
                    error_code="REQUEST_NOT_FOUND",
                )

            actor = CurrentUser(
                id=user_row.id,
                email=user_row.email,
                full_name=user_row.full_name,
                role=Role(user_row.role),
                department_id=user_row.department_id,
                token_version=user_row.token_version,
                is_active=user_row.is_active,
            )
            latest_analyses = list(
                db.execute(
                    select(DocumentAIAnalysis)
                    .options(selectinload(DocumentAIAnalysis.discrepancies))
                    .where(
                        DocumentAIAnalysis.request_id == req.id,
                        DocumentAIAnalysis.is_latest.is_(True),
                    )
                    .order_by(DocumentAIAnalysis.document_id.asc())
                )
                .scalars()
                .all()
            )
            evaluation = (
                db.execute(
                    select(RuleEvaluation)
                    .options(selectinload(RuleEvaluation.findings))
                    .where(RuleEvaluation.id == job.rule_evaluation_id_at_enqueue)
                ).scalar_one_or_none()
                if job.rule_evaluation_id_at_enqueue is not None
                else None
            )
            citations = self._collect_policy_citations(
                db,
                actor=actor,
                req=req,
                evaluation=evaluation,
            )
            snap = capture_request_summary_snapshot(db, request_id=req.id)

        key_findings: list[str] = [
            f"Talep {req.request_number} ({req.category}) toplam tutari: "
            f"{req.declared_amount} {req.currency}.",
            f"Guncel belgelenmis AI analiz sayisi: {len(latest_analyses)}.",
        ]
        if evaluation is not None:
            key_findings.append(
                f"Kural degerlendirmesi risk seviyesi: {evaluation.risk_level} "
                f"(skor: {evaluation.risk_score})."
            )

        discrepancy_highlights: list[str] = []
        recommended_checks: list[str] = []
        for ana in latest_analyses:
            for disc in ana.discrepancies:
                discrepancy_highlights.append(
                    f"[{disc.severity}] {disc.discrepancy_code}: {disc.detail[:180]}"
                )
            if ana.prompt_injection_flagged:  # pragma: no cover
                recommended_checks.append(
                    f"Belge {ana.document_id} iceriginde prompt-injection sinyali "
                    "manuel olarak incelenmelidir."
                )

        if not recommended_checks:
            recommended_checks.append(
                "AI cikarimlari baglayici degildir; tedarikci, tutar ve vergi numarasi "
                "insan onayci tarafindan dogrulanmalidir."
            )

        summary_text = (
            f"{req.request_number} numarali talep (surum {job.request_version_at_enqueue}) "
            f"icin danisma amacli AI yonetici ozeti: {len(latest_analyses)} adet belge "
            f"analizi ve {len(discrepancy_highlights)} adet uyusmazlik bulgusu derlenmistir."
        )

        self.job_queue.heartbeat_job(
            job_id=job.id,
            worker_id=worker_id,
            lease_generation=job.lease_generation,
        )
        self.job_queue.advance_job_stage(
            job_id=job.id,
            worker_id=worker_id,
            lease_generation=job.lease_generation,
            target_status=AIJobStatus.VALIDATING,
        )

        payload = RequestSummaryPublishInput(
            request_id=req.id,
            request_version_at_run=job.request_version_at_enqueue,
            documents_digest_at_run=job.documents_digest_at_enqueue,
            rule_evaluation_id=job.rule_evaluation_id_at_enqueue,
            analyses_digest_at_run=job.analyses_digest_at_enqueue or snap.analyses_digest,
            language=PolicyLanguage.TR,
            summary_text=summary_text,
            key_findings=key_findings[:50],
            discrepancy_highlights=discrepancy_highlights[:50],
            recommended_human_checks=recommended_checks[:50],
            disclaimer=(
                "Bu AI ozeti yalnizca bilgilendirme ve danisma amaclidir; "
                "onay, ret veya butce rezervasyon karari yerine gecmez."
            ),
            citations=citations,
        )

        pub_result = self.result_publisher.publish_request_summary(
            job_id=job.id,
            worker_id=worker_id,
            lease_generation=job.lease_generation,
            payload=payload,
        )
        return WorkerExecutionResult(
            job=pub_result.job,
            outcome="COMPLETED" if pub_result.published else "STALE",
            summary_publish=pub_result,
            error_code=pub_result.stale_reason,
        )

    @staticmethod
    def _load_authorized_request_for_ai_read(
        db: Session,
        actor: CurrentUser,
        *,
        request_id: uuid.UUID,
    ) -> PurchaseRequest:
        _assert_non_admin_ai_reader(actor)
        req = db.execute(
            select(PurchaseRequest).where(PurchaseRequest.id == request_id)
        ).scalar_one_or_none()
        if req is None:
            raise NotFoundError(
                "Purchase request not found.",
                error_code="REQUEST_NOT_FOUND",
            )
        assert_can_read_ai_result(
            actor,
            requester_id=req.requester_id,
            department_id=req.department_id,
        )
        return req

    def get_job(
        self,
        db: Session,
        actor: CurrentUser,
        *,
        job_id: uuid.UUID,
    ) -> AIJobRead:
        """Read one AI job enforcing request/department read scope."""
        return self.job_queue.get_job(db, actor, job_id=job_id)

    def list_request_jobs(
        self,
        db: Session,
        actor: CurrentUser,
        *,
        request_id: uuid.UUID,
    ) -> list[AIJobRead]:
        """List AI jobs for one purchase request enforcing read scope."""
        return self.job_queue.list_request_jobs(db, actor, request_id=request_id)

    def get_current_document_analysis(
        self,
        db: Session,
        actor: CurrentUser,
        *,
        document_id: uuid.UUID,
    ) -> DocumentAIAnalysisView:
        """Return only the current, published, non-stale AI analysis for one document."""
        _assert_non_admin_ai_reader(actor)
        doc = db.execute(
            select(Document).where(Document.id == document_id)
        ).scalar_one_or_none()
        if doc is None:
            raise NotFoundError("Document not found.", error_code="DOCUMENT_NOT_FOUND")

        req = db.execute(
            select(PurchaseRequest).where(PurchaseRequest.id == doc.request_id)
        ).scalar_one_or_none()
        if req is None:  # pragma: no cover
            raise NotFoundError(
                "Purchase request not found.",
                error_code="REQUEST_NOT_FOUND",
            )
        assert_can_read_ai_result(
            actor,
            requester_id=req.requester_id,
            department_id=req.department_id,
        )
        if not doc.is_active:
            raise NotFoundError(
                "No current AI analysis exists for inactive document.",
                error_code="AI_ANALYSIS_STALE",
            )

        ana = db.execute(
            select(DocumentAIAnalysis)
            .options(
                selectinload(DocumentAIAnalysis.discrepancies),
                selectinload(DocumentAIAnalysis.reviews),
            )
            .where(
                DocumentAIAnalysis.document_id == doc.id,
                DocumentAIAnalysis.is_latest.is_(True),
            )
        ).scalar_one_or_none()
        if ana is None:
            raise NotFoundError(
                "No published AI analysis exists for this document.",
                error_code="AI_ANALYSIS_NOT_FOUND",
            )

        job = db.execute(
            select(AIAnalysisJob).where(AIAnalysisJob.id == ana.job_id)
        ).scalar_one_or_none()
        if not _is_document_analysis_current(doc, ana, job):
            raise NotFoundError(
                "Latest AI analysis is stale for the current document version.",
                error_code="AI_ANALYSIS_STALE",
            )
        return _build_document_analysis_view(ana)

    def list_current_request_analyses(
        self,
        db: Session,
        actor: CurrentUser,
        *,
        request_id: uuid.UUID,
    ) -> list[DocumentAIAnalysisView]:
        """Return only current, non-stale AI document analyses for a purchase request."""
        self._load_authorized_request_for_ai_read(db, actor, request_id=request_id)

        rows = db.execute(
            select(DocumentAIAnalysis, Document, AIAnalysisJob)
            .join(Document, Document.id == DocumentAIAnalysis.document_id)
            .outerjoin(AIAnalysisJob, AIAnalysisJob.id == DocumentAIAnalysis.job_id)
            .options(
                selectinload(DocumentAIAnalysis.discrepancies),
                selectinload(DocumentAIAnalysis.reviews),
            )
            .where(
                DocumentAIAnalysis.request_id == request_id,
                DocumentAIAnalysis.is_latest.is_(True),
                Document.is_active.is_(True),
            )
            .order_by(DocumentAIAnalysis.created_at.asc(), DocumentAIAnalysis.id.asc())
        ).all()

        views: list[DocumentAIAnalysisView] = []
        for ana, doc, job in rows:
            if _is_document_analysis_current(doc, ana, job):
                views.append(_build_document_analysis_view(ana))
        return views

    def get_current_request_summary(
        self,
        db: Session,
        actor: CurrentUser,
        *,
        request_id: uuid.UUID,
    ) -> RequestAISummaryView:
        """Return only the current, non-stale advisory AI summary for a purchase request."""
        req = self._load_authorized_request_for_ai_read(
            db, actor, request_id=request_id
        )
        summary = db.execute(
            select(RequestAISummary)
            .options(selectinload(RequestAISummary.citations))
            .where(
                RequestAISummary.request_id == req.id,
                RequestAISummary.is_latest.is_(True),
            )
        ).scalar_one_or_none()
        if summary is None:
            raise NotFoundError(
                "No published AI summary exists for this purchase request.",
                error_code="AI_SUMMARY_NOT_FOUND",
            )

        job = db.execute(
            select(AIAnalysisJob).where(AIAnalysisJob.id == summary.job_id)
        ).scalar_one_or_none()
        snap = capture_request_summary_snapshot(db, request_id=req.id)

        doc_analysis_rows = db.execute(
            select(Document, DocumentAIAnalysis, AIAnalysisJob)
            .outerjoin(
                DocumentAIAnalysis,
                (DocumentAIAnalysis.document_id == Document.id)
                & DocumentAIAnalysis.is_latest.is_(True),
            )
            .outerjoin(AIAnalysisJob, AIAnalysisJob.id == DocumentAIAnalysis.job_id)
            .where(Document.request_id == req.id, Document.is_active.is_(True))
        ).all()
        has_stale_doc_analysis = any(
            ana is not None and not _is_document_analysis_current(doc, ana, ana_job)
            for doc, ana, ana_job in doc_analysis_rows
        )

        is_current = (
            job is not None
            and not job.cancel_requested
            and job.status == AIJobStatus.COMPLETED.value
            and summary.request_version_at_run == snap.request_version
            and summary.documents_digest_at_run == snap.documents_digest
            and summary.rule_evaluation_id == snap.latest_rule_evaluation_id
            and summary.analyses_digest_at_run == snap.analyses_digest
            and not has_stale_doc_analysis
        )
        if not is_current:
            raise NotFoundError(
                "Latest AI summary is stale for the current purchase request state.",
                error_code="AI_SUMMARY_STALE",
            )
        return _build_request_summary_view(summary)

    def list_analyses_requiring_human_review(
        self,
        db: Session,
        actor: CurrentUser,
        *,
        requested_department_id: uuid.UUID | None = None,
        limit: int = 50,
    ) -> list[DocumentAIAnalysisView]:
        """List current document AI analyses needing human verification within actor scope."""
        req_filter, dept_filter = resolve_ai_review_queue_scope(
            actor, requested_department_id
        )
        stmt = (
            select(DocumentAIAnalysis, Document, AIAnalysisJob)
            .join(Document, Document.id == DocumentAIAnalysis.document_id)
            .join(PurchaseRequest, PurchaseRequest.id == DocumentAIAnalysis.request_id)
            .join(AIAnalysisJob, AIAnalysisJob.id == DocumentAIAnalysis.job_id)
            .options(
                selectinload(DocumentAIAnalysis.discrepancies),
                selectinload(DocumentAIAnalysis.reviews),
            )
            .where(
                DocumentAIAnalysis.is_latest.is_(True),
                Document.is_active.is_(True),
                DocumentAIAnalysis.document_sha256 == Document.sha256_hash,
                DocumentAIAnalysis.document_metadata_version == Document.metadata_version,
                AIAnalysisJob.status == AIJobStatus.COMPLETED.value,
                AIAnalysisJob.cancel_requested.is_(False),
            )
            .order_by(DocumentAIAnalysis.created_at.desc(), DocumentAIAnalysis.id.desc())
        )
        if req_filter is not None:
            stmt = stmt.where(PurchaseRequest.requester_id == req_filter)
        if dept_filter is not None:
            stmt = stmt.where(PurchaseRequest.department_id == dept_filter)

        rows = db.execute(stmt).all()
        pending: list[DocumentAIAnalysisView] = []
        for ana, doc, job in rows:
            if not _is_document_analysis_current(doc, ana, job):  # pragma: no cover
                continue
            view = _build_document_analysis_view(ana)
            if view.needs_human_review:
                pending.append(view)
                if len(pending) >= limit:
                    break
        return pending
