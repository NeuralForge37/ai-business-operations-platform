"""Integration tests covering all 18 ADIM 6.1 AI job queue & worker lifecycle scenarios."""

from __future__ import annotations

import hashlib
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from app.core.authorization import CurrentUser
from app.core.config import Settings
from app.core.database import (
    create_db_engine,
    create_session_factory,
    run_locked_write_transaction,
)
from app.core.exceptions import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ServiceUnavailableError,
    ValidationDomainError,
)
from app.models.ai import AIAnalysisJob, AIJobStatus, AIJobType
from app.models.audit import AuditLog
from app.models.department import Department
from app.models.document import Document, DocumentMetadataSource, DocumentType
from app.models.procurement import PurchaseRequest, PurchaseRequestStatus
from app.models.user import Role, User
from app.schemas.ai_jobs import AIJobEnqueueRequest
from app.services.ai_job_queue import (
    AIJobQueueService,
    compute_retry_backoff_seconds,
)
from app.services.audit_service import AuditService
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests.conftest import run_alembic_upgrade


class _MutableClock:
    def __init__(self, initial: datetime) -> None:
        self._lock = threading.Lock()
        self.now = initial

    def __call__(self) -> datetime:
        with self._lock:
            return self.now

    def advance(self, **kwargs: float) -> datetime:
        with self._lock:
            self.now = self.now + timedelta(**kwargs)
            return self.now


def _test_settings(
    db_url: str,
    *,
    ai_provider: str = "mock",
    lease_ttl_sec: float = 20.0,
    heartbeat_sec: float = 6.0,
    hard_timeout_sec: float = 60.0,
    max_attempts: int = 3,
) -> Settings:
    return Settings(
        APP_ENV="test",
        DATABASE_URL=db_url,
        JWT_SECRET_KEY=SecretStr("K9!mP4#xQ8@zL2$vN7^wR5&tY1*bC6(fD3)hJ0+s"),
        ARGON2_MEMORY_COST=1024,
        ARGON2_TIME_COST=1,
        ARGON2_PARALLELISM=1,
        ARGON2_MAX_CONCURRENT=2,
        SQLITE_AUDIT_RETRY_ATTEMPTS=12,
        AI_PROVIDER=ai_provider,  # type: ignore[arg-type]
        AI_WORKER_LEASE_TTL_SEC=lease_ttl_sec,
        AI_WORKER_HEARTBEAT_INTERVAL_SEC=heartbeat_sec,
        AI_JOB_HARD_TIMEOUT_SEC=hard_timeout_sec,
        AI_JOB_MAX_ATTEMPTS=max_attempts,
    )


def _as_actor(user: User) -> CurrentUser:
    return CurrentUser(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        role=Role(user.role),
        department_id=user.department_id,
        token_version=user.token_version,
        is_active=user.is_active,
    )


def _seed_queue_world(engine: Any) -> dict[str, Any]:
    def _tx(db: Session) -> dict[str, Any]:
        dept_eng = Department(code="ENG", name="Engineering", cost_center="CC-100")
        dept_fin = Department(code="FIN", name="Finance", cost_center="CC-200")
        db.add_all([dept_eng, dept_fin])
        db.flush()

        emp_eng = User(
            email="emp.eng@p5s61.example",
            full_name="Eng Employee",
            password_hash="argon2-hash",
            role=Role.EMPLOYEE.value,
            department_id=dept_eng.id,
            is_active=True,
        )
        other_eng = User(
            email="other.eng@p5s61.example",
            full_name="Other Eng Employee",
            password_hash="argon2-hash",
            role=Role.EMPLOYEE.value,
            department_id=dept_eng.id,
            is_active=True,
        )
        mgr_eng = User(
            email="mgr.eng@p5s61.example",
            full_name="Eng Manager",
            password_hash="argon2-hash",
            role=Role.DEPARTMENT_MANAGER.value,
            department_id=dept_eng.id,
            is_active=True,
        )
        proc = User(
            email="proc@p5s61.example",
            full_name="Proc Officer",
            password_hash="argon2-hash",
            role=Role.PROCUREMENT_OFFICER.value,
            department_id=dept_eng.id,
            is_active=True,
        )
        fin = User(
            email="fin@p5s61.example",
            full_name="Finance Officer",
            password_hash="argon2-hash",
            role=Role.FINANCE_OFFICER.value,
            department_id=dept_fin.id,
            is_active=True,
        )
        admin = User(
            email="admin@p5s61.example",
            full_name="System Admin",
            password_hash="argon2-hash",
            role=Role.SYSTEM_ADMIN.value,
            department_id=dept_eng.id,
            is_active=True,
        )
        db.add_all([emp_eng, other_eng, mgr_eng, proc, fin, admin])
        db.flush()

        requests: list[PurchaseRequest] = []
        docs: list[Document] = []
        for idx in range(1, 5):
            req = PurchaseRequest(
                request_number=f"PR-2026-00010{idx}",
                requester_id=emp_eng.id,
                department_id=dept_eng.id,
                title=f"Cloud Server Batch {idx}",
                description="Purchase request fixture for AI job lifecycle testing.",
                category="IT_EQUIPMENT",
                currency="TRY",
                declared_amount=Decimal("25000.00"),
                computed_subtotal=Decimal("20000.00"),
                computed_tax_total=Decimal("5000.00"),
                computed_total=Decimal("25000.00"),
                base_currency="TRY",
                fiscal_year=2026,
                fiscal_quarter=2,
                status=PurchaseRequestStatus.DRAFT.value,
                version=1,
            )
            db.add(req)
            db.flush()
            requests.append(req)

            doc = Document(
                request_id=req.id,
                uploaded_by=emp_eng.id,
                doc_type=DocumentType.QUOTE.value,
                metadata_source=DocumentMetadataSource.USER_DECLARED.value,
                original_filename_sanitized=f"quote_{idx}.pdf",
                storage_key=f"isolated/req_{idx}/quote_{idx}_{uuid.uuid4().hex}.pdf",
                mime_type_verified="application/pdf",
                size_bytes=4096,
                sha256_hash=hashlib.sha256(f"doc-{idx}".encode()).hexdigest(),
                metadata_version=1,
                is_active=True,
            )
            db.add(doc)
            db.flush()
            docs.append(doc)

        inactive_doc = Document(
            request_id=requests[0].id,
            uploaded_by=emp_eng.id,
            doc_type=DocumentType.OTHER.value,
            metadata_source=DocumentMetadataSource.USER_DECLARED.value,
            original_filename_sanitized="superseded.pdf",
            storage_key=f"isolated/req_1/superseded_{uuid.uuid4().hex}.pdf",
            mime_type_verified="application/pdf",
            size_bytes=1024,
            sha256_hash=hashlib.sha256(b"inactive").hexdigest(),
            metadata_version=1,
            is_active=False,
        )
        db.add(inactive_doc)
        db.flush()

        return {
            "actors": {
                "emp_eng": _as_actor(emp_eng),
                "other_eng": _as_actor(other_eng),
                "mgr_eng": _as_actor(mgr_eng),
                "proc": _as_actor(proc),
                "fin": _as_actor(fin),
                "admin": _as_actor(admin),
            },
            "request_ids": [r.id for r in requests],
            "doc_ids": [d.id for d in docs],
            "inactive_doc_id": inactive_doc.id,
        }

    return run_locked_write_transaction(engine, _tx)


