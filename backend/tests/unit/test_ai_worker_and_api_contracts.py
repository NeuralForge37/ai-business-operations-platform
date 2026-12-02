"""Unit tests for redacted AI API schemas and controlled worker runner behavior."""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app.core.config import Settings
from app.core.exceptions import ConflictError
from app.models.ai import AIJobStatus, AIJobType
from app.schemas.ai_jobs import (
    AIJobEnqueuePublicResponse,
    AIJobEnqueueResult,
    AIJobPublicRead,
    AIJobRead,
    AIJobReapSummary,
)
from app.services.ai_analysis_service import WorkerExecutionResult
from app.worker import AIWorkerRunner, parse_worker_args, run_worker_cli
from pydantic import SecretStr


def _sample_internal_job_read() -> AIJobRead:
    now = datetime(2026, 8, 1, 12, 0, 0, tzinfo=UTC)
    return AIJobRead(
        id=uuid.uuid4(),
        job_type=AIJobType.DOCUMENT_ANALYSIS,
        request_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_sha256="a" * 64,
        document_metadata_version=1,
        request_version_at_enqueue=2,
        documents_digest_at_enqueue="b" * 64,
        rule_evaluation_id_at_enqueue=None,
        analyses_digest_at_enqueue="c" * 64,
        status=AIJobStatus.RUNNING_AI,
        provider_name="mock",
        model_name="mock-deterministic-v1",
        prompt_version="v1",
        attempt_count=1,
        max_attempts=3,
        next_retry_at=None,
        idempotency_key="secret-idem-key",
        payload_hash="d" * 64,
        cancel_requested=False,
        error_code=None,
        error_detail_safe=None,
        requested_by=uuid.uuid4(),
        worker_lease_owner="internal-worker-host-pid-999",
        lease_generation=4,
        lease_expires_at=now + timedelta(seconds=20),
        deadline_at=now + timedelta(seconds=60),
        started_at=now,
        completed_at=None,
        created_at=now,
        updated_at=now,
    )


def test_ai_job_public_read_strips_internal_worker_and_hash_fields() -> None:
    internal = _sample_internal_job_read()
    pub = AIJobPublicRead.from_job_read(internal)
    dumped = pub.model_dump()

    for forbidden_key in (
        "worker_lease_owner",
        "payload_hash",
        "documents_digest_at_enqueue",
        "analyses_digest_at_enqueue",
        "lease_expires_at",
        "deadline_at",
        "lease_generation",
        "document_sha256",
        "document_metadata_version",
        "idempotency_key",
    ):
        assert forbidden_key not in dumped

    assert dumped["id"] == internal.id
    assert dumped["status"] == AIJobStatus.RUNNING_AI
    assert dumped["attempt_count"] == 1

    envelope = AIJobEnqueuePublicResponse.from_enqueue_result(
        AIJobEnqueueResult(job=internal, created=True, deduplicated_by="NONE")
    )
    assert envelope.created is True
    assert "worker_lease_owner" not in envelope.job.model_dump()


def test_worker_cli_argument_validation_and_disabled_provider_exit() -> None:
    args = parse_worker_args(
        [
            "--worker-id",
            "win_box:1",
            "--once",
            "--job-type",
            "DOCUMENT_ANALYSIS",
            "--poll-interval",
            "0.25",
            "--reap-interval",
            "2.5",
        ]
    )
    assert args.worker_id == "win_box:1"
    assert args.once is True
    assert args.job_type == "DOCUMENT_ANALYSIS"

    with pytest.raises(SystemExit):
        parse_worker_args(["--max-jobs", "0"])
    with pytest.raises(SystemExit):
        parse_worker_args(["--poll-interval", "0.01"])

    disabled_settings = Settings(
        APP_ENV="test",
        DATABASE_URL="sqlite:///./unused_disabled_worker.db",
        JWT_SECRET_KEY=SecretStr("K9!mP4#xQ8@zL2$vN7^wR5&tY1*bC6(fD3)hJ0+s"),
        AI_PROVIDER="disabled",
        OCR_BACKEND="disabled",
    )
    exit_code = run_worker_cli(["--once", "--worker-id", "w-disabled"], settings=disabled_settings)
    assert exit_code == 0


