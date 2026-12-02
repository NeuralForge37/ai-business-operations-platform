"""Atomic, fenced publishing of document AI analyses and executive request summaries."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any, cast

from sqlalchemy import CursorResult, Engine, Select, and_, or_, select, update
from sqlalchemy.orm import Session, selectinload

from app.core.config import Settings
from app.core.database import run_locked_write_transaction
from app.core.exceptions import ConflictError, NotFoundError, ValidationDomainError
from app.core.types import ensure_utc, utc_now
from app.models.ai import (
    AIAnalysisJob,
    AIJobStatus,
    AIJobType,
    DocumentAIAnalysis,
    DocumentDiscrepancy,
    DocumentTextArtifact,
    RequestAISummary,
    RequestAISummaryCitation,
)
from app.models.audit import AuditActorType, AuditEventCategory
from app.models.document import Document
from app.models.evaluation import RuleEvaluation
from app.models.policy import PolicyChunk
from app.models.procurement import PurchaseRequest
from app.schemas.ai_jobs import AIJobRead
from app.schemas.ai_results import (
    DocumentAIAnalysisRead,
    DocumentAnalysisPublishInput,
    DocumentAnalysisPublishResult,
    RequestAISummaryRead,
    RequestSummaryPublishInput,
    RequestSummaryPublishResult,
    RequestSummarySnapshot,
)
from app.services.ai_job_queue import (
    assert_worker_fencing,
    build_lock_job_by_id_stmt,
    normalize_worker_id,
    sanitize_job_error_code,
    sanitize_job_error_detail,
    validate_job_transition,
)
from app.services.audit_service import AuditService, canonical_json
from app.services.evaluation_service import compute_documents_digest

DOCUMENT_PUBLISH_LOCK_ORDER: tuple[str, ...] = (
    "purchase_requests",
    "documents",
    "document_ai_analyses",
    "ai_analysis_jobs",
    "audit_chain_state",
)

SUMMARY_PUBLISH_LOCK_ORDER: tuple[str, ...] = (
    "purchase_requests",
    "documents",
    "document_ai_analyses",
    "ai_analysis_jobs",
    "request_ai_summaries",
    "audit_chain_state",
)


def compute_analyses_digest(analyses: Sequence[DocumentAIAnalysis]) -> str:
    """Compute canonical SHA-256 digest over latest document AI analyses."""
    ordered = sorted(analyses, key=lambda a: (str(a.document_id), str(a.id)))
    payload = [
        {
            "id": str(a.id),
            "job_id": str(a.job_id),
            "document_id": str(a.document_id),
            "document_sha256": a.document_sha256,
            "document_metadata_version": a.document_metadata_version,
            "analysis_seq": a.analysis_seq,
            "text_artifact_id": str(a.text_artifact_id),
            "schema_version": a.schema_version,
            "provider_name": a.provider_name,
            "model_name": a.model_name,
            "prompt_version": a.prompt_version,
        }
        for a in ordered
    ]
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def get_latest_rule_evaluation_id(
    db: Session,
    *,
    request_id: uuid.UUID,
) -> uuid.UUID | None:
    """Return ID of the most recent RuleEvaluation for a request, if any."""
    return db.execute(
        select(RuleEvaluation.id)
        .where(RuleEvaluation.request_id == request_id)
        .order_by(RuleEvaluation.evaluated_at.desc(), RuleEvaluation.id.desc())
        .limit(1)
    ).scalar_one_or_none()


def capture_request_summary_snapshot(
    db: Session,
    *,
    request_id: uuid.UUID,
) -> RequestSummarySnapshot:
    """Read-only helper capturing authoritative request/docs/eval/analyses snapshot."""
    req = db.execute(
        select(PurchaseRequest).where(PurchaseRequest.id == request_id)
    ).scalar_one_or_none()
    if req is None:
        raise NotFoundError("Purchase request not found.", error_code="REQUEST_NOT_FOUND")

    active_docs = list(
        db.execute(
            select(Document)
            .where(Document.request_id == request_id, Document.is_active.is_(True))
            .order_by(Document.id.asc())
        )
        .scalars()
        .all()
    )
    latest_analyses = list(
        db.execute(
            select(DocumentAIAnalysis)
            .where(
                DocumentAIAnalysis.request_id == request_id,
                DocumentAIAnalysis.is_latest.is_(True),
            )
            .order_by(DocumentAIAnalysis.document_id.asc(), DocumentAIAnalysis.id.asc())
        )
        .scalars()
        .all()
    )
    latest_eval_id = get_latest_rule_evaluation_id(db, request_id=request_id)
    return RequestSummarySnapshot(
        request_id=request_id,
        request_version=req.version,
        documents_digest=compute_documents_digest(active_docs),
        latest_rule_evaluation_id=latest_eval_id,
        analyses_digest=compute_analyses_digest(latest_analyses),
    )


def build_lock_purchase_request_stmt(
    *,
    request_id: uuid.UUID,
    dialect_name: str,
) -> Select[PurchaseRequest]:
    """Canonical Step 1 row-lock query for parent `purchase_requests`."""
    stmt: Select[PurchaseRequest] = select(PurchaseRequest).where(
        PurchaseRequest.id == request_id
    )
    if dialect_name != "sqlite":
        stmt = stmt.with_for_update()
    return stmt


def build_lock_document_by_id_stmt(
    *,
    document_id: uuid.UUID,
    request_id: uuid.UUID,
    dialect_name: str,
) -> Select[Document]:
    """Canonical Step 3 row-lock query for a single target `documents` row."""
    stmt: Select[Document] = select(Document).where(
        Document.id == document_id,
        Document.request_id == request_id,
    )
    if dialect_name != "sqlite":
        stmt = stmt.with_for_update()
    return stmt


def build_lock_request_active_documents_stmt(
    *,
    request_id: uuid.UUID,
    dialect_name: str,
) -> Select[Document]:
    """Canonical Step 3 deterministic row-lock query for active request documents."""
    stmt: Select[Document] = (
        select(Document)
        .where(Document.request_id == request_id, Document.is_active.is_(True))
        .order_by(Document.id.asc())
    )
    if dialect_name != "sqlite":
        stmt = stmt.with_for_update()
    return stmt


def build_lock_document_analyses_stmt(
    *,
    document_id: uuid.UUID,
    dialect_name: str,
) -> Select[DocumentAIAnalysis]:
    """Canonical Step 4 deterministic row-lock query for a document's analyses."""
    stmt: Select[DocumentAIAnalysis] = (
        select(DocumentAIAnalysis)
        .where(DocumentAIAnalysis.document_id == document_id)
        .order_by(DocumentAIAnalysis.id.asc())
    )
    if dialect_name != "sqlite":
        stmt = stmt.with_for_update()
    return stmt