def test_atomic_claim_heartbeat_fencing_retry_deadline_and_audit_chain(
    tmp_path: Path,
) -> None:
    """Covers scenarios 1, 3, 4, 5, 6, 9, 10, 11, 13, 14, 15, 16, 17."""
    db_url = f"sqlite:///{(tmp_path / 'ai_job_lifecycle.db').as_posix()}"
    run_alembic_upgrade(db_url)
    settings = _test_settings(db_url)
    engine = create_db_engine(db_url, busy_timeout_ms=settings.SQLITE_BUSY_TIMEOUT_MS)
    sf = create_session_factory(engine)
    clock = _MutableClock(datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC))
    svc = AIJobQueueService(settings=settings, engine=engine, clock=clock)

    try:
        world = _seed_queue_world(engine)
        actors: dict[str, CurrentUser] = world["actors"]
        emp_eng = actors["emp_eng"]
        other_eng = actors["other_eng"]
        mgr_eng = actors["mgr_eng"]
        admin = actors["admin"]
        req_id: uuid.UUID = world["request_ids"][0]
        doc_id: uuid.UUID = world["doc_ids"][0]
        inactive_doc_id: uuid.UUID = world["inactive_doc_id"]

        # Guard: system_admin cannot enqueue, inactive doc rejected
        with pytest.raises(ForbiddenError) as admin_exc:
            svc.enqueue_job(
                admin,
                AIJobEnqueueRequest(
                    job_type=AIJobType.DOCUMENT_ANALYSIS,
                    request_id=req_id,
                    document_id=doc_id,
                ),
            )
        assert admin_exc.value.error_code == "INSUFFICIENT_ROLE"

        with pytest.raises(ConflictError) as inact_exc:
            svc.enqueue_job(
                emp_eng,
                AIJobEnqueueRequest(
                    job_type=AIJobType.DOCUMENT_ANALYSIS,
                    request_id=req_id,
                    document_id=inactive_doc_id,
                ),
            )
        assert inact_exc.value.error_code == "DOCUMENT_INACTIVE"

        # Disabled provider blocks new job creation cleanly
        disabled_svc = AIJobQueueService(
            settings=_test_settings(db_url, ai_provider="disabled"),
            engine=engine,
            clock=clock,
        )
        with pytest.raises(ServiceUnavailableError) as disabled_exc:
            disabled_svc.enqueue_job(
                emp_eng,
                AIJobEnqueueRequest(
                    job_type=AIJobType.DOCUMENT_ANALYSIS,
                    request_id=req_id,
                    document_id=doc_id,
                ),
            )
        assert disabled_exc.value.error_code == "AI_PROVIDER_DISABLED"

        # Scenario 1 & 13: Enqueue + Idempotency + Active Deduplication
        enq_1 = svc.enqueue_job(
            emp_eng,
            AIJobEnqueueRequest(
                job_type=AIJobType.DOCUMENT_ANALYSIS,
                request_id=req_id,
                document_id=doc_id,
                idempotency_key="idem-doc-job-0001",
            ),
            client_ip="127.0.0.1",
        )
        assert enq_1.created is True
        assert enq_1.deduplicated_by == "NONE"
        assert enq_1.job.status == AIJobStatus.QUEUED
        assert enq_1.job.lease_generation == 0
        assert enq_1.job.attempt_count == 0
        assert enq_1.job.cancel_requested is False

        # Identical idempotency key + identical payload -> same job returned
        enq_idem_repeat = svc.enqueue_job(
            emp_eng,
            AIJobEnqueueRequest(
                job_type=AIJobType.DOCUMENT_ANALYSIS,
                request_id=req_id,
                document_id=doc_id,
                idempotency_key="idem-doc-job-0001",
            ),
        )
        assert enq_idem_repeat.created is False
        assert enq_idem_repeat.deduplicated_by == "IDEMPOTENCY_KEY"
        assert enq_idem_repeat.job.id == enq_1.job.id

        # Same idempotency key + DIFFERENT payload -> IDEMPOTENCY_KEY_CONFLICT
        with pytest.raises(ConflictError) as idem_conflict:
            svc.enqueue_job(
                emp_eng,
                AIJobEnqueueRequest(
                    job_type=AIJobType.DOCUMENT_ANALYSIS,
                    request_id=req_id,
                    document_id=doc_id,
                    prompt_version="v2",
                    idempotency_key="idem-doc-job-0001",
                ),
            )
        assert idem_conflict.value.error_code == "IDEMPOTENCY_KEY_CONFLICT"

        # Repeated enqueue without idempotency key while active with matching snapshot
        enq_active_dup = svc.enqueue_job(
            mgr_eng,
            AIJobEnqueueRequest(
                job_type=AIJobType.DOCUMENT_ANALYSIS,
                request_id=req_id,
                document_id=doc_id,
            ),
        )
        assert enq_active_dup.created is False
        assert enq_active_dup.deduplicated_by == "ACTIVE_JOB"
        assert enq_active_dup.job.id == enq_1.job.id

        # Different model while active -> ACTIVE_JOB_ALREADY_EXISTS
        with pytest.raises(ConflictError) as active_conflict:
            svc.enqueue_job(
                mgr_eng,
                AIJobEnqueueRequest(
                    job_type=AIJobType.DOCUMENT_ANALYSIS,
                    request_id=req_id,
                    document_id=doc_id,
                    model_name="different-model-v2",
                ),
            )
        assert active_conflict.value.error_code == "ACTIVE_JOB_ALREADY_EXISTS"

        # Scenario 14: Invalid transition on QUEUED job rejected before claim
        with pytest.raises(ConflictError) as queued_complete_exc:
            svc.complete_job(
                job_id=enq_1.job.id,
                worker_id="worker-a",
                lease_generation=0,
            )
        assert queued_complete_exc.value.error_code == "INVALID_JOB_STATE_TRANSITION"

        # Scenario 1: Atomic claim transitions QUEUED -> EXTRACTING_TEXT
        claimed_1 = svc.claim_next_job(worker_id="worker-a")
        assert claimed_1 is not None
        assert claimed_1.id == enq_1.job.id
        assert claimed_1.status == AIJobStatus.EXTRACTING_TEXT
        assert claimed_1.worker_lease_owner == "worker-a"
        assert claimed_1.lease_generation == 1
        assert claimed_1.attempt_count == 1
        assert claimed_1.lease_expires_at == clock() + timedelta(seconds=20)
        assert claimed_1.deadline_at == clock() + timedelta(seconds=60)
        assert svc.claim_next_job(worker_id="worker-b") is None

        # Scenario 4 & 5: Valid heartbeat succeeds; wrong worker/stale generation fails
        clock.advance(seconds=5)
        hb = svc.heartbeat_job(
            job_id=claimed_1.id,
            worker_id="worker-a",
            lease_generation=1,
        )
        assert hb.lease_generation == 1
        assert hb.lease_expires_at == clock() + timedelta(seconds=20)

        with pytest.raises(ConflictError) as stale_gen_exc:
            svc.heartbeat_job(
                job_id=claimed_1.id,
                worker_id="worker-a",
                lease_generation=0,
            )
        assert stale_gen_exc.value.error_code == "JOB_FENCING_STALE_GENERATION"

        with pytest.raises(ConflictError) as wrong_owner_exc:
            svc.complete_job(
                job_id=claimed_1.id,
                worker_id="worker-rogue",
                lease_generation=1,
            )
        assert wrong_owner_exc.value.error_code == "JOB_FENCING_OWNER_MISMATCH"

        # Scenario 6: Lease expires -> reaper requeues -> Worker A fenced -> Worker B takes over
        clock.advance(seconds=21)
        # Even before reaper runs, expired Worker A cannot heartbeat or complete!
        with pytest.raises(ConflictError) as expired_hb_exc:
            svc.heartbeat_job(
                job_id=claimed_1.id,
                worker_id="worker-a",
                lease_generation=1,
            )
        assert expired_hb_exc.value.error_code == "JOB_LEASE_EXPIRED"

        reap_1 = svc.reap_expired_jobs(reaper_id="reaper-1")
        assert reap_1.requeued_ids == [claimed_1.id]
        assert reap_1.failed_ids == []
        assert reap_1.timed_out_ids == []

        with sf() as db:
            job_after_reap = svc.get_job(db, emp_eng, job_id=claimed_1.id)
            assert job_after_reap.status == AIJobStatus.QUEUED
            assert job_after_reap.lease_generation == 2
            assert job_after_reap.worker_lease_owner is None
            assert job_after_reap.lease_expires_at is None
            expected_backoff = compute_retry_backoff_seconds(
                1,
                base_delay_sec=settings.AI_WORKER_HEARTBEAT_INTERVAL_SEC,
                max_delay_sec=settings.AI_WORKER_LEASE_TTL_SEC,
            )
            assert expected_backoff == 6.0
            assert job_after_reap.next_retry_at == clock() + timedelta(seconds=6.0)

        # Scenario 10: Not claimable before next_retry_at, Worker A old gen=1 blocked
        with pytest.raises(ConflictError) as stale_after_reap_exc:
            svc.complete_job(
                job_id=claimed_1.id,
                worker_id="worker-a",
                lease_generation=1,
            )
        assert stale_after_reap_exc.value.error_code == "JOB_FENCING_STALE_GENERATION"

        clock.advance(seconds=5)
        assert svc.claim_next_job(worker_id="worker-b") is None
        clock.advance(seconds=1)
        claimed_2 = svc.claim_next_job(worker_id="worker-b")
        assert claimed_2 is not None
        assert claimed_2.worker_lease_owner == "worker-b"
        assert claimed_2.lease_generation == 3
        assert claimed_2.attempt_count == 2

        # Stage progression & invalid stage progression check
        running_ai = svc.advance_job_stage(
            job_id=claimed_2.id,
            worker_id="worker-b",
            lease_generation=3,
            target_status=AIJobStatus.RUNNING_AI,
        )
        assert running_ai.status == AIJobStatus.RUNNING_AI
        with pytest.raises(ConflictError) as bad_stage_exc:
            svc.advance_job_stage(
                job_id=claimed_2.id,
                worker_id="worker-b",
                lease_generation=3,
                target_status=AIJobStatus.EXTRACTING_TEXT,
            )
        assert bad_stage_exc.value.error_code == "INVALID_JOB_STATE_TRANSITION"

        validating = svc.advance_job_stage(
            job_id=claimed_2.id,
            worker_id="worker-b",
            lease_generation=3,
            target_status=AIJobStatus.VALIDATING,
        )
        assert validating.status == AIJobStatus.VALIDATING

        completed = svc.complete_job(
            job_id=claimed_2.id,
            worker_id="worker-b",
            lease_generation=3,
        )
        assert completed.status == AIJobStatus.COMPLETED
        assert completed.worker_lease_owner is None
        assert completed.lease_expires_at is None
        assert completed.completed_at == clock()

        # Worker A returning long after completion still gets fenced cleanly
        with pytest.raises(ConflictError):
            svc.complete_job(
                job_id=claimed_2.id,
                worker_id="worker-a",
                lease_generation=1,
            )

        # Scenario 14: Terminal job cannot be cancelled or re-completed
        with pytest.raises(ConflictError) as cancel_done_exc:
            svc.cancel_job(emp_eng, job_id=completed.id, reason="too late")
        assert cancel_done_exc.value.error_code == "INVALID_JOB_STATE_TRANSITION"

        with pytest.raises(ValidationDomainError):
            svc.claim_next_job(worker_id="   ")

        # Scenario 10 & 11 & 15: Retryable fail_job -> backoff -> max attempts -> FAILED + redaction
        req2 = world["request_ids"][1]
        doc2 = world["doc_ids"][1]
        summary_enq = svc.enqueue_job(
            emp_eng,
            AIJobEnqueueRequest(
                job_type=AIJobType.REQUEST_SUMMARY,
                request_id=req2,
                max_attempts=2,
            ),
        )
        sum_1 = svc.claim_next_job(worker_id="worker-sum-1", job_type=AIJobType.REQUEST_SUMMARY)
        assert sum_1 is not None
        assert sum_1.id == summary_enq.job.id
        assert sum_1.status == AIJobStatus.RUNNING_AI

        requeued = svc.fail_job(
            job_id=sum_1.id,
            worker_id="worker-sum-1",
            lease_generation=sum_1.lease_generation,
            error_code="upstream error 502!",
            error_detail=(
                "Timeout calling sk-proj-secret1234567890abcdef from "
                "C:\\secret\\payload.json for user@corp.example TCKN 23456789012"
            ),
            retryable=True,
        )
        assert requeued.status == AIJobStatus.QUEUED
        assert requeued.lease_generation == 2
        assert requeued.error_code == "UPSTREAM_ERROR_502"
        assert requeued.error_detail_safe is not None
        assert "sk-proj-secret" not in requeued.error_detail_safe
        assert "C:\\secret" not in requeued.error_detail_safe
        assert "user@corp.example" not in requeued.error_detail_safe
        assert "23456789012" not in requeued.error_detail_safe
        assert requeued.next_retry_at == clock() + timedelta(seconds=6.0)

        clock.advance(seconds=6)
        sum_2 = svc.claim_next_job(worker_id="worker-sum-2", job_type=AIJobType.REQUEST_SUMMARY)
        assert sum_2 is not None
        assert sum_2.attempt_count == 2
        assert sum_2.lease_generation == 3

        # Attempt 2 fails with retryable=True -> attempt_count == max_attempts (2) -> FAILED
        final_failed = svc.fail_job(
            job_id=sum_2.id,
            worker_id="worker-sum-2",
            lease_generation=3,
            error_code="LLM_TIMEOUT",
            error_detail="Bearer secret_token_xyz_123456 failed TR330006100519786457841326",
            retryable=True,
        )
        assert final_failed.status == AIJobStatus.FAILED
        assert final_failed.completed_at == clock()
        assert final_failed.worker_lease_owner is None
        assert final_failed.error_detail_safe is not None
        assert "secret_token_xyz" not in final_failed.error_detail_safe
        assert "TR330006100519786457841326" not in final_failed.error_detail_safe

        # Non-retryable fail_job transitions directly to FAILED on first attempt
        clock.advance(seconds=1)
        non_retry_enq = svc.enqueue_job(
            emp_eng,
            AIJobEnqueueRequest(
                job_type=AIJobType.REQUEST_SUMMARY,
                request_id=req2,
                max_attempts=3,
            ),
        )
        nr_claimed = svc.claim_next_job(
            worker_id="worker-nr", job_type=AIJobType.REQUEST_SUMMARY
        )
        assert nr_claimed is not None and nr_claimed.id == non_retry_enq.job.id
        nr_failed = svc.fail_job(
            job_id=nr_claimed.id,
            worker_id="worker-nr",
            lease_generation=1,
            error_code="INVALID_PDF",
            error_detail="Corrupted PDF cannot be retried",
            retryable=False,
        )
        assert nr_failed.status == AIJobStatus.FAILED
        assert nr_failed.attempt_count == 1
        assert nr_failed.next_retry_at is None

        # Scenario 9: Hard deadline enforcement even with active heartbeats
        clock.advance(seconds=1)
        doc_enq_3 = svc.enqueue_job(
            emp_eng,
            AIJobEnqueueRequest(
                job_type=AIJobType.DOCUMENT_ANALYSIS,
                request_id=req2,
                document_id=doc2,
            ),
        )
        c3 = svc.claim_next_job(worker_id="worker-dl")
        assert c3 is not None
        # Extend lease repeatedly in valid intervals (< 20s TTL) up to 60s hard deadline
        clock.advance(seconds=15)
        hb1 = svc.heartbeat_job(job_id=c3.id, worker_id="worker-dl", lease_generation=1)
        assert hb1.lease_expires_at < hb1.deadline_at
        clock.advance(seconds=15)
        hb2 = svc.heartbeat_job(job_id=c3.id, worker_id="worker-dl", lease_generation=1)
        assert hb2.lease_expires_at < hb2.deadline_at
        clock.advance(seconds=15)  # elapsed=45s; next +20s capped to deadline (+60s)
        hb3 = svc.heartbeat_job(job_id=c3.id, worker_id="worker-dl", lease_generation=1)
        assert hb3.lease_expires_at == hb3.deadline_at

        # Cross the hard deadline (total 60s)
        clock.advance(seconds=15)
        with pytest.raises(ConflictError) as dl_hb_exc:
            svc.heartbeat_job(job_id=c3.id, worker_id="worker-dl", lease_generation=1)
        assert dl_hb_exc.value.error_code == "JOB_HARD_DEADLINE_EXCEEDED"

        reap_dl = svc.reap_expired_jobs(reaper_id="reaper-dl")
        assert reap_dl.timed_out_ids == [doc_enq_3.job.id]
        assert reap_dl.requeued_ids == []

        with sf() as db:
            dl_job = svc.get_job(db, emp_eng, job_id=doc_enq_3.job.id)
            assert dl_job.status == AIJobStatus.TIMED_OUT
            assert dl_job.worker_lease_owner is None
            assert dl_job.lease_generation == 2

            # Read scoping check: other employee in same dept blocked
            with pytest.raises(ForbiddenError):
                svc.get_job(db, other_eng, job_id=doc_enq_3.job.id)
            req_jobs = svc.list_request_jobs(db, mgr_eng, request_id=req2)
            assert [j.id for j in req_jobs] == [
                summary_enq.job.id,
                non_retry_enq.job.id,
                doc_enq_3.job.id,
            ]

            # PurchaseRequest remains untouched in ADIM 6.1
            req_row = db.execute(
                select(PurchaseRequest).where(PurchaseRequest.id == req_id)
            ).scalar_one()
            assert req_row.version == 1
            assert req_row.status == PurchaseRequestStatus.DRAFT.value

            # Audit log contains zero unredacted secrets & valid cryptographic chain
            all_logs = list(
                db.execute(select(AuditLog).order_by(AuditLog.sequence_no.asc()))
                .scalars()
                .all()
            )
            joined_payloads = "\n".join(log.payload_json for log in all_logs)
            for secret in (
                "sk-proj-secret1234567890abcdef",
                "secret_token_xyz_123456",
                "TR330006100519786457841326",
                "user@corp.example",
                "23456789012",
            ):
                assert secret not in joined_payloads

            verify = AuditService.verify_chain(db)
            assert verify.valid is True
            assert verify.first_broken_sequence is None
    finally:
        engine.dispose()