def test_worker_graceful_shutdown_completes_active_job_and_stops_claiming() -> None:
    settings = Settings(
        APP_ENV="test",
        DATABASE_URL="sqlite:///./unused_graceful_worker.db",
        JWT_SECRET_KEY=SecretStr("K9!mP4#xQ8@zL2$vN7^wR5&tY1*bC6(fD3)hJ0+s"),
        AI_PROVIDER="mock",
        OCR_BACKEND="disabled",
    )
    claim_calls = {"count": 0}
    runner_holder: dict[str, AIWorkerRunner] = {}
    job1 = _sample_internal_job_read()

    class _StubQueue:
        def claim_next_job(
            self, *, worker_id: str, job_type: AIJobType | None = None
        ) -> AIJobRead | None:
            _ = (worker_id, job_type)
            claim_calls["count"] += 1
            if claim_calls["count"] == 1:
                return job1
            return _sample_internal_job_read()  # pragma: no cover

        def heartbeat_job(self, **_kwargs: Any) -> None:
            return None  # pragma: no cover

    class _StubService:
        job_queue = _StubQueue()

        def reap_expired_jobs(self, *, reaper_id: str, batch_size: int = 20) -> AIJobReapSummary:
            _ = batch_size
            return AIJobReapSummary(
                reaper_id=reaper_id,
                scanned_count=0,
                requeued_ids=[],
                failed_ids=[],
                timed_out_ids=[],
            )

        def execute_claimed_job(
            self,
            *,
            job: AIJobRead,
            worker_id: str,
            cancel_event: Any = None,
        ) -> WorkerExecutionResult:
            _ = worker_id
            assert cancel_event is not None and not cancel_event.is_set()
            runner_holder["runner"].request_shutdown(force=False)
            assert not cancel_event.is_set()
            return WorkerExecutionResult(
                job=job.model_copy(update={"status": AIJobStatus.COMPLETED}),
                outcome="COMPLETED",
            )

    runner = AIWorkerRunner(
        settings=settings,
        analysis_service=_StubService(),  # type: ignore[arg-type]
        worker_id="graceful-worker-1",
        poll_interval_sec=0.05,
        reap_interval_sec=1.0,
    )
    runner_holder["runner"] = runner
    stats = runner.run_forever()

    assert stats.stop_reason == "SHUTDOWN_SIGNAL"
    assert stats.processed_jobs == 1
    assert stats.completed_jobs == 1
    assert claim_calls["count"] == 1


def test_worker_heartbeat_thread_renews_lease_and_stops_cleanly_on_fencing() -> None:
    settings = Settings(
        APP_ENV="test",
        DATABASE_URL="sqlite:///./unused_hb_worker.db",
        JWT_SECRET_KEY=SecretStr("K9!mP4#xQ8@zL2$vN7^wR5&tY1*bC6(fD3)hJ0+s"),
        AI_PROVIDER="mock",
        OCR_BACKEND="disabled",
    )
    job = _sample_internal_job_read()
    hb_calls: list[tuple[uuid.UUID, str, int]] = []

    class _HBQueue:
        def claim_next_job(
            self, *, worker_id: str, job_type: AIJobType | None = None
        ) -> AIJobRead | None:
            _ = (worker_id, job_type)
            return job

        def heartbeat_job(
            self, *, job_id: uuid.UUID, worker_id: str, lease_generation: int
        ) -> None:
            hb_calls.append((job_id, worker_id, lease_generation))
            if len(hb_calls) >= 2:
                raise ConflictError("Lease lost.", error_code="JOB_FENCING_STALE_GENERATION")

    class _HBService:
        job_queue = _HBQueue()

        def reap_expired_jobs(self, *, reaper_id: str, batch_size: int = 20) -> AIJobReapSummary:
            _ = (reaper_id, batch_size)
            return AIJobReapSummary(
                reaper_id="r",
                scanned_count=0,
                requeued_ids=[],
                failed_ids=[],
                timed_out_ids=[],
            )

        def execute_claimed_job(
            self, *, job: AIJobRead, worker_id: str, cancel_event: Any = None
        ) -> WorkerExecutionResult:
            _ = (worker_id, cancel_event)
            time.sleep(0.18)
            return WorkerExecutionResult(
                job=job.model_copy(update={"status": AIJobStatus.COMPLETED}),
                outcome="COMPLETED",
            )

    runner = AIWorkerRunner(
        settings=settings,
        analysis_service=_HBService(),  # type: ignore[arg-type]
        worker_id="hb-worker-1",
        heartbeat_interval_sec=0.04,
    )
    res = runner.run_once(run_reaper=False)
    assert res is not None
    assert res.outcome == "COMPLETED"
    assert len(hb_calls) == 2
    assert all(c[1] == "hb-worker-1" and c[2] == job.lease_generation for c in hb_calls)