def build_lock_request_latest_analyses_stmt(
    *,
    request_id: uuid.UUID,
    dialect_name: str,
) -> Select[DocumentAIAnalysis]:
    """Canonical Step 4 deterministic row-lock query for latest request analyses."""
    stmt: Select[DocumentAIAnalysis] = (
        select(DocumentAIAnalysis)
        .where(
            DocumentAIAnalysis.request_id == request_id,
            DocumentAIAnalysis.is_latest.is_(True),
        )
        .order_by(DocumentAIAnalysis.document_id.asc(), DocumentAIAnalysis.id.asc())
    )
    if dialect_name != "sqlite":
        stmt = stmt.with_for_update()
    return stmt


def build_lock_request_summaries_stmt(
    *,
    request_id: uuid.UUID,
    dialect_name: str,
) -> Select[RequestAISummary]:
    """Canonical Step 6 deterministic row-lock query for request AI summaries."""
    stmt: Select[RequestAISummary] = (
        select(RequestAISummary)
        .where(RequestAISummary.request_id == request_id)
        .order_by(RequestAISummary.id.asc())
    )
    if dialect_name != "sqlite":
        stmt = stmt.with_for_update()
    return stmt


def _fenced_job_update_where(
    job: AIAnalysisJob,
    *,
    owner: str,
    lease_generation: int,
    now: datetime,
) -> tuple[Any, ...]:
    return (
        AIAnalysisJob.id == job.id,
        AIAnalysisJob.status == job.status,
        AIAnalysisJob.worker_lease_owner == owner,
        AIAnalysisJob.lease_generation == lease_generation,
        AIAnalysisJob.cancel_requested.is_(False),
        or_(AIAnalysisJob.deadline_at.is_(None), AIAnalysisJob.deadline_at > now),
        and_(
            AIAnalysisJob.lease_expires_at.is_not(None),
            AIAnalysisJob.lease_expires_at >= now,
        ),
    )