def test_cancellation_blocks_stale_workers_and_never_reclaims(tmp_path: Path) -> None:
    """Covers scenarios 7, 8, 15, 16 on both QUEUED and RUNNING cancelled jobs."""
    db_url = f"sqlite:///{(tmp_path / 'ai_job_cancel.db').as_posix()}"
    run_alembic_upgrade(db_url)
    settings = _test_settings(db_url)
    engine = create_db_engine(db_url, busy_timeout_ms=settings.SQLITE_BUSY_TIMEOUT_MS)
    sf = create_session_factory(engine)
    clock = _MutableClock(datetime(2026, 6, 1, 11, 0, 0, tzinfo=UTC))
    svc = AIJobQueueService(settings=settings, engine=engine, clock=clock)

    try:
        world = _seed_queue_world(engine)
        actors: dict[str, CurrentUser] = world["actors"]
        emp_eng = actors["emp_eng"]
        other_eng = actors["other_eng"]
        admin = actors["admin"]
        req1, req2 = world["request_ids"][0], world["request_ids"][1]

        # Cancel a QUEUED job directly
        queued_job = svc.enqueue_job(
            emp_eng,
            AIJobEnqueueRequest(
                job_type=AIJobType.REQUEST_SUMMARY,
                request_id=req1,
            ),
        ).job

        with pytest.raises(ForbiddenError):
            svc.cancel_job(admin, job_id=queued_job.id, reason="admin not allowed")
        with pytest.raises(ForbiddenError):
            svc.cancel_job(other_eng, job_id=queued_job.id, reason="idor attempt")

        cancelled_queued = svc.cancel_job(
            emp_eng,
            job_id=queued_job.id,
            reason="Cancelled by owner alice@corp.example using Bearer secret_tok_987654",
            client_ip="127.0.0.1",
        )
        assert cancelled_queued.status == AIJobStatus.CANCELLED
        assert cancelled_queued.cancel_requested is True
        assert cancelled_queued.lease_generation == 1
        assert cancelled_queued.worker_lease_owner is None
        assert cancelled_queued.error_detail_safe is not None
        assert "alice@corp.example" not in cancelled_queued.error_detail_safe
        assert "secret_tok_987654" not in cancelled_queued.error_detail_safe

        # Cancelled queued job can never be claimed
        assert svc.claim_next_job(worker_id="worker-c1") is None

        # Cancel a RUNNING job and verify stale worker is completely fenced
        svc.enqueue_job(
            emp_eng,
            AIJobEnqueueRequest(
                job_type=AIJobType.DOCUMENT_ANALYSIS,
                request_id=req2,
                document_id=world["doc_ids"][1],
            ),
        )
        claimed = svc.claim_next_job(worker_id="worker-c2")
        assert claimed is not None
        assert claimed.lease_generation == 1

        cancelled_running = svc.cancel_job(
            actors["proc"],
            job_id=claimed.id,
            reason="Procurement superseded request",
        )
        assert cancelled_running.status == AIJobStatus.CANCELLED
        assert cancelled_running.cancel_requested is True
        assert cancelled_running.lease_generation == 2
        assert cancelled_running.worker_lease_owner is None
        assert cancelled_running.lease_expires_at is None

        # Old worker tries every write method -> all rejected cleanly with JOB_FENCING_CANCELLED
        with pytest.raises(ConflictError) as hb_exc:
            svc.heartbeat_job(
                job_id=claimed.id,
                worker_id="worker-c2",
                lease_generation=1,
            )
        assert hb_exc.value.error_code == "JOB_FENCING_CANCELLED"

        with pytest.raises(ConflictError) as adv_exc:
            svc.advance_job_stage(
                job_id=claimed.id,
                worker_id="worker-c2",
                lease_generation=1,
                target_status=AIJobStatus.RUNNING_AI,
            )
        assert adv_exc.value.error_code == "JOB_FENCING_CANCELLED"

        with pytest.raises(ConflictError) as comp_exc:
            svc.complete_job(
                job_id=claimed.id,
                worker_id="worker-c2",
                lease_generation=1,
            )
        assert comp_exc.value.error_code == "JOB_FENCING_CANCELLED"

        with pytest.raises(ConflictError) as fail_exc:
            svc.fail_job(
                job_id=claimed.id,
                worker_id="worker-c2",
                lease_generation=1,
                error_code="ERR",
                retryable=True,
            )
        assert fail_exc.value.error_code == "JOB_FENCING_CANCELLED"

        # Worker claim still skips cancelled job; reaper leaves cancelled job alone
        assert svc.claim_next_job(worker_id="worker-c3") is None
        clock.advance(seconds=120)
        assert svc.reap_expired_jobs(reaper_id="reaper-cancel").scanned_count == 0

        with sf() as db:
            final_row = db.execute(
                select(AIAnalysisJob).where(AIAnalysisJob.id == claimed.id)
            ).scalar_one()
            assert final_row.status == AIJobStatus.CANCELLED.value
            assert final_row.lease_generation == 2
            assert AuditService.verify_chain(db).valid is True
    finally:
        engine.dispose()


