"""Safe DB-backed AI analysis job queue, lease fencing, cancellation, and reaper service."""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, Engine, Select, and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.ai.exceptions import sanitize_processing_error_message
from app.core.authorization import (
    CurrentUser,
    assert_can_cancel_ai_job,
    assert_can_read_ai_job,
    assert_can_trigger_ai_job,
)
from app.core.config import Settings
from app.core.database import run_locked_write_transaction, with_row_lock
from app.core.exceptions import (
    ConflictError,
    NotFoundError,
    ServiceUnavailableError,
    ValidationDomainError,
)
from app.core.types import ensure_utc, utc_now
from app.models.ai import AIAnalysisJob, AIJobStatus, AIJobType
from app.models.audit import AuditActorType, AuditEventCategory
from app.models.document import Document
from app.models.evaluation import RuleEvaluation
from app.models.procurement import PurchaseRequest
from app.schemas.ai_jobs import (
    AIJobEnqueueRequest,
    AIJobEnqueueResult,
    AIJobHeartbeatResult,
    AIJobRead,
    AIJobReapSummary,
)
from app.services.audit_service import (
    AuditService,
    hash_idempotency_payload,
    validate_idempotency_key,
)
from app.services.evaluation_service import compute_documents_digest

ACTIVE_JOB_STATUSES: tuple[str, ...] = (
    AIJobStatus.QUEUED.value,
    AIJobStatus.EXTRACTING_TEXT.value,
    AIJobStatus.RUNNING_AI.value,
    AIJobStatus.VALIDATING.value,
)

RUNNING_JOB_STATUSES: tuple[str, ...] = (
    AIJobStatus.EXTRACTING_TEXT.value,
    AIJobStatus.RUNNING_AI.value,
    AIJobStatus.VALIDATING.value,
)

TERMINAL_JOB_STATUSES: frozenset[str] = frozenset(
    {
        AIJobStatus.COMPLETED.value,
        AIJobStatus.STALE.value,
        AIJobStatus.FAILED.value,
        AIJobStatus.CANCELLED.value,
        AIJobStatus.TIMED_OUT.value,
    }
)

ALLOWED_JOB_TRANSITIONS: dict[str, frozenset[str]] = {
    AIJobStatus.QUEUED.value: frozenset(
        {
            AIJobStatus.EXTRACTING_TEXT.value,
            AIJobStatus.RUNNING_AI.value,
            AIJobStatus.CANCELLED.value,
        }
    ),
    AIJobStatus.EXTRACTING_TEXT.value: frozenset(
        {
            AIJobStatus.RUNNING_AI.value,
            AIJobStatus.VALIDATING.value,
            AIJobStatus.COMPLETED.value,
            AIJobStatus.STALE.value,
            AIJobStatus.FAILED.value,
            AIJobStatus.CANCELLED.value,
            AIJobStatus.TIMED_OUT.value,
            AIJobStatus.QUEUED.value,
        }
    ),
    AIJobStatus.RUNNING_AI.value: frozenset(
        {
            AIJobStatus.VALIDATING.value,
            AIJobStatus.COMPLETED.value,
            AIJobStatus.STALE.value,
            AIJobStatus.FAILED.value,
            AIJobStatus.CANCELLED.value,
            AIJobStatus.TIMED_OUT.value,
            AIJobStatus.QUEUED.value,
        }
    ),
    AIJobStatus.VALIDATING.value: frozenset(
        {
            AIJobStatus.COMPLETED.value,
            AIJobStatus.STALE.value,
            AIJobStatus.FAILED.value,
            AIJobStatus.CANCELLED.value,
            AIJobStatus.TIMED_OUT.value,
            AIJobStatus.QUEUED.value,
        }
    ),
    AIJobStatus.COMPLETED.value: frozenset(),
    AIJobStatus.STALE.value: frozenset(),
    AIJobStatus.FAILED.value: frozenset(),
    AIJobStatus.CANCELLED.value: frozenset(),
    AIJobStatus.TIMED_OUT.value: frozenset(),
}

ALLOWED_STAGE_PROGRESSION: dict[str, frozenset[str]] = {
    AIJobStatus.EXTRACTING_TEXT.value: frozenset(
        {
            AIJobStatus.RUNNING_AI.value,
            AIJobStatus.VALIDATING.value,
        }
    ),
    AIJobStatus.RUNNING_AI.value: frozenset(
        {
            AIJobStatus.VALIDATING.value,
        }
    ),
    AIJobStatus.VALIDATING.value: frozenset(),
}

_SAFE_ERROR_CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_]{0,63}$")
_NON_CODE_CHAR_RE = re.compile(r"[^A-Za-z0-9_]+")


def initial_running_status_for_job_type(job_type: str | AIJobType) -> str:
    """Return initial active worker stage for the given job type."""
    normalized = job_type.value if isinstance(job_type, AIJobType) else job_type
    if normalized == AIJobType.DOCUMENT_ANALYSIS.value:
        return AIJobStatus.EXTRACTING_TEXT.value
    if normalized == AIJobType.REQUEST_SUMMARY.value:
        return AIJobStatus.RUNNING_AI.value
    raise ValidationDomainError(
        f"Unsupported AI job type: {normalized}.",
        error_code="INVALID_JOB_TYPE",
    )


def validate_job_transition(current_status: str, target_status: str) -> None:
    """Reject any AI job state transition outside the canonical state machine."""
    allowed = ALLOWED_JOB_TRANSITIONS.get(current_status)
    if allowed is None or target_status not in allowed:
        raise ConflictError(
            f"Invalid AI job state transition: {current_status} -> {target_status}.",
            error_code="INVALID_JOB_STATE_TRANSITION",
        )


def compute_retry_backoff_seconds(
    attempt_count: int,
    *,
    base_delay_sec: float,
    max_delay_sec: float,
) -> float:
    """Compute deterministic bounded exponential backoff delay in seconds."""
    if base_delay_sec <= 0 or max_delay_sec <= 0:
        raise ValueError("Backoff base_delay_sec and max_delay_sec must be positive.")
    exponent = max(0, int(attempt_count) - 1)
    delay = float(base_delay_sec) * float(2**exponent)
    return round(min(float(max_delay_sec), delay), 6)


def sanitize_job_error_code(
    raw_code: str | None,
    *,
    default: str = "AI_JOB_FAILED",
) -> str:
    """Normalize an error code into a safe uppercase identifier capped at 64 chars."""
    if raw_code is None:
        return default
    cleaned = _NON_CODE_CHAR_RE.sub("_", raw_code.strip().upper()).strip("_")
    cleaned = re.sub(r"_+", "_", cleaned)[:64].strip("_")
    if not cleaned or not _SAFE_ERROR_CODE_RE.fullmatch(cleaned):
        return default
    return cleaned


def sanitize_job_error_detail(raw_detail: str | None) -> str | None:
    """Strip filesystem paths and redact secrets/PII from persisted job failure details."""
    if raw_detail is None or not raw_detail.strip():
        return None
    return sanitize_processing_error_message(raw_detail, max_len=240)


def normalize_worker_id(raw: str, *, field_name: str = "worker_id") -> str:
    """Validate and trim a worker or reaper identifier."""
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 128:
        raise ValidationDomainError(
            f"{field_name} must be between 1 and 128 characters.",
            error_code="INVALID_WORKER_ID",
        )
    return cleaned


_normalize_actor_worker_id = normalize_worker_id


def assert_worker_fencing(
    job: AIAnalysisJob,
    *,
    worker_id: str,
    lease_generation: int,
    now: datetime,
) -> None:
    """Enforce monotonic fencing, owner match, non-cancellation, and active deadlines."""
    if job.cancel_requested or job.status == AIJobStatus.CANCELLED.value:
        raise ConflictError(
            "AI job has been cancelled; worker lease is invalidated.",
            error_code="JOB_FENCING_CANCELLED",
        )
    if job.status not in RUNNING_JOB_STATUSES:
        if job.lease_generation != lease_generation:
            raise ConflictError(
                "Stale worker lease generation.",
                error_code="JOB_FENCING_STALE_GENERATION",
            )
        raise ConflictError(
            f"AI job is not in a running state ({job.status}).",
            error_code="INVALID_JOB_STATE_TRANSITION",
        )
    if job.lease_generation != lease_generation:
        raise ConflictError(
            "Stale worker lease generation.",
            error_code="JOB_FENCING_STALE_GENERATION",
        )
    if job.worker_lease_owner != worker_id:
        raise ConflictError(
            "Worker does not own this AI job lease.",
            error_code="JOB_FENCING_OWNER_MISMATCH",
        )
    if job.deadline_at is not None and ensure_utc(job.deadline_at) <= now:
        raise ConflictError(
            "AI job hard deadline has been exceeded.",
            error_code="JOB_HARD_DEADLINE_EXCEEDED",
        )
    if job.lease_expires_at is None or ensure_utc(job.lease_expires_at) < now:
        raise ConflictError(
            "Worker lease has expired.",
            error_code="JOB_LEASE_EXPIRED",
        )


def _to_job_read(job: AIAnalysisJob) -> AIJobRead:
    return AIJobRead.model_validate(job)


def build_claim_next_job_stmt(
    *,
    now: datetime,
    dialect_name: str,
    job_type: AIJobType | None = None,
) -> Select[AIAnalysisJob]:
    """Build deterministic atomic job claim SELECT statement for SQLite or PostgreSQL."""
    now_utc = ensure_utc(now)
    stmt: Select[AIAnalysisJob] = select(AIAnalysisJob).where(
        AIAnalysisJob.status == AIJobStatus.QUEUED.value,
        AIAnalysisJob.cancel_requested.is_(False),
        AIAnalysisJob.attempt_count < AIAnalysisJob.max_attempts,
        or_(
            AIAnalysisJob.next_retry_at.is_(None),
            AIAnalysisJob.next_retry_at <= now_utc,
        ),
    )
    if job_type is not None:
        stmt = stmt.where(AIAnalysisJob.job_type == job_type.value)
    stmt = stmt.order_by(AIAnalysisJob.created_at.asc(), AIAnalysisJob.id.asc()).limit(1)
    if dialect_name != "sqlite":
        stmt = stmt.with_for_update(skip_locked=True)
    return stmt


def build_lock_job_by_id_stmt(
    *,
    job_id: uuid.UUID,
    dialect_name: str,
) -> Select[AIAnalysisJob]:
    """Build single-job lock query (`FOR UPDATE` on PostgreSQL, plain select on SQLite)."""
    stmt: Select[AIAnalysisJob] = select(AIAnalysisJob).where(
        AIAnalysisJob.id == job_id
    )
    if dialect_name != "sqlite":
        stmt = stmt.with_for_update()
    return stmt


def build_reap_expired_jobs_stmt(
    *,
    now: datetime,
    dialect_name: str,
    batch_size: int = 20,
) -> Select[AIAnalysisJob]:
    """Build deterministic expired/hard-deadlined running-job query with SKIP LOCKED on PG."""
    safe_limit = max(1, min(int(batch_size), 200))
    now_utc = ensure_utc(now)
    stmt: Select[AIAnalysisJob] = (
        select(AIAnalysisJob)
        .where(
            AIAnalysisJob.status.in_(RUNNING_JOB_STATUSES),
            AIAnalysisJob.cancel_requested.is_(False),
            or_(
                and_(
                    AIAnalysisJob.deadline_at.is_not(None),
                    AIAnalysisJob.deadline_at <= now_utc,
                ),
                and_(
                    AIAnalysisJob.lease_expires_at.is_not(None),
                    AIAnalysisJob.lease_expires_at < now_utc,
                ),
            ),
        )
        .order_by(AIAnalysisJob.id.asc())
        .limit(safe_limit)
    )
    if dialect_name != "sqlite":
        stmt = stmt.with_for_update(skip_locked=True)
    return stmt


class AIJobQueueService:
    """Manages queued AI jobs, atomic lease claims, fenced heartbeats, cancels, and reaping."""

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

    def enqueue_job(
        self,
        actor: CurrentUser,
        payload: AIJobEnqueueRequest,
        *,
        client_ip: str | None = None,
    ) -> AIJobEnqueueResult:
        """Enqueue a document analysis or summary job with idempotency and active deduplication."""
        if self.settings.AI_PROVIDER == "disabled":
            raise ServiceUnavailableError(
                "AI analysis is currently disabled by configuration.",
                error_code="AI_PROVIDER_DISABLED",
            )

        idempotency_key = validate_idempotency_key(payload.idempotency_key)
        provider_name = payload.provider_name or self.settings.AI_PROVIDER
        model_name = payload.model_name or self.settings.AI_MODEL_NAME
        effective_max_attempts = (
            payload.max_attempts
            if payload.max_attempts is not None
            else self.settings.AI_JOB_MAX_ATTEMPTS
        )
        canonical_payload = {
            "job_type": payload.job_type.value,
            "request_id": str(payload.request_id),
            "document_id": str(payload.document_id) if payload.document_id else None,
            "provider_name": provider_name,
            "model_name": model_name,
            "prompt_version": payload.prompt_version,
            "rule_evaluation_id_at_enqueue": (
                str(payload.rule_evaluation_id_at_enqueue)
                if payload.rule_evaluation_id_at_enqueue
                else None
            ),
            "analyses_digest_at_enqueue": payload.analyses_digest_at_enqueue,
            "max_attempts": effective_max_attempts,
        }
        payload_hash = hash_idempotency_payload(canonical_payload)
        now = self._now()

        def _tx(db: Session) -> AIJobEnqueueResult:
            req = db.execute(
                select(PurchaseRequest).where(PurchaseRequest.id == payload.request_id)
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

            active_docs = list(
                db.execute(
                    select(Document)
                    .where(
                        Document.request_id == req.id,
                        Document.is_active.is_(True),
                    )
                    .order_by(Document.id.asc())
                )
                .scalars()
                .all()
            )
            documents_digest = compute_documents_digest(active_docs)

            doc_sha256: str | None = None
            doc_meta_ver: int | None = None
            if payload.job_type == AIJobType.DOCUMENT_ANALYSIS:
                doc = db.execute(
                    select(Document).where(
                        Document.id == payload.document_id,
                        Document.request_id == req.id,
                    )
                ).scalar_one_or_none()
                if doc is None:
                    raise NotFoundError(
                        "Target document was not found on this purchase request.",
                        error_code="DOCUMENT_NOT_FOUND",
                    )
                if not doc.is_active:
                    raise ConflictError(
                        "Cannot enqueue AI analysis for an inactive document.",
                        error_code="DOCUMENT_INACTIVE",
                    )
                doc_sha256 = doc.sha256_hash
                doc_meta_ver = doc.metadata_version
            elif payload.rule_evaluation_id_at_enqueue is not None:
                eval_row = db.execute(
                    select(RuleEvaluation).where(
                        RuleEvaluation.id == payload.rule_evaluation_id_at_enqueue,
                        RuleEvaluation.request_id == req.id,
                    )
                ).scalar_one_or_none()
                if eval_row is None:
                    raise NotFoundError(
                        "Referenced rule evaluation was not found on this request.",
                        error_code="EVALUATION_NOT_FOUND",
                    )

            if idempotency_key is not None:
                idem_stmt = with_row_lock(
                    select(AIAnalysisJob).where(
                        AIAnalysisJob.requested_by == actor.id,
                        AIAnalysisJob.job_type == payload.job_type.value,
                        AIAnalysisJob.idempotency_key == idempotency_key,
                    ),
                    db,
                )
                existing_idem = db.execute(idem_stmt).scalar_one_or_none()
                if existing_idem is not None:
                    if existing_idem.payload_hash != payload_hash:
                        raise ConflictError(
                            "Idempotency-Key was already used with a different AI job payload.",
                            error_code="IDEMPOTENCY_KEY_CONFLICT",
                        )
                    return AIJobEnqueueResult(
                        job=_to_job_read(existing_idem),
                        created=False,
                        deduplicated_by="IDEMPOTENCY_KEY",
                    )

            if payload.job_type == AIJobType.DOCUMENT_ANALYSIS:
                active_stmt = select(AIAnalysisJob).where(
                    AIAnalysisJob.job_type == AIJobType.DOCUMENT_ANALYSIS.value,
                    AIAnalysisJob.document_id == payload.document_id,
                    AIAnalysisJob.status.in_(ACTIVE_JOB_STATUSES),
                )
            else:
                active_stmt = select(AIAnalysisJob).where(
                    AIAnalysisJob.job_type == AIJobType.REQUEST_SUMMARY.value,
                    AIAnalysisJob.request_id == req.id,
                    AIAnalysisJob.status.in_(ACTIVE_JOB_STATUSES),
                )
            active_job = db.execute(
                with_row_lock(active_stmt.order_by(AIAnalysisJob.id.asc()), db)
            ).scalar_one_or_none()
            if active_job is not None:
                same_snapshot = (
                    active_job.document_sha256 == doc_sha256
                    and active_job.document_metadata_version == doc_meta_ver
                    and active_job.request_version_at_enqueue == req.version
                    and active_job.documents_digest_at_enqueue == documents_digest
                    and active_job.rule_evaluation_id_at_enqueue
                    == payload.rule_evaluation_id_at_enqueue
                    and active_job.analyses_digest_at_enqueue
                    == payload.analyses_digest_at_enqueue
                    and active_job.provider_name == provider_name
                    and active_job.model_name == model_name
                    and active_job.prompt_version == payload.prompt_version
                )
                if same_snapshot:
                    return AIJobEnqueueResult(
                        job=_to_job_read(active_job),
                        created=False,
                        deduplicated_by="ACTIVE_JOB",
                    )
                raise ConflictError(
                    "An active AI analysis job already exists for this target.",
                    error_code="ACTIVE_JOB_ALREADY_EXISTS",
                )

            job = AIAnalysisJob(
                job_type=payload.job_type.value,
                request_id=req.id,
                document_id=payload.document_id,
                document_sha256=doc_sha256,
                document_metadata_version=doc_meta_ver,
                request_version_at_enqueue=req.version,
                documents_digest_at_enqueue=documents_digest,
                rule_evaluation_id_at_enqueue=payload.rule_evaluation_id_at_enqueue,
                analyses_digest_at_enqueue=payload.analyses_digest_at_enqueue,
                status=AIJobStatus.QUEUED.value,
                provider_name=provider_name,
                model_name=model_name,
                prompt_version=payload.prompt_version,
                attempt_count=0,
                max_attempts=effective_max_attempts,
                next_retry_at=None,
                idempotency_key=idempotency_key,
                payload_hash=payload_hash if idempotency_key is not None else None,
                cancel_requested=False,
                error_code=None,
                error_detail_safe=None,
                requested_by=actor.id,
                worker_lease_owner=None,
                lease_generation=0,
                lease_expires_at=None,
                deadline_at=None,
                started_at=None,
                completed_at=None,
                created_at=now,
                updated_at=now,
            )
            db.add(job)
            try:
                db.flush()
            except IntegrityError as exc:
                raise ConflictError(
                    "Duplicate active AI analysis job or idempotency key conflict.",
                    error_code="ACTIVE_JOB_ALREADY_EXISTS",
                ) from exc

            AuditService.record_in_tx(
                db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="AI_JOB_ENQUEUED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="ai_analysis_job",
                entity_id=str(job.id),
                payload={
                    "job_type": job.job_type,
                    "request_id": str(job.request_id),
                    "document_id": str(job.document_id) if job.document_id else None,
                    "request_version_at_enqueue": job.request_version_at_enqueue,
                    "document_metadata_version": job.document_metadata_version,
                    "provider_name": job.provider_name,
                    "model_name": job.model_name,
                    "prompt_version": job.prompt_version,
                    "max_attempts": job.max_attempts,
                },
                ip_address=client_ip,
                created_at=now,
            )
            return AIJobEnqueueResult(
                job=_to_job_read(job),
                created=True,
                deduplicated_by="NONE",
            )

        return run_locked_write_transaction(
            self.engine,
            _tx,
            retry_attempts=self.settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def claim_next_job(
        self,
        *,
        worker_id: str,
        job_type: AIJobType | None = None,
    ) -> AIJobRead | None:
        """Atomically claim the oldest eligible QUEUED job with monotonic fencing token."""
        owner = _normalize_actor_worker_id(worker_id, field_name="worker_id")
        now = self._now()

        def _tx(db: Session) -> AIJobRead | None:
            dialect_name = db.connection().dialect.name
            job = db.execute(
                build_claim_next_job_stmt(
                    now=now, dialect_name=dialect_name, job_type=job_type
                )
            ).scalar_one_or_none()
            if job is None:
                return None

            target_status = initial_running_status_for_job_type(job.job_type)
            validate_job_transition(job.status, target_status)

            new_generation = job.lease_generation + 1
            new_attempt = job.attempt_count + 1
            deadline_at = now + timedelta(seconds=self.settings.AI_JOB_HARD_TIMEOUT_SEC)
            lease_expires_at = min(
                now + timedelta(seconds=self.settings.AI_WORKER_LEASE_TTL_SEC),
                deadline_at,
            )
            started_at = job.started_at or now

            upd_stmt = (
                update(AIAnalysisJob)
                .where(
                    AIAnalysisJob.id == job.id,
                    AIAnalysisJob.status == AIJobStatus.QUEUED.value,
                    AIAnalysisJob.lease_generation == job.lease_generation,
                    AIAnalysisJob.cancel_requested.is_(False),
                )
                .values(
                    status=target_status,
                    worker_lease_owner=owner,
                    lease_generation=new_generation,
                    attempt_count=new_attempt,
                    lease_expires_at=lease_expires_at,
                    deadline_at=deadline_at,
                    started_at=started_at,
                    next_retry_at=None,
                    updated_at=now,
                )
            )
            res = cast(CursorResult[Any], db.execute(upd_stmt))
            if res.rowcount != 1:
                raise ConflictError(
                    "Job claim contention conflict.",
                    error_code="JOB_CLAIM_CONFLICT",
                )

            db.expire(job)
            refreshed = db.execute(
                select(AIAnalysisJob).where(AIAnalysisJob.id == job.id)
            ).scalar_one()

            AuditService.record_in_tx(
                db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="AI_JOB_CLAIMED",
                actor_type=AuditActorType.SYSTEM,
                actor_id=None,
                actor_role=None,
                entity_type="ai_analysis_job",
                entity_id=str(refreshed.id),
                payload={
                    "job_type": refreshed.job_type,
                    "status": refreshed.status,
                    "worker_lease_owner": owner,
                    "lease_generation": new_generation,
                    "attempt_count": new_attempt,
                    "max_attempts": refreshed.max_attempts,
                },
                created_at=now,
            )
            return _to_job_read(refreshed)

        return run_locked_write_transaction(
            self.engine,
            _tx,
            retry_attempts=self.settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    @staticmethod
    def _assert_worker_fencing(
        job: AIAnalysisJob,
        *,
        worker_id: str,
        lease_generation: int,
        now: datetime,
    ) -> None:
        assert_worker_fencing(
            job,
            worker_id=worker_id,
            lease_generation=lease_generation,
            now=now,
        )

    def heartbeat_job(
        self,
        *,
        job_id: uuid.UUID,
        worker_id: str,
        lease_generation: int,
    ) -> AIJobHeartbeatResult:
        """Extend an active worker lease if and only if owner, generation, and deadlines hold."""
        owner = _normalize_actor_worker_id(worker_id, field_name="worker_id")
        now = self._now()

        def _tx(db: Session) -> AIJobHeartbeatResult:
            dialect_name = db.connection().dialect.name
            job = db.execute(
                build_lock_job_by_id_stmt(job_id=job_id, dialect_name=dialect_name)
            ).scalar_one_or_none()
            if job is None:
                raise NotFoundError(
                    "AI analysis job not found.",
                    error_code="AI_JOB_NOT_FOUND",
                )

            self._assert_worker_fencing(
                job,
                worker_id=owner,
                lease_generation=lease_generation,
                now=now,
            )

            deadline_utc = (
                ensure_utc(job.deadline_at)
                if job.deadline_at is not None
                else now + timedelta(seconds=self.settings.AI_JOB_HARD_TIMEOUT_SEC)
            )
            new_lease_expires = min(
                now + timedelta(seconds=self.settings.AI_WORKER_LEASE_TTL_SEC),
                deadline_utc,
            )

            upd_stmt = (
                update(AIAnalysisJob)
                .where(
                    AIAnalysisJob.id == job.id,
                    AIAnalysisJob.status == job.status,
                    AIAnalysisJob.worker_lease_owner == owner,
                    AIAnalysisJob.lease_generation == lease_generation,
                    AIAnalysisJob.cancel_requested.is_(False),
                )
                .values(
                    lease_expires_at=new_lease_expires,
                    updated_at=now,
                )
            )
            res = cast(CursorResult[Any], db.execute(upd_stmt))
            if res.rowcount != 1:
                raise ConflictError(
                    "Heartbeat rejected due to concurrent lease mutation.",
                    error_code="JOB_FENCING_CONFLICT",
                )

            return AIJobHeartbeatResult(
                job_id=job.id,
                worker_lease_owner=owner,
                lease_generation=lease_generation,
                status=AIJobStatus(job.status),
                lease_expires_at=new_lease_expires,
                deadline_at=deadline_utc,
            )

        return run_locked_write_transaction(
            self.engine,
            _tx,
            retry_attempts=self.settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def advance_job_stage(
        self,
        *,
        job_id: uuid.UUID,
        worker_id: str,
        lease_generation: int,
        target_status: AIJobStatus,
    ) -> AIJobRead:
        """Advance a running job to the next valid execution stage under fencing."""
        owner = _normalize_actor_worker_id(worker_id, field_name="worker_id")
        now = self._now()

        def _tx(db: Session) -> AIJobRead:
            dialect_name = db.connection().dialect.name
            job = db.execute(
                build_lock_job_by_id_stmt(job_id=job_id, dialect_name=dialect_name)
            ).scalar_one_or_none()
            if job is None:
                raise NotFoundError(
                    "AI analysis job not found.",
                    error_code="AI_JOB_NOT_FOUND",
                )

            self._assert_worker_fencing(
                job,
                worker_id=owner,
                lease_generation=lease_generation,
                now=now,
            )
            allowed_stages = ALLOWED_STAGE_PROGRESSION.get(job.status, frozenset())
            if target_status.value not in allowed_stages:
                raise ConflictError(
                    f"Invalid running stage progression: {job.status} -> {target_status.value}.",
                    error_code="INVALID_JOB_STATE_TRANSITION",
                )

            upd_stmt = (
                update(AIAnalysisJob)
                .where(
                    AIAnalysisJob.id == job.id,
                    AIAnalysisJob.status == job.status,
                    AIAnalysisJob.worker_lease_owner == owner,
                    AIAnalysisJob.lease_generation == lease_generation,
                    AIAnalysisJob.cancel_requested.is_(False),
                )
                .values(
                    status=target_status.value,
                    updated_at=now,
                )
            )
            res = cast(CursorResult[Any], db.execute(upd_stmt))
            if res.rowcount != 1:
                raise ConflictError(
                    "Stage transition rejected due to fencing mismatch.",
                    error_code="JOB_FENCING_CONFLICT",
                )

            db.expire(job)
            refreshed = db.execute(
                select(AIAnalysisJob).where(AIAnalysisJob.id == job.id)
            ).scalar_one()
            return _to_job_read(refreshed)

        return run_locked_write_transaction(
            self.engine,
            _tx,
            retry_attempts=self.settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def complete_job(
        self,
        *,
        job_id: uuid.UUID,
        worker_id: str,
        lease_generation: int,
        terminal_status: AIJobStatus = AIJobStatus.COMPLETED,
    ) -> AIJobRead:
        """Finalize a running job as COMPLETED or STALE while clearing lease ownership."""
        owner = _normalize_actor_worker_id(worker_id, field_name="worker_id")
        if terminal_status not in {AIJobStatus.COMPLETED, AIJobStatus.STALE}:
            raise ConflictError(
                "complete_job only supports COMPLETED or STALE terminal states.",
                error_code="INVALID_JOB_STATE_TRANSITION",
            )
        now = self._now()

        def _tx(db: Session) -> AIJobRead:
            dialect_name = db.connection().dialect.name
            job = db.execute(
                build_lock_job_by_id_stmt(job_id=job_id, dialect_name=dialect_name)
            ).scalar_one_or_none()
            if job is None:
                raise NotFoundError(
                    "AI analysis job not found.",
                    error_code="AI_JOB_NOT_FOUND",
                )

            self._assert_worker_fencing(
                job,
                worker_id=owner,
                lease_generation=lease_generation,
                now=now,
            )
            validate_job_transition(job.status, terminal_status.value)
            previous_status = job.status

            upd_stmt = (
                update(AIAnalysisJob)
                .where(
                    AIAnalysisJob.id == job.id,
                    AIAnalysisJob.status == job.status,
                    AIAnalysisJob.worker_lease_owner == owner,
                    AIAnalysisJob.lease_generation == lease_generation,
                    AIAnalysisJob.cancel_requested.is_(False),
                )
                .values(
                    status=terminal_status.value,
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
                    "Job completion rejected due to fencing mismatch.",
                    error_code="JOB_FENCING_CONFLICT",
                )

            db.expire(job)
            refreshed = db.execute(
                select(AIAnalysisJob).where(AIAnalysisJob.id == job.id)
            ).scalar_one()

            event_type = (
                "AI_JOB_COMPLETED"
                if terminal_status == AIJobStatus.COMPLETED
                else "AI_JOB_MARKED_STALE"
            )
            AuditService.record_in_tx(
                db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type=event_type,
                actor_type=AuditActorType.SYSTEM,
                actor_id=None,
                actor_role=None,
                entity_type="ai_analysis_job",
                entity_id=str(refreshed.id),
                payload={
                    "previous_status": previous_status,
                    "status": refreshed.status,
                    "worker_lease_owner": owner,
                    "lease_generation": refreshed.lease_generation,
                    "attempt_count": refreshed.attempt_count,
                },
                created_at=now,
            )
            return _to_job_read(refreshed)

        return run_locked_write_transaction(
            self.engine,
            _tx,
            retry_attempts=self.settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def fail_job(
        self,
        *,
        job_id: uuid.UUID,
        worker_id: str,
        lease_generation: int,
        error_code: str,
        error_detail: str | None = None,
        retryable: bool = False,
    ) -> AIJobRead:
        """Record sanitized failure and either requeue with deterministic backoff or mark FAILED."""
        owner = _normalize_actor_worker_id(worker_id, field_name="worker_id")
        safe_code = sanitize_job_error_code(error_code)
        safe_detail = sanitize_job_error_detail(error_detail)
        now = self._now()

        def _tx(db: Session) -> AIJobRead:
            dialect_name = db.connection().dialect.name
            job = db.execute(
                build_lock_job_by_id_stmt(job_id=job_id, dialect_name=dialect_name)
            ).scalar_one_or_none()
            if job is None:
                raise NotFoundError(
                    "AI analysis job not found.",
                    error_code="AI_JOB_NOT_FOUND",
                )

            self._assert_worker_fencing(
                job,
                worker_id=owner,
                lease_generation=lease_generation,
                now=now,
            )

            should_retry = retryable and job.attempt_count < job.max_attempts
            next_status = (
                AIJobStatus.QUEUED.value if should_retry else AIJobStatus.FAILED.value
            )
            validate_job_transition(job.status, next_status)
            new_generation = job.lease_generation + 1
            previous_status = job.status

            if should_retry:
                backoff_sec = compute_retry_backoff_seconds(
                    job.attempt_count,
                    base_delay_sec=self.settings.AI_WORKER_HEARTBEAT_INTERVAL_SEC,
                    max_delay_sec=self.settings.AI_WORKER_LEASE_TTL_SEC,
                )
                next_retry_at: datetime | None = now + timedelta(seconds=backoff_sec)
                deadline_at: datetime | None = None
                completed_at: datetime | None = None
                event_type = "AI_JOB_REQUEUED"
            else:
                backoff_sec = 0.0
                next_retry_at = None
                deadline_at = job.deadline_at
                completed_at = now
                event_type = "AI_JOB_FAILED"

            upd_stmt = (
                update(AIAnalysisJob)
                .where(
                    AIAnalysisJob.id == job.id,
                    AIAnalysisJob.status == job.status,
                    AIAnalysisJob.worker_lease_owner == owner,
                    AIAnalysisJob.lease_generation == lease_generation,
                    AIAnalysisJob.cancel_requested.is_(False),
                )
                .values(
                    status=next_status,
                    lease_generation=new_generation,
                    worker_lease_owner=None,
                    lease_expires_at=None,
                    next_retry_at=next_retry_at,
                    deadline_at=deadline_at,
                    completed_at=completed_at,
                    error_code=safe_code,
                    error_detail_safe=safe_detail,
                    updated_at=now,
                )
            )
            res = cast(CursorResult[Any], db.execute(upd_stmt))
            if res.rowcount != 1:
                raise ConflictError(
                    "Failure update rejected due to fencing mismatch.",
                    error_code="JOB_FENCING_CONFLICT",
                )

            db.expire(job)
            refreshed = db.execute(
                select(AIAnalysisJob).where(AIAnalysisJob.id == job.id)
            ).scalar_one()

            AuditService.record_in_tx(
                db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type=event_type,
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
                    "attempt_count": refreshed.attempt_count,
                    "max_attempts": refreshed.max_attempts,
                    "retryable": retryable,
                    "backoff_sec": backoff_sec,
                    "error_code": safe_code,
                    "error_detail_safe": safe_detail,
                },
                created_at=now,
            )
            return _to_job_read(refreshed)

        return run_locked_write_transaction(
            self.engine,
            _tx,
            retry_attempts=self.settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def cancel_job(
        self,
        actor: CurrentUser,
        *,
        job_id: uuid.UUID,
        reason: str | None = None,
        client_ip: str | None = None,
    ) -> AIJobRead:
        """Atomically cancel a queued or running job, bump lease_generation, and clear lease."""
        safe_reason = sanitize_job_error_detail(reason)
        now = self._now()

        def _tx(db: Session) -> AIJobRead:
            dialect_name = db.connection().dialect.name
            job = db.execute(
                build_lock_job_by_id_stmt(job_id=job_id, dialect_name=dialect_name)
            ).scalar_one_or_none()
            if job is None:
                raise NotFoundError(
                    "AI analysis job not found.",
                    error_code="AI_JOB_NOT_FOUND",
                )

            req = db.execute(
                select(PurchaseRequest).where(PurchaseRequest.id == job.request_id)
            ).scalar_one_or_none()
            if req is None:  # pragma: no cover
                raise NotFoundError(
                    "Parent purchase request not found.",
                    error_code="REQUEST_NOT_FOUND",
                )
            assert_can_cancel_ai_job(
                actor,
                requested_by=job.requested_by,
                requester_id=req.requester_id,
                department_id=req.department_id,
            )

            validate_job_transition(job.status, AIJobStatus.CANCELLED.value)
            previous_status = job.status
            previous_owner = job.worker_lease_owner
            new_generation = job.lease_generation + 1

            upd_stmt = (
                update(AIAnalysisJob)
                .where(
                    AIAnalysisJob.id == job.id,
                    AIAnalysisJob.status == job.status,
                    AIAnalysisJob.lease_generation == job.lease_generation,
                )
                .values(
                    status=AIJobStatus.CANCELLED.value,
                    cancel_requested=True,
                    lease_generation=new_generation,
                    worker_lease_owner=None,
                    lease_expires_at=None,
                    next_retry_at=None,
                    completed_at=now,
                    error_code="JOB_CANCELLED",
                    error_detail_safe=safe_reason,
                    updated_at=now,
                )
            )
            res = cast(CursorResult[Any], db.execute(upd_stmt))
            if res.rowcount != 1:
                raise ConflictError(
                    "Concurrent state change prevented job cancellation.",
                    error_code="JOB_CANCEL_CONFLICT",
                )

            db.expire(job)
            refreshed = db.execute(
                select(AIAnalysisJob).where(AIAnalysisJob.id == job.id)
            ).scalar_one()

            AuditService.record_in_tx(
                db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="AI_JOB_CANCELLED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="ai_analysis_job",
                entity_id=str(refreshed.id),
                payload={
                    "previous_status": previous_status,
                    "previous_worker_lease_owner": previous_owner,
                    "status": refreshed.status,
                    "lease_generation": new_generation,
                    "reason_safe": safe_reason,
                },
                ip_address=client_ip,
                created_at=now,
            )
            return _to_job_read(refreshed)

        return run_locked_write_transaction(
            self.engine,
            _tx,
            retry_attempts=self.settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def reap_expired_jobs(
        self,
        *,
        reaper_id: str,
        batch_size: int = 20,
    ) -> AIJobReapSummary:
        """Safely detect and recover/timeout expired running jobs under deterministic locking."""
        safe_reaper_id = _normalize_actor_worker_id(reaper_id, field_name="reaper_id")
        now = self._now()

        def _tx(db: Session) -> AIJobReapSummary:
            dialect_name = db.connection().dialect.name
            expired_jobs: list[AIAnalysisJob] = list(
                db.execute(
                    build_reap_expired_jobs_stmt(
                        now=now,
                        dialect_name=dialect_name,
                        batch_size=batch_size,
                    )
                )
                .scalars()
                .all()
            )
            requeued_ids: list[uuid.UUID] = []
            failed_ids: list[uuid.UUID] = []
            timed_out_ids: list[uuid.UUID] = []

            for job in expired_jobs:
                if job.status not in RUNNING_JOB_STATUSES or job.cancel_requested:
                    continue

                deadline_hit = (
                    job.deadline_at is not None and ensure_utc(job.deadline_at) <= now
                )
                lease_hit = (
                    job.lease_expires_at is not None
                    and ensure_utc(job.lease_expires_at) < now
                )

                if deadline_hit:
                    next_status = AIJobStatus.TIMED_OUT.value
                    err_code = "JOB_HARD_DEADLINE_EXCEEDED"
                    err_detail = "AI analysis job exceeded hard execution deadline."
                    next_retry_at: datetime | None = None
                    deadline_at: datetime | None = job.deadline_at
                    completed_at: datetime | None = now
                    event_type = "AI_JOB_TIMED_OUT"
                    backoff_sec = 0.0
                elif lease_hit:
                    if job.attempt_count >= job.max_attempts:
                        next_status = AIJobStatus.FAILED.value
                        err_code = "JOB_MAX_ATTEMPTS_EXCEEDED"
                        err_detail = (
                            "Worker lease expired and maximum retry attempts were reached."
                        )
                        next_retry_at = None
                        deadline_at = job.deadline_at
                        completed_at = now
                        event_type = "AI_JOB_FAILED"
                        backoff_sec = 0.0
                    else:
                        backoff_sec = compute_retry_backoff_seconds(
                            job.attempt_count,
                            base_delay_sec=self.settings.AI_WORKER_HEARTBEAT_INTERVAL_SEC,
                            max_delay_sec=self.settings.AI_WORKER_LEASE_TTL_SEC,
                        )
                        next_status = AIJobStatus.QUEUED.value
                        err_code = "WORKER_LEASE_EXPIRED"
                        err_detail = (
                            "Worker lease expired before completion; job requeued for retry."
                        )
                        next_retry_at = now + timedelta(seconds=backoff_sec)
                        deadline_at = None
                        completed_at = None
                        event_type = "AI_JOB_REQUEUED"
                else:  # pragma: no cover
                    continue

                validate_job_transition(job.status, next_status)
                previous_status = job.status
                previous_owner = job.worker_lease_owner
                new_generation = job.lease_generation + 1

                upd_stmt = (
                    update(AIAnalysisJob)
                    .where(
                        AIAnalysisJob.id == job.id,
                        AIAnalysisJob.status == job.status,
                        AIAnalysisJob.lease_generation == job.lease_generation,
                        AIAnalysisJob.cancel_requested.is_(False),
                    )
                    .values(
                        status=next_status,
                        lease_generation=new_generation,
                        worker_lease_owner=None,
                        lease_expires_at=None,
                        next_retry_at=next_retry_at,
                        deadline_at=deadline_at,
                        completed_at=completed_at,
                        error_code=err_code,
                        error_detail_safe=err_detail,
                        updated_at=now,
                    )
                )
                res = cast(CursorResult[Any], db.execute(upd_stmt))
                if res.rowcount != 1:  # pragma: no cover
                    continue

                if next_status == AIJobStatus.TIMED_OUT.value:
                    timed_out_ids.append(job.id)
                elif next_status == AIJobStatus.FAILED.value:
                    failed_ids.append(job.id)
                else:
                    requeued_ids.append(job.id)

                AuditService.record_in_tx(
                    db,
                    event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                    event_type=event_type,
                    actor_type=AuditActorType.SYSTEM,
                    actor_id=None,
                    actor_role=None,
                    entity_type="ai_analysis_job",
                    entity_id=str(job.id),
                    payload={
                        "reaper_id": safe_reaper_id,
                        "previous_status": previous_status,
                        "previous_worker_lease_owner": previous_owner,
                        "status": next_status,
                        "lease_generation": new_generation,
                        "attempt_count": job.attempt_count,
                        "max_attempts": job.max_attempts,
                        "backoff_sec": backoff_sec,
                        "error_code": err_code,
                        "error_detail_safe": err_detail,
                    },
                    created_at=now,
                )

            return AIJobReapSummary(
                reaper_id=safe_reaper_id,
                scanned_count=len(expired_jobs),
                requeued_ids=requeued_ids,
                failed_ids=failed_ids,
                timed_out_ids=timed_out_ids,
            )

        return run_locked_write_transaction(
            self.engine,
            _tx,
            retry_attempts=self.settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def get_job(
        self,
        db: Session,
        actor: CurrentUser,
        *,
        job_id: uuid.UUID,
    ) -> AIJobRead:
        """Read one AI analysis job after enforcing purchase request read scope."""
        job = db.execute(
            select(AIAnalysisJob).where(AIAnalysisJob.id == job_id)
        ).scalar_one_or_none()
        if job is None:
            raise NotFoundError(
                "AI analysis job not found.",
                error_code="AI_JOB_NOT_FOUND",
            )
        req = db.execute(
            select(PurchaseRequest).where(PurchaseRequest.id == job.request_id)
        ).scalar_one_or_none()
        if req is None:  # pragma: no cover
            raise NotFoundError(
                "Parent purchase request not found.",
                error_code="REQUEST_NOT_FOUND",
            )
        assert_can_read_ai_job(
            actor,
            requester_id=req.requester_id,
            department_id=req.department_id,
        )
        return _to_job_read(job)

    def list_request_jobs(
        self,
        db: Session,
        actor: CurrentUser,
        *,
        request_id: uuid.UUID,
    ) -> list[AIJobRead]:
        """List AI analysis jobs belonging to a request in deterministic order."""
        req = db.execute(
            select(PurchaseRequest).where(PurchaseRequest.id == request_id)
        ).scalar_one_or_none()
        if req is None:
            raise NotFoundError(
                "Purchase request not found.",
                error_code="REQUEST_NOT_FOUND",
            )
        assert_can_read_ai_job(
            actor,
            requester_id=req.requester_id,
            department_id=req.department_id,
        )
        jobs: list[AIAnalysisJob] = list(
            db.execute(
                select(AIAnalysisJob)
                .where(AIAnalysisJob.request_id == request_id)
                .order_by(AIAnalysisJob.created_at.asc(), AIAnalysisJob.id.asc())
            )
            .scalars()
            .all()
        )
        return [_to_job_read(job) for job in jobs]