def _detect_document_stale_reason(
    *,
    job: AIAnalysisJob,
    doc: Document | None,
    existing_analyses: Sequence[DocumentAIAnalysis],
    payload: DocumentAnalysisPublishInput,
) -> tuple[str, str] | None:
    if doc is None or not doc.is_active:
        return (
            "DOCUMENT_INACTIVE",
            "Target document is missing or inactive; stale analysis rejected.",
        )
    if doc.sha256_hash != job.document_sha256:
        return (
            "DOCUMENT_SHA256_MISMATCH",
            "Document SHA-256 changed after job enqueue; stale analysis rejected.",
        )
    if doc.metadata_version != job.document_metadata_version:
        return (
            "DOCUMENT_METADATA_VERSION_MISMATCH",
            "Document metadata_version changed after job enqueue; stale analysis rejected.",
        )
    if (
        payload.document_id != job.document_id
        or payload.document_sha256 != job.document_sha256
        or payload.document_metadata_version != job.document_metadata_version
        or payload.text_artifact.document_sha256 != job.document_sha256
    ):
        return (
            "ANALYSIS_SNAPSHOT_MISMATCH",
            "Produced analysis snapshot does not match job target document metadata.",
        )

    job_created = ensure_utc(job.created_at)
    job_meta_ver = job.document_metadata_version or 0
    for existing in existing_analyses:
        if not existing.is_latest:
            continue
        if (
            ensure_utc(existing.created_at) > job_created
            or existing.document_metadata_version > job_meta_ver
            or existing.job_id == job.id
        ):
            return (
                "NEWER_ANALYSIS_ALREADY_PUBLISHED",
                "A newer document AI analysis has already been published.",
            )
    return None


def _detect_summary_stale_reason(
    *,
    job: AIAnalysisJob,
    req: PurchaseRequest,
    current_docs_digest: str,
    current_latest_eval_id: uuid.UUID | None,
    current_analyses_digest: str,
    existing_summaries: Sequence[RequestAISummary],
    payload: RequestSummaryPublishInput,
) -> tuple[str, str] | None:
    if (
        req.version != job.request_version_at_enqueue
        or payload.request_version_at_run != job.request_version_at_enqueue
    ):
        return (
            "REQUEST_VERSION_MISMATCH",
            "Purchase request version changed after summary job enqueue.",
        )
    if (
        current_docs_digest != job.documents_digest_at_enqueue
        or payload.documents_digest_at_run != job.documents_digest_at_enqueue
    ):
        return (
            "DOCUMENTS_DIGEST_MISMATCH",
            "Attached active documents changed after summary job enqueue.",
        )
    if (
        current_latest_eval_id != job.rule_evaluation_id_at_enqueue
        or payload.rule_evaluation_id != job.rule_evaluation_id_at_enqueue
    ):
        return (
            "RULE_EVALUATION_MISMATCH",
            "Latest deterministic rule evaluation changed after summary job enqueue.",
        )
    if (
        job.analyses_digest_at_enqueue is None
        or current_analyses_digest != job.analyses_digest_at_enqueue
        or payload.analyses_digest_at_run != job.analyses_digest_at_enqueue
    ):
        return (
            "ANALYSES_DIGEST_MISMATCH",
            "Latest document AI analyses changed after summary job enqueue.",
        )
    if payload.request_id != job.request_id:
        return (
            "SUMMARY_SNAPSHOT_MISMATCH",
            "Summary payload request_id does not match job request_id.",
        )

    job_created = ensure_utc(job.created_at)
    for existing in existing_summaries:
        if not existing.is_latest:
            continue
        if ensure_utc(existing.created_at) > job_created or existing.job_id == job.id:
            return (
                "NEWER_SUMMARY_ALREADY_PUBLISHED",
                "A newer advisory request summary has already been published.",
            )
    return None