def test_concurrent_two_worker_claim_race_and_concurrent_reaper_and_cancel_race(
    tmp_path: Path,
) -> None:
    """Covers scenarios 2, 11, 12, 16, 17 under multi-threaded SQLite contention."""
    db_url = f"sqlite:///{(tmp_path / 'ai_job_concurrency.db').as_posix()}"
    run_alembic_upgrade(db_url)
    settings = _test_settings(db_url, max_attempts=2)
    engine = create_db_engine(db_url, busy_timeout_ms=settings.SQLITE_BUSY_TIMEOUT_MS)
    clock = _MutableClock(datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC))
    svc = AIJobQueueService(settings=settings, engine=engine, clock=clock)

    try:
        world = _seed_queue_world(engine)
        emp_eng = world["actors"]["emp_eng"]
        req_ids: list[uuid.UUID] = world["request_ids"]
        doc_ids: list[uuid.UUID] = world["doc_ids"]

        # Scenario 2: Two workers race to claim a single QUEUED job behind a Barrier(2)
        single_job = svc.enqueue_job(
            emp_eng,
            AIJobEnqueueRequest(
                job_type=AIJobType.DOCUMENT_ANALYSIS,
                request_id=req_ids[0],
                document_id=doc_ids[0],
            ),
        ).job

        claim_barrier = threading.Barrier(2)

        def _race_claim(worker_name: str) -> str | None:
            claim_barrier.wait(timeout=10)
            res = svc.claim_next_job(worker_id=worker_name)
            return res.worker_lease_owner if res is not None else None

        with ThreadPoolExecutor(max_workers=2) as pool:
            winners = list(pool.map(_race_claim, ["race-worker-1", "race-worker-2"]))

        assert winners.count(None) == 1
        winner = next(w for w in winners if w is not None)
        assert winner in {"race-worker-1", "race-worker-2"}

        # Scenario 17: Concurrent heartbeat vs cancel race produces single consistent final state
        hb_cancel_barrier = threading.Barrier(2)

        def _hb_task() -> str:
            hb_cancel_barrier.wait(timeout=10)
            try:
                svc.heartbeat_job(
                    job_id=single_job.id,
                    worker_id=winner,
                    lease_generation=1,
                )
                return "HEARTBEAT_OK"
            except ConflictError as exc:
                return f"HEARTBEAT_ERR:{exc.error_code}"

        def _cancel_task() -> str:
            hb_cancel_barrier.wait(timeout=10)
            res = svc.cancel_job(emp_eng, job_id=single_job.id, reason="Race cancel")
            return res.status.value

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_hb = pool.submit(_hb_task)
            f_cancel = pool.submit(_cancel_task)
            hb_out = f_hb.result(timeout=10)
            cancel_out = f_cancel.result(timeout=10)

        assert cancel_out == AIJobStatus.CANCELLED.value
        assert hb_out in {"HEARTBEAT_OK", "HEARTBEAT_ERR:JOB_FENCING_CANCELLED"}
        # Subsequent heartbeat from old worker MUST fail unconditionally
        with pytest.raises(ConflictError) as post_race_exc:
            svc.heartbeat_job(job_id=single_job.id, worker_id=winner, lease_generation=1)
        assert post_race_exc.value.error_code == "JOB_FENCING_CANCELLED"
    finally:
        engine.dispose()

    # Scenario 11 & 12: Mixed-batch concurrent reaper test (2 threads behind Barrier(2))
    db_url_reap = f"sqlite:///{(tmp_path / 'ai_job_reap_race.db').as_posix()}"
    run_alembic_upgrade(db_url_reap)
    settings_reap = _test_settings(db_url_reap, max_attempts=2)
    eng_reap = create_db_engine(db_url_reap, busy_timeout_ms=settings_reap.SQLITE_BUSY_TIMEOUT_MS)
    sf_reap = create_session_factory(eng_reap)
    clk_reap = _MutableClock(datetime(2026, 6, 1, 14, 0, 0, tzinfo=UTC))
    svc_reap = AIJobQueueService(settings=settings_reap, engine=eng_reap, clock=clk_reap)

    try:
        w2 = _seed_queue_world(eng_reap)
        emp = w2["actors"]["emp_eng"]
        rids: list[uuid.UUID] = w2["request_ids"]
        dids: list[uuid.UUID] = w2["doc_ids"]

        # 1) Deadline job: claimed at T+0 (deadline T+60, heartbeated so lease T+60)
        j_dl = svc_reap.enqueue_job(
            emp,
            AIJobEnqueueRequest(
                job_type=AIJobType.DOCUMENT_ANALYSIS,
                request_id=rids[0],
                document_id=dids[0],
            ),
        ).job
        svc_reap.claim_next_job(worker_id="w1")

        # 2) Max-attempts job: retry 1 failed at T+0 -> claimed attempt 2 at T+45
        j_max = svc_reap.enqueue_job(
            emp,
            AIJobEnqueueRequest(
                job_type=AIJobType.DOCUMENT_ANALYSIS,
                request_id=rids[1],
                document_id=dids[1],
            ),
        ).job
        svc_reap.claim_next_job(worker_id="w2")
        svc_reap.fail_job(
            job_id=j_max.id,
            worker_id="w2",
            lease_generation=1,
            error_code="NET_ERR",
            retryable=True,
        )

        # Keep j_dl alive while advancing to T+45
        for step in (15, 15, 15):
            clk_reap.advance(seconds=step)
            svc_reap.heartbeat_job(job_id=j_dl.id, worker_id="w1", lease_generation=1)

        # Claim j_max for attempt 2/2 at T+45 (lease=T+65, deadline=T+105)
        c_max2 = svc_reap.claim_next_job(worker_id="w2")
        assert c_max2 is not None and c_max2.id == j_max.id and c_max2.attempt_count == 2

        # 3) Fresh requeueable job claimed at T+45 (attempt 1/2, lease=T+65, deadline=T+105)
        j_req = svc_reap.enqueue_job(
            emp,
            AIJobEnqueueRequest(
                job_type=AIJobType.DOCUMENT_ANALYSIS,
                request_id=rids[2],
                document_id=dids[2],
            ),
        ).job
        c_req = svc_reap.claim_next_job(worker_id="w3")
        assert c_req is not None and c_req.id == j_req.id and c_req.attempt_count == 1

        # Advance to T+66:
        # - j_dl deadline T+60 <= T+66 -> TIMED_OUT
        # - j_max lease T+65 < T+66 (deadline T+105, attempt 2/2) -> FAILED
        # - j_req lease T+65 < T+66 (deadline T+105, attempt 1/2) -> QUEUED
        clk_reap.advance(seconds=21)

        reap_barrier = threading.Barrier(2)

        def _race_reap(reaper_name: str) -> Any:
            reap_barrier.wait(timeout=10)
            return svc_reap.reap_expired_jobs(reaper_id=reaper_name, batch_size=20)

        with ThreadPoolExecutor(max_workers=2) as pool:
            summaries = list(pool.map(_race_reap, ["reaper-alpha", "reaper-beta"]))

        all_requeued = [jid for s in summaries for jid in s.requeued_ids]
        all_failed = [jid for s in summaries for jid in s.failed_ids]
        all_timed_out = [jid for s in summaries for jid in s.timed_out_ids]

        assert all_requeued == [j_req.id]
        assert all_failed == [j_max.id]
        assert all_timed_out == [j_dl.id]
        assert sum(s.scanned_count for s in summaries) == 3

        with sf_reap() as db:
            assert svc_reap.get_job(db, emp, job_id=j_req.id).status == AIJobStatus.QUEUED
            assert svc_reap.get_job(db, emp, job_id=j_max.id).status == AIJobStatus.FAILED
            assert svc_reap.get_job(db, emp, job_id=j_dl.id).status == AIJobStatus.TIMED_OUT
            assert AuditService.verify_chain(db).valid is True
    finally:
        eng_reap.dispose()


def test_not_found_edges_and_read_scope(tmp_path: Path) -> None:
    db_url = f"sqlite:///{(tmp_path / 'ai_job_edges.db').as_posix()}"
    run_alembic_upgrade(db_url)
    settings = _test_settings(db_url)
    engine = create_db_engine(db_url, busy_timeout_ms=settings.SQLITE_BUSY_TIMEOUT_MS)
    sf = create_session_factory(engine)
    svc = AIJobQueueService(settings=settings, engine=engine)

    try:
        world = _seed_queue_world(engine)
        emp = world["actors"]["emp_eng"]
        missing_id = uuid.uuid4()

        with pytest.raises(NotFoundError) as req_missing:
            svc.enqueue_job(
                emp,
                AIJobEnqueueRequest(
                    job_type=AIJobType.REQUEST_SUMMARY,
                    request_id=missing_id,
                ),
            )
        assert req_missing.value.error_code == "REQUEST_NOT_FOUND"

        with pytest.raises(NotFoundError) as doc_missing:
            svc.enqueue_job(
                emp,
                AIJobEnqueueRequest(
                    job_type=AIJobType.DOCUMENT_ANALYSIS,
                    request_id=world["request_ids"][0],
                    document_id=missing_id,
                ),
            )
        assert doc_missing.value.error_code == "DOCUMENT_NOT_FOUND"

        with pytest.raises(NotFoundError) as eval_missing:
            svc.enqueue_job(
                emp,
                AIJobEnqueueRequest(
                    job_type=AIJobType.REQUEST_SUMMARY,
                    request_id=world["request_ids"][0],
                    rule_evaluation_id_at_enqueue=missing_id,
                ),
            )
        assert eval_missing.value.error_code == "EVALUATION_NOT_FOUND"

        for fn in (
            lambda: svc.heartbeat_job(job_id=missing_id, worker_id="w1", lease_generation=1),
            lambda: svc.advance_job_stage(
                job_id=missing_id,
                worker_id="w1",
                lease_generation=1,
                target_status=AIJobStatus.VALIDATING,
            ),
            lambda: svc.complete_job(job_id=missing_id, worker_id="w1", lease_generation=1),
            lambda: svc.fail_job(
                job_id=missing_id,
                worker_id="w1",
                lease_generation=1,
                error_code="ERR",
            ),
            lambda: svc.cancel_job(emp, job_id=missing_id),
        ):
            with pytest.raises(NotFoundError) as nf_exc:
                fn()
            assert nf_exc.value.error_code == "AI_JOB_NOT_FOUND"

        with sf() as db:
            with pytest.raises(NotFoundError):
                svc.get_job(db, emp, job_id=missing_id)
            with pytest.raises(NotFoundError):
                svc.list_request_jobs(db, emp, request_id=missing_id)
    finally:
        engine.dispose()
