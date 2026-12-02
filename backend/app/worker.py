"""Controlled standalone AI worker runner and Windows-compatible CLI entry point."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import Engine

from app.ai.document_processor import DocumentProcessor
from app.ai.exceptions import sanitize_processing_error_message
from app.ai.providers import build_ai_provider
from app.core.config import Settings, get_settings
from app.core.database import create_db_engine
from app.core.exceptions import ConflictError, NotFoundError
from app.core.logging import configure_logging
from app.core.storage import LocalIsolatedStorage
from app.core.types import utc_now
from app.models.ai import AIJobType
from app.services.ai_analysis_service import AIAnalysisService, WorkerExecutionResult
from app.services.ai_job_queue import AIJobQueueService, normalize_worker_id
from app.services.ai_result_publisher import AIResultPublisherService

logger = logging.getLogger("app.worker")

WorkerStopReason = Literal[
    "ONCE_COMPLETED",
    "ONCE_EMPTY",
    "MAX_JOBS_REACHED",
    "SHUTDOWN_SIGNAL",
    "AI_PROVIDER_DISABLED",
]


@dataclass(frozen=True)
class WorkerRunStats:
    """Execution summary returned when the worker loop halts cleanly."""

    worker_id: str
    processed_jobs: int = 0
    completed_jobs: int = 0
    stale_jobs: int = 0
    requeued_jobs: int = 0
    failed_jobs: int = 0
    fenced_jobs: int = 0
    reap_passes: int = 0
    reaped_jobs: int = 0
    errors: int = 0
    stop_reason: WorkerStopReason = "SHUTDOWN_SIGNAL"


class AIWorkerRunner:
    """Single-worker polling runner wrapping AIAnalysisService, heartbeats, and reaper."""

    def __init__(
        self,
        *,
        settings: Settings,
        analysis_service: AIAnalysisService,
        worker_id: str,
        poll_interval_sec: float = 1.0,
        reap_interval_sec: float | None = None,
        heartbeat_interval_sec: float | None = None,
        job_type: AIJobType | None = None,
        clock: Callable[[], datetime] = utc_now,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        if not (0.05 <= poll_interval_sec <= 60.0):
            raise ValueError("poll_interval_sec must be between 0.05 and 60.0 seconds.")
        eff_reap = (
            settings.AI_WORKER_HEARTBEAT_INTERVAL_SEC
            if reap_interval_sec is None
            else reap_interval_sec
        )
        if not (0.05 <= eff_reap <= 300.0):
            raise ValueError("reap_interval_sec must be between 0.05 and 300.0 seconds.")
        eff_hb = (
            settings.AI_WORKER_HEARTBEAT_INTERVAL_SEC
            if heartbeat_interval_sec is None
            else heartbeat_interval_sec
        )
        if not (0.02 <= eff_hb <= settings.AI_WORKER_LEASE_TTL_SEC):
            raise ValueError(
                "heartbeat_interval_sec must be between 0.02 and AI_WORKER_LEASE_TTL_SEC."
            )

        self.settings = settings
        self.analysis_service = analysis_service
        self.worker_id = normalize_worker_id(worker_id, field_name="worker_id")
        self.poll_interval_sec = poll_interval_sec
        self.reap_interval_sec = eff_reap
        self.heartbeat_interval_sec = eff_hb
        self.job_type = job_type
        self._clock = clock
        self._monotonic = monotonic_fn
        self._stop_event = threading.Event()
        self._active_cancel_event = threading.Event()

    @property
    def shutdown_requested(self) -> bool:
        return self._stop_event.is_set()

    def request_shutdown(self, *, force: bool = False) -> None:
        """Stop claiming further jobs; optionally interrupt in-flight OCR/PDF subprocesses."""
        self._stop_event.set()
        if force:
            self._active_cancel_event.set()

    def _heartbeat_loop(
        self,
        *,
        job_id: uuid.UUID,
        lease_generation: int,
        hb_stop: threading.Event,
    ) -> None:
        while not hb_stop.wait(timeout=self.heartbeat_interval_sec):
            try:
                self.analysis_service.job_queue.heartbeat_job(
                    job_id=job_id,
                    worker_id=self.worker_id,
                    lease_generation=lease_generation,
                )
            except (ConflictError, NotFoundError):
                break
            except Exception as exc:  # pragma: no cover
                logger.warning(
                    "Worker heartbeat failed",
                    extra={
                        "extra_data": {
                            "worker_id": self.worker_id,
                            "job_id": str(job_id),
                            "detail": sanitize_processing_error_message(str(exc)),
                        }
                    },
                )

    def run_once(self, *, run_reaper: bool = True) -> WorkerExecutionResult | None:
        """Optionally reap expired leases, then claim and execute at most one queued job."""
        if self.settings.AI_PROVIDER == "disabled" or self._stop_event.is_set():
            return None

        if run_reaper:
            self.analysis_service.reap_expired_jobs(reaper_id=f"{self.worker_id}-reaper")

        claimed = self.analysis_service.job_queue.claim_next_job(
            worker_id=self.worker_id,
            job_type=self.job_type,
        )
        if claimed is None:
            return None

        hb_stop = threading.Event()
        hb_thread = threading.Thread(
            target=self._heartbeat_loop,
            kwargs={
                "job_id": claimed.id,
                "lease_generation": claimed.lease_generation,
                "hb_stop": hb_stop,
            },
            name=f"ai-hb-{claimed.id}",
            daemon=True,
        )
        hb_thread.start()
        try:
            return self.analysis_service.execute_claimed_job(
                job=claimed,
                worker_id=self.worker_id,
                cancel_event=self._active_cancel_event,
            )
        finally:
            hb_stop.set()
            hb_thread.join(timeout=2.0)

    def run_forever(self, *, max_jobs: int | None = None) -> WorkerRunStats:
        """Poll for AI jobs until graceful shutdown or optional `max_jobs` cap."""
        if max_jobs is not None and max_jobs < 1:
            raise ValueError("max_jobs must be >= 1 when provided.")

        if self.settings.AI_PROVIDER == "disabled":
            logger.info(
                "AI worker exiting cleanly because AI_PROVIDER=disabled",
                extra={"extra_data": {"worker_id": self.worker_id}},
            )
            return WorkerRunStats(
                worker_id=self.worker_id,
                stop_reason="AI_PROVIDER_DISABLED",
            )

        counts: dict[str, int] = {
            "processed_jobs": 0,
            "completed_jobs": 0,
            "stale_jobs": 0,
            "requeued_jobs": 0,
            "failed_jobs": 0,
            "fenced_jobs": 0,
            "reap_passes": 0,
            "reaped_jobs": 0,
            "errors": 0,
        }
        outcome_key = {
            "COMPLETED": "completed_jobs",
            "STALE": "stale_jobs",
            "REQUEUED": "requeued_jobs",
            "FAILED": "failed_jobs",
            "FENCED": "fenced_jobs",
        }
        last_reap_mono = self._monotonic() - self.reap_interval_sec
        stop_reason: WorkerStopReason = "SHUTDOWN_SIGNAL"

        while not self._stop_event.is_set():
            now_mono = self._monotonic()
            if now_mono - last_reap_mono >= self.reap_interval_sec:
                try:
                    summary = self.analysis_service.reap_expired_jobs(
                        reaper_id=f"{self.worker_id}-reaper"
                    )
                    counts["reap_passes"] += 1
                    counts["reaped_jobs"] += (
                        len(summary.requeued_ids)
                        + len(summary.failed_ids)
                        + len(summary.timed_out_ids)
                    )
                    last_reap_mono = self._monotonic()
                except Exception as exc:  # pragma: no cover
                    counts["errors"] += 1
                    logger.warning(
                        "Worker reaper pass failed",
                        extra={
                            "extra_data": {
                                "worker_id": self.worker_id,
                                "detail": sanitize_processing_error_message(str(exc)),
                            }
                        },
                    )

            try:
                result = self.run_once(run_reaper=False)
            except Exception as exc:  # pragma: no cover
                counts["errors"] += 1
                logger.exception(
                    "Worker execution iteration failed",
                    extra={
                        "extra_data": {
                            "worker_id": self.worker_id,
                            "detail": sanitize_processing_error_message(str(exc)),
                        }
                    },
                )
                self._stop_event.wait(timeout=self.poll_interval_sec)
                continue

            if result is not None:
                counts["processed_jobs"] += 1
                counts[outcome_key[result.outcome]] += 1
                if max_jobs is not None and counts["processed_jobs"] >= max_jobs:
                    stop_reason = "MAX_JOBS_REACHED"
                    break
                continue

            if max_jobs is not None and counts["processed_jobs"] >= max_jobs:  # pragma: no cover
                stop_reason = "MAX_JOBS_REACHED"
                break
            self._stop_event.wait(timeout=self.poll_interval_sec)

        return WorkerRunStats(worker_id=self.worker_id, stop_reason=stop_reason, **counts)


def build_worker_dependencies(settings: Settings) -> tuple[Engine, AIAnalysisService]:
    """Instantiate isolated storage, queue, publisher, OCR processor, AI provider & service."""
    engine = create_db_engine(
        settings.DATABASE_URL,
        busy_timeout_ms=settings.SQLITE_BUSY_TIMEOUT_MS,
    )
    storage = LocalIsolatedStorage(settings.UPLOAD_STORAGE_DIR)
    job_queue = AIJobQueueService(settings=settings, engine=engine)
    result_publisher = AIResultPublisherService(settings=settings, engine=engine)
    document_processor = DocumentProcessor(settings=settings, storage=storage)
    ai_provider = build_ai_provider(settings)
    service = AIAnalysisService(
        settings=settings,
        engine=engine,
        job_queue=job_queue,
        result_publisher=result_publisher,
        document_processor=document_processor,
        ai_provider=ai_provider,
    )
    return engine, service


def install_worker_signal_handlers(runner: AIWorkerRunner) -> Callable[[], None]:
    """Register SIGINT/SIGTERM/SIGBREAK graceful shutdown handlers on the main thread."""
    if threading.current_thread() is not threading.main_thread():
        return lambda: None

    signals_to_hook: list[signal.Signals] = [signal.SIGINT, signal.SIGTERM]
    sigbreak = getattr(signal, "SIGBREAK", None)
    if isinstance(sigbreak, signal.Signals):
        signals_to_hook.append(sigbreak)

    previous: dict[signal.Signals, Any] = {}

    def _handle(signum: int, _frame: Any) -> None:
        force = runner.shutdown_requested
        logger.info(
            "AI worker shutdown signal received",
            extra={
                "extra_data": {
                    "worker_id": runner.worker_id,
                    "signal": signum,
                    "force": force,
                }
            },
        )
        runner.request_shutdown(force=force)

    for sig in signals_to_hook:
        previous[sig] = signal.getsignal(sig)
        signal.signal(sig, _handle)

    def _restore() -> None:
        for sig, prev in previous.items():
            signal.signal(sig, prev)

    return _restore


def parse_worker_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for the standalone AI worker."""
    parser = argparse.ArgumentParser(
        prog="python -m app.worker",
        description="Run the Phase 5 advisory AI analysis worker safely.",
    )
    parser.add_argument(
        "--worker-id",
        default=f"worker-{os.getpid()}",
        help="Stable worker lease identifier (alphanumeric, '.', '_', '-', ':').",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run reaper once, process at most one queued job, and exit cleanly.",
    )
    parser.add_argument(
        "--max-jobs",
        type=int,
        default=None,
        help="Optional cap on processed jobs before clean shutdown (must be >= 1).",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=1.0,
        help="Idle poll sleep in seconds (0.05..60.0).",
    )
    parser.add_argument(
        "--reap-interval",
        type=float,
        default=None,
        help="Expired lease reaper interval in seconds (0.05..300.0).",
    )
    parser.add_argument(
        "--job-type",
        choices=[t.value for t in AIJobType],
        default=None,
        help="Optional job_type filter.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.max_jobs is not None and args.max_jobs < 1:
        parser.error("--max-jobs must be >= 1.")
    if not (0.05 <= args.poll_interval <= 60.0):
        parser.error("--poll-interval must be between 0.05 and 60.0.")
    if args.reap_interval is not None and not (0.05 <= args.reap_interval <= 300.0):
        parser.error("--reap-interval must be between 0.05 and 300.0.")
    normalize_worker_id(str(args.worker_id), field_name="worker_id")
    return args


def run_worker_cli(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
) -> int:
    """CLI entry point returning process exit code (0 on clean shutdown or disabled AI)."""
    args = parse_worker_args(argv)
    cfg = settings or get_settings()
    configure_logging(cfg.LOG_LEVEL)

    if cfg.AI_PROVIDER == "disabled":
        logger.info(
            "AI worker not started because AI_PROVIDER=disabled",
            extra={"extra_data": {"worker_id": args.worker_id}},
        )
        return 0

    job_type = AIJobType(args.job_type) if args.job_type is not None else None
    engine, service = build_worker_dependencies(cfg)
    runner = AIWorkerRunner(
        settings=cfg,
        analysis_service=service,
        worker_id=str(args.worker_id),
        poll_interval_sec=float(args.poll_interval),
        reap_interval_sec=float(args.reap_interval) if args.reap_interval is not None else None,
        job_type=job_type,
    )
    restore_signals = install_worker_signal_handlers(runner)
    try:
        if args.once:
            res = runner.run_once(run_reaper=True)
            logger.info(
                "AI worker --once finished",
                extra={
                    "extra_data": {
                        "worker_id": runner.worker_id,
                        "outcome": res.outcome if res is not None else "EMPTY",
                    }
                },
            )
            return 0

        stats = runner.run_forever(max_jobs=args.max_jobs)
        logger.info(
            "AI worker stopped cleanly",
            extra={
                "extra_data": {
                    "worker_id": stats.worker_id,
                    "processed_jobs": stats.processed_jobs,
                    "completed_jobs": stats.completed_jobs,
                    "stop_reason": stats.stop_reason,
                }
            },
        )
        return 0
    finally:
        restore_signals()
        engine.dispose()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(run_worker_cli())