class AIResultPublisherService:
    """Publishes worker AI extractions and summaries safely with snapshot/fencing locks."""

    def __init__(
        self,
        *,
        settings: Settings,
        engine: Engine,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.settings = settings
        self.engine = engine
        self._clock = clock

    def _now(self) -> datetime:
        return ensure_utc(self._clock())

    def _mark_job_stale_in_tx(
        self,
        db: Session,
        *,
        job: AIAnalysisJob,
        owner: str,
        lease_generation: int,
        reason_code: str,
        reason_detail: str,
        now: datetime,
    ) -> AIJobRead:
        validate_job_transition(job.status, AIJobStatus.STALE.value)
        safe_code = sanitize_job_error_code(reason_code, default="STALE_ANALYSIS_REJECTED")
        safe_detail = sanitize_job_error_detail(reason_detail)
        previous_status = job.status
        new_generation = job.lease_generation + 1

        upd_stmt = (
            update(AIAnalysisJob)
            .where(
                *_fenced_job_update_where(
                    job, owner=owner, lease_generation=lease_generation, now=now
                )
            )
            .values(
                status=AIJobStatus.STALE.value,
                lease_generation=new_generation,
                worker_lease_owner=None,
                lease_expires_at=None,
                next_retry_at=None,
                completed_at=now,
                error_code=safe_code,
                error_detail_safe=safe_detail,
                updated_at=now,
            )
        )
        res = cast(CursorResult[Any], db.execute(upd_stmt))
        if res.rowcount != 1:
            raise ConflictError(
                "Stale transition rejected due to concurrent job fencing change.",
                error_code="JOB_FENCING_CONFLICT",
            )

        db.expire(job)
        refreshed = db.execute(
            select(AIAnalysisJob).where(AIAnalysisJob.id == job.id)
        ).scalar_one()

        AuditService.record_in_tx(
            db,
            event_category=AuditEventCategory.BUSINESS_OPERATIONS,
            event_type="AI_JOB_MARKED_STALE",
            actor_type=AuditActorType.SYSTEM,
            actor_id=None,
            actor_role=None,
            entity_type="ai_analysis_job",
            entity_id=str(refreshed.id),
            payload={
                "previous_status": previous_status,
                "status": refreshed.status,
                "worker_lease_owner": owner,
                "lease_generation": new_generation,
                "stale_reason": safe_code,
                "stale_detail_safe": safe_detail,
            },
            created_at=now,
        )
        return AIJobRead.model_validate(refreshed)

    def _complete_job_in_tx(
        self,
        db: Session,
        *,
        job: AIAnalysisJob,
        owner: str,
        lease_generation: int,
        now: datetime,
    ) -> AIJobRead:
        validate_job_transition(job.status, AIJobStatus.COMPLETED.value)
        upd_stmt = (
            update(AIAnalysisJob)
            .where(
                *_fenced_job_update_where(
                    job, owner=owner, lease_generation=lease_generation, now=now
                )
            )
            .values(
                status=AIJobStatus.COMPLETED.value,
                worker_lease_owner=None,
                lease_expires_at=None,
                next_retry_at=None,
                completed_at=now,
                error_code=None,
                error_detail_safe=None,
                updated_at=now,
            )
        )
        res = cast(CursorResult[Any], db.execute(upd_stmt))
        if res.rowcount != 1:
            raise ConflictError(
                "Job completion rejected due to concurrent fencing mismatch.",
                error_code="JOB_FENCING_CONFLICT",
            )
        db.expire(job)
        refreshed = db.execute(
            select(AIAnalysisJob).where(AIAnalysisJob.id == job.id)
        ).scalar_one()
        return AIJobRead.model_validate(refreshed)

    @staticmethod
    def _ensure_text_artifact_in_tx(
        db: Session,
        *,
        document_id: uuid.UUID,
        artifact_input: Any,
        now: datetime,
    ) -> DocumentTextArtifact:
        existing = db.execute(
            select(DocumentTextArtifact).where(
                DocumentTextArtifact.document_id == document_id,
                DocumentTextArtifact.document_sha256 == artifact_input.document_sha256,
                DocumentTextArtifact.extractor_version == artifact_input.extractor_version,
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing

        artifact = DocumentTextArtifact(
            document_id=document_id,
            document_sha256=artifact_input.document_sha256,
            extractor_backend=artifact_input.extractor_backend.value,
            extractor_version=artifact_input.extractor_version,
            detected_language=artifact_input.detected_language.value,
            ocr_used=artifact_input.ocr_used,
            page_count=artifact_input.page_count,
            pages_processed=artifact_input.pages_processed,
            truncated=artifact_input.truncated,
            char_count=artifact_input.char_count,
            mean_ocr_confidence=artifact_input.mean_ocr_confidence,
            pages_json=artifact_input.pages_json,
            injection_signals_json=artifact_input.injection_signals_json,
            extracted_at=now,
        )
        db.add(artifact)
        db.flush()
        return artifact

    @staticmethod
    def _validate_citations_in_tx(
        db: Session,
        *,
        payload: RequestSummaryPublishInput,
    ) -> None:
        if not payload.citations:
            return
        chunk_ids = [c.policy_chunk_id for c in payload.citations]
        chunks = list(
            db.execute(select(PolicyChunk).where(PolicyChunk.id.in_(chunk_ids)))
            .scalars()
            .all()
        )
        by_id = {c.id: c for c in chunks}
        for cit in payload.citations:
            chunk = by_id.get(cit.policy_chunk_id)
            if chunk is None:
                raise ValidationDomainError(
                    "Summary citation references an unknown policy chunk.",
                    error_code="INVALID_SUMMARY_CITATION",
                )
            if (
                chunk.policy_document_id != cit.policy_document_id
                or chunk.policy_code != cit.policy_code
                or chunk.policy_version != cit.policy_version
                or chunk.section_ref != cit.section_ref
                or chunk.heading != cit.heading
                or chunk.chunk_sha256 != cit.chunk_sha256
            ):
                raise ValidationDomainError(
                    "Summary citation metadata does not match pinned policy chunk version.",
                    error_code="INVALID_SUMMARY_CITATION",
                )

    def publish_document_analysis(
        self,
        *,
        job_id: uuid.UUID,
        worker_id: str,
        lease_generation: int,
        payload: DocumentAnalysisPublishInput,
    ) -> DocumentAnalysisPublishResult:
        """Atomically verify fencing/snapshot and publish document analysis or mark STALE."""
        owner = normalize_worker_id(worker_id, field_name="worker_id")
        now = self._now()

        def _tx(db: Session) -> DocumentAnalysisPublishResult:
            dialect_name = db.connection().dialect.name

            # Un-locked immutable key lookup before acquiring canonical locks (1 -> 3 -> 4 -> 5)
            key_row = db.execute(
                select(
                    AIAnalysisJob.job_type,
                    AIAnalysisJob.request_id,
                    AIAnalysisJob.document_id,
                ).where(AIAnalysisJob.id == job_id)
            ).one_or_none()
            if key_row is None:
                raise NotFoundError(
                    "AI analysis job not found.",
                    error_code="AI_JOB_NOT_FOUND",
                )
            raw_job_type, target_request_id, target_document_id = key_row
            if (
                raw_job_type != AIJobType.DOCUMENT_ANALYSIS.value
                or target_document_id is None
            ):
                raise ValidationDomainError(
                    "Target AI job is not a DOCUMENT_ANALYSIS job.",
                    error_code="INVALID_JOB_TYPE",
                )

            # Canonical lock step 1: purchase_requests
            req = db.execute(
                build_lock_purchase_request_stmt(
                    request_id=target_request_id, dialect_name=dialect_name
                )
            ).scalar_one_or_none()
            if req is None:  # pragma: no cover
                raise NotFoundError(
                    "Parent purchase request not found.",
                    error_code="REQUEST_NOT_FOUND",
                )

            # Canonical lock step 3: documents
            doc = db.execute(
                build_lock_document_by_id_stmt(
                    document_id=target_document_id,
                    request_id=target_request_id,
                    dialect_name=dialect_name,
                )
            ).scalar_one_or_none()

            # Canonical lock step 4: document_ai_analyses
            existing_analyses = list(
                db.execute(
                    build_lock_document_analyses_stmt(
                        document_id=target_document_id, dialect_name=dialect_name
                    )
                )
                .scalars()
                .all()
            )

            # Canonical lock step 5: ai_analysis_jobs
            job = db.execute(
                build_lock_job_by_id_stmt(job_id=job_id, dialect_name=dialect_name)
            ).scalar_one_or_none()
            if job is None:  # pragma: no cover
                raise NotFoundError(
                    "AI analysis job not found.",
                    error_code="AI_JOB_NOT_FOUND",
                )

            assert_worker_fencing(
                job,
                worker_id=owner,
                lease_generation=lease_generation,
                now=now,
            )

            stale = _detect_document_stale_reason(
                job=job,
                doc=doc,
                existing_analyses=existing_analyses,
                payload=payload,
            )
            if stale is not None:
                stale_code, stale_detail = stale
                job_read = self._mark_job_stale_in_tx(
                    db,
                    job=job,
                    owner=owner,
                    lease_generation=lease_generation,
                    reason_code=stale_code,
                    reason_detail=stale_detail,
                    now=now,
                )
                return DocumentAnalysisPublishResult(
                    published=False,
                    outcome="STALE",
                    stale_reason=stale_code,
                    job=job_read,
                    analysis=None,
                    text_artifact_id=None,
                    superseded_analysis_id=None,
                    discrepancy_count=0,
                )

            if doc is None:  # pragma: no cover
                raise NotFoundError(
                    "Target document not found.",
                    error_code="DOCUMENT_NOT_FOUND",
                )

            artifact = self._ensure_text_artifact_in_tx(
                db,
                document_id=doc.id,
                artifact_input=payload.text_artifact,
                now=now,
            )

            prior_latest = next((a for a in existing_analyses if a.is_latest), None)
            superseded_analysis_id: uuid.UUID | None = None
            if prior_latest is not None:
                sup_res = cast(
                    CursorResult[Any],
                    db.execute(
                        update(DocumentAIAnalysis)
                        .where(
                            DocumentAIAnalysis.id == prior_latest.id,
                            DocumentAIAnalysis.is_latest.is_(True),
                        )
                        .values(
                            is_latest=False,
                            superseded_at=now,
                            superseded_reason="SUPERSEDED_BY_NEWER_ANALYSIS",
                        )
                    ),
                )
                if sup_res.rowcount != 1:  # pragma: no cover
                    raise ConflictError(
                        "Concurrent supersede conflict on document_ai_analyses.",
                        error_code="ANALYSIS_SUPERSEDE_CONFLICT",
                    )
                superseded_analysis_id = prior_latest.id
                db.flush()

            next_seq = max((a.analysis_seq for a in existing_analyses), default=0) + 1
            extraction = payload.reconciled_extraction
            new_analysis = DocumentAIAnalysis(
                job_id=job.id,
                document_id=doc.id,
                request_id=req.id,
                text_artifact_id=artifact.id,
                document_sha256=doc.sha256_hash,
                document_metadata_version=doc.metadata_version,
                analysis_seq=next_seq,
                is_latest=True,
                superseded_at=None,
                superseded_reason=None,
                provider_name=job.provider_name,
                model_name=job.model_name,
                prompt_version=job.prompt_version,
                schema_version=extraction.schema_version,
                detected_language=extraction.detected_language.value,
                document_classification=extraction.document_classification.value,
                overall_confidence=extraction.adjusted_overall_confidence,
                extracted_payload_json=extraction.to_extracted_payload_json(),
                normalized_totals_json=extraction.to_normalized_totals_json(),
                prompt_injection_flagged=extraction.prompt_injection_flagged,
                prompt_injection_details_json=json.dumps(
                    extraction.prompt_injection_details,
                    ensure_ascii=False,
                ),
                token_usage_json=payload.token_usage.model_dump_json(),
                latency_ms=payload.latency_ms,
                created_at=now,
            )
            db.add(new_analysis)
            db.flush()

            discrepancy_rows = [
                DocumentDiscrepancy(
                    analysis_id=new_analysis.id,
                    request_id=req.id,
                    document_id=doc.id,
                    discrepancy_code=d.discrepancy_code,
                    severity=d.severity.value,
                    field_path=d.field_path,
                    user_declared_value=d.user_declared_value,
                    ai_extracted_value=d.ai_extracted_value,
                    evidence_quote=d.evidence_quote,
                    evidence_page=d.evidence_page,
                    ai_confidence=d.ai_confidence,
                    data_source=d.data_source.value,
                    detail=d.detail,
                    created_at=now,
                )
                for d in extraction.discrepancies
            ]
            if discrepancy_rows:
                db.add_all(discrepancy_rows)
                db.flush()

            completed_job = self._complete_job_in_tx(
                db,
                job=job,
                owner=owner,
                lease_generation=lease_generation,
                now=now,
            )

            AuditService.record_in_tx(
                db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="AI_DOCUMENT_ANALYSIS_PUBLISHED",
                actor_type=AuditActorType.SYSTEM,
                actor_id=None,
                actor_role=None,
                entity_type="document_ai_analysis",
                entity_id=str(new_analysis.id),
                payload={
                    "job_id": str(job.id),
                    "request_id": str(req.id),
                    "document_id": str(doc.id),
                    "text_artifact_id": str(artifact.id),
                    "analysis_seq": next_seq,
                    "superseded_analysis_id": (
                        str(superseded_analysis_id) if superseded_analysis_id else None
                    ),
                    "discrepancy_count": len(discrepancy_rows),
                    "worker_lease_owner": owner,
                    "lease_generation": lease_generation,
                    "provider_name": job.provider_name,
                    "model_name": job.model_name,
                    "prompt_version": job.prompt_version,
                },
                created_at=now,
            )

            refreshed_analysis = db.execute(
                select(DocumentAIAnalysis)
                .options(selectinload(DocumentAIAnalysis.discrepancies))
                .where(DocumentAIAnalysis.id == new_analysis.id)
            ).scalar_one()

            return DocumentAnalysisPublishResult(
                published=True,
                outcome="PUBLISHED",
                stale_reason=None,
                job=completed_job,
                analysis=DocumentAIAnalysisRead.model_validate(refreshed_analysis),
                text_artifact_id=artifact.id,
                superseded_analysis_id=superseded_analysis_id,
                discrepancy_count=len(discrepancy_rows),
            )

        return run_locked_write_transaction(
            self.engine,
            _tx,
            retry_attempts=self.settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def publish_request_summary(
        self,
        *,
        job_id: uuid.UUID,
        worker_id: str,
        lease_generation: int,
        payload: RequestSummaryPublishInput,
    ) -> RequestSummaryPublishResult:
        """Atomically verify request snapshot/fencing and publish advisory summary or STALE."""
        owner = normalize_worker_id(worker_id, field_name="worker_id")
        now = self._now()

        def _tx(db: Session) -> RequestSummaryPublishResult:
            dialect_name = db.connection().dialect.name

            # Un-locked key lookup before canonical locks (1 -> 3 -> 4 -> 5 -> 6)
            key_row = db.execute(
                select(AIAnalysisJob.job_type, AIAnalysisJob.request_id).where(
                    AIAnalysisJob.id == job_id
                )
            ).one_or_none()
            if key_row is None:
                raise NotFoundError(
                    "AI analysis job not found.",
                    error_code="AI_JOB_NOT_FOUND",
                )
            raw_job_type, target_request_id = key_row
            if raw_job_type != AIJobType.REQUEST_SUMMARY.value:
                raise ValidationDomainError(
                    "Target AI job is not a REQUEST_SUMMARY job.",
                    error_code="INVALID_JOB_TYPE",
                )

            # Canonical lock step 1: purchase_requests
            req = db.execute(
                build_lock_purchase_request_stmt(
                    request_id=target_request_id, dialect_name=dialect_name
                )
            ).scalar_one_or_none()
            if req is None:  # pragma: no cover
                raise NotFoundError(
                    "Parent purchase request not found.",
                    error_code="REQUEST_NOT_FOUND",
                )

            # Canonical lock step 3: documents (active documents digest check)
            active_docs = list(
                db.execute(
                    build_lock_request_active_documents_stmt(
                        request_id=req.id, dialect_name=dialect_name
                    )
                )
                .scalars()
                .all()
            )
            current_docs_digest = compute_documents_digest(active_docs)

            # Canonical lock step 4: document_ai_analyses (latest analyses digest check)
            latest_analyses = list(
                db.execute(
                    build_lock_request_latest_analyses_stmt(
                        request_id=req.id, dialect_name=dialect_name
                    )
                )
                .scalars()
                .all()
            )
            current_analyses_digest = compute_analyses_digest(latest_analyses)
            current_latest_eval_id = get_latest_rule_evaluation_id(db, request_id=req.id)

            # Canonical lock step 5: ai_analysis_jobs
            job = db.execute(
                build_lock_job_by_id_stmt(job_id=job_id, dialect_name=dialect_name)
            ).scalar_one_or_none()
            if job is None:  # pragma: no cover
                raise NotFoundError(
                    "AI analysis job not found.",
                    error_code="AI_JOB_NOT_FOUND",
                )

            # Canonical lock step 6: request_ai_summaries
            existing_summaries = list(
                db.execute(
                    build_lock_request_summaries_stmt(
                        request_id=req.id, dialect_name=dialect_name
                    )
                )
                .scalars()
                .all()
            )

            assert_worker_fencing(
                job,
                worker_id=owner,
                lease_generation=lease_generation,
                now=now,
            )

            stale = _detect_summary_stale_reason(
                job=job,
                req=req,
                current_docs_digest=current_docs_digest,
                current_latest_eval_id=current_latest_eval_id,
                current_analyses_digest=current_analyses_digest,
                existing_summaries=existing_summaries,
                payload=payload,
            )
            if stale is not None:
                stale_code, stale_detail = stale
                job_read = self._mark_job_stale_in_tx(
                    db,
                    job=job,
                    owner=owner,
                    lease_generation=lease_generation,
                    reason_code=stale_code,
                    reason_detail=stale_detail,
                    now=now,
                )
                return RequestSummaryPublishResult(
                    published=False,
                    outcome="STALE",
                    stale_reason=stale_code,
                    job=job_read,
                    summary=None,
                    superseded_summary_id=None,
                    citation_count=0,
                )

            self._validate_citations_in_tx(db, payload=payload)

            prior_latest = next((s for s in existing_summaries if s.is_latest), None)
            superseded_summary_id: uuid.UUID | None = None
            if prior_latest is not None:
                sup_res = cast(
                    CursorResult[Any],
                    db.execute(
                        update(RequestAISummary)
                        .where(
                            RequestAISummary.id == prior_latest.id,
                            RequestAISummary.is_latest.is_(True),
                        )
                        .values(
                            is_latest=False,
                            superseded_at=now,
                            superseded_reason="SUPERSEDED_BY_NEWER_SUMMARY",
                        )
                    ),
                )
                if sup_res.rowcount != 1:  # pragma: no cover
                    raise ConflictError(
                        "Concurrent supersede conflict on request_ai_summaries.",
                        error_code="SUMMARY_SUPERSEDE_CONFLICT",
                    )
                superseded_summary_id = prior_latest.id
                db.flush()

            next_seq = max((s.summary_seq for s in existing_summaries), default=0) + 1
            new_summary = RequestAISummary(
                job_id=job.id,
                request_id=req.id,
                request_version_at_run=req.version,
                documents_digest_at_run=current_docs_digest,
                rule_evaluation_id=current_latest_eval_id,
                analyses_digest_at_run=current_analyses_digest,
                summary_seq=next_seq,
                is_latest=True,
                superseded_at=None,
                superseded_reason=None,
                provider_name=job.provider_name,
                model_name=job.model_name,
                prompt_version=job.prompt_version,
                language=payload.language.value,
                summary_text=payload.summary_text,
                key_findings_json=json.dumps(payload.key_findings, ensure_ascii=False),
                discrepancy_highlights_json=json.dumps(
                    payload.discrepancy_highlights, ensure_ascii=False
                ),
                recommended_human_checks_json=json.dumps(
                    payload.recommended_human_checks, ensure_ascii=False
                ),
                disclaimer=payload.disclaimer,
                created_at=now,
            )
            db.add(new_summary)
            db.flush()

            ordered_citations = sorted(payload.citations, key=lambda c: c.citation_order)
            citation_rows = [
                RequestAISummaryCitation(
                    summary_id=new_summary.id,
                    policy_document_id=c.policy_document_id,
                    policy_chunk_id=c.policy_chunk_id,
                    policy_code=c.policy_code,
                    policy_version=c.policy_version,
                    section_ref=c.section_ref,
                    heading=c.heading,
                    chunk_sha256=c.chunk_sha256,
                    quoted_excerpt=c.quoted_excerpt,
                    citation_order=c.citation_order,
                    created_at=now,
                )
                for c in ordered_citations
            ]
            if citation_rows:
                db.add_all(citation_rows)
                db.flush()

            completed_job = self._complete_job_in_tx(
                db,
                job=job,
                owner=owner,
                lease_generation=lease_generation,
                now=now,
            )

            AuditService.record_in_tx(
                db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="AI_REQUEST_SUMMARY_PUBLISHED",
                actor_type=AuditActorType.SYSTEM,
                actor_id=None,
                actor_role=None,
                entity_type="request_ai_summary",
                entity_id=str(new_summary.id),
                payload={
                    "job_id": str(job.id),
                    "request_id": str(req.id),
                    "request_version_at_run": req.version,
                    "summary_seq": next_seq,
                    "superseded_summary_id": (
                        str(superseded_summary_id) if superseded_summary_id else None
                    ),
                    "citation_count": len(citation_rows),
                    "worker_lease_owner": owner,
                    "lease_generation": lease_generation,
                    "provider_name": job.provider_name,
                    "model_name": job.model_name,
                    "prompt_version": job.prompt_version,
                },
                created_at=now,
            )

            refreshed_summary = db.execute(
                select(RequestAISummary)
                .options(selectinload(RequestAISummary.citations))
                .where(RequestAISummary.id == new_summary.id)
            ).scalar_one()

            return RequestSummaryPublishResult(
                published=True,
                outcome="PUBLISHED",
                stale_reason=None,
                job=completed_job,
                summary=RequestAISummaryRead.model_validate(refreshed_summary),
                superseded_summary_id=superseded_summary_id,
                citation_count=len(citation_rows),
            )

        return run_locked_write_transaction(
            self.engine,
            _tx,
            retry_attempts=self.settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )
