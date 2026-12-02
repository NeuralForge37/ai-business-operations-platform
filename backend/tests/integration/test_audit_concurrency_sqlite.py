"""Separate SQLite audit concurrency tests: in-process 20+ writers vs cross-process lock/retry."""

from __future__ import annotations

import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from alembic import command
from alembic.config import Config
from app.core.database import create_db_engine, create_session_factory, run_locked_write_transaction
from app.models.audit import AuditActorType, AuditEventCategory, AuditLog
from app.services.audit_service import AuditService
from sqlalchemy import select


def _setup_file_db(tmp_path: Path, filename: str) -> tuple[Path, str]:
    db_file = tmp_path / filename
    db_url = f"sqlite:///{db_file.as_posix()}"
    backend_dir = Path(__file__).resolve().parents[2]
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    import os

    old_env = os.environ.pop("DATABASE_URL", None)
    try:
        command.upgrade(cfg, "head")
    finally:
        if old_env is not None:
            os.environ["DATABASE_URL"] = old_env
    return db_file, db_url


def test_in_process_20_plus_concurrent_audit_writers(tmp_path: Path) -> None:
    """Verify RLock + BEGIN IMMEDIATE handles 24 concurrent writers without chain breaks."""
    _db_file, db_url = _setup_file_db(tmp_path, "in_process_24_writers.db")
    engine = create_db_engine(db_url, busy_timeout_ms=5000)
    session_factory = create_session_factory(engine)
    total_writers = 24
    events_per_writer = 2

    try:
        barrier = threading.Barrier(total_writers)

        def _worker(worker_idx: int) -> None:
            barrier.wait(timeout=10)
            # First write via atomic tx helper
            run_locked_write_transaction(
                engine,
                lambda db: AuditService.record_in_tx(
                    db,
                    event_category=AuditEventCategory.IDENTITY_ADMIN,
                    event_type="CONCURRENT_TX_WRITE",
                    actor_type=AuditActorType.SYSTEM,
                    actor_id=None,
                    actor_role=None,
                    entity_type="worker",
                    entity_id=f"w-{worker_idx}-a",
                    payload={"worker": worker_idx, "seq": "a"},
                ),
            )
            # Second write via isolated security channel
            AuditService.record_security_event(
                engine,
                event_category=AuditEventCategory.AUTH_SECURITY,
                event_type="CONCURRENT_SEC_WRITE",
                actor_type=AuditActorType.SYSTEM,
                actor_id=None,
                actor_role=None,
                entity_type="worker",
                entity_id=f"w-{worker_idx}-b",
                payload={"worker": worker_idx, "seq": "b"},
            )

        with ThreadPoolExecutor(max_workers=total_writers) as pool:
            futures = [pool.submit(_worker, idx) for idx in range(total_writers)]
            for fut in futures:
                fut.result(timeout=30)

        with session_factory() as db:
            logs = (
                db.execute(select(AuditLog).order_by(AuditLog.sequence_no.asc()))
                .scalars()
                .all()
            )
            expected_total = total_writers * events_per_writer
            assert len(logs) == expected_total
            assert [row.sequence_no for row in logs] == list(range(1, expected_total + 1))
            verify = AuditService.verify_chain(db)
            assert verify.valid is True
            assert verify.checked_count == expected_total
    finally:
        engine.dispose()


def test_cross_process_sqlite_lock_contention_and_retry(tmp_path: Path) -> None:
    """Verify external OS process BEGIN IMMEDIATE lock triggers SQLITE_BUSY retry and succeeds.

    Note: In-process RLock does NOT coordinate across OS processes; cross-process contention
    is handled via SQLite BEGIN IMMEDIATE + busy_timeout + bounded retry.
    """
    db_file, db_url = _setup_file_db(tmp_path, "cross_process_retry.db")
    # Short busy_timeout (20ms) ensures an external BEGIN IMMEDIATE lock triggers real SQLITE_BUSY
    engine = create_db_engine(db_url, busy_timeout_ms=20)
    session_factory = create_session_factory(engine)
    retry_events: list[int] = []

    # Warm up connection pool once before spawning external lock holder
    with engine.connect():
        pass

    holder_script = (
        "import sqlite3, sys\n"
        "conn = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
        "conn.execute('PRAGMA journal_mode=WAL')\n"
        "conn.execute('BEGIN IMMEDIATE')\n"
        "conn.execute(\"INSERT INTO departments "
        "(id, code, name, cost_center, is_active, created_at, updated_at) "
        "VALUES ('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', 'EXT', 'External', 'CC-EXT', 1, "
        "'2026-11-30T00:00:00Z', '2026-11-30T00:00:00Z')\")\n"
        "sys.stdout.write('LOCKED\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stdin.readline()\n"
        "conn.execute('COMMIT')\n"
        "conn.close()\n"
    )

    try:
        proc = subprocess.Popen(
            [sys.executable, "-c", holder_script, str(db_file)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert proc.stdout is not None and proc.stdin is not None
            ready_line = proc.stdout.readline().strip()
            if ready_line != "LOCKED":
                err_text = proc.stderr.read() if proc.stderr else ""
                raise AssertionError(f"External lock process failed: {err_text}")

            released = False

            def _on_retry(attempt: int, _exc: Exception) -> None:
                nonlocal released
                retry_events.append(attempt)
                if not released and proc.stdin is not None:
                    proc.stdin.write("RELEASE\n")
                    proc.stdin.flush()
                    released = True

            def _record_with_retry() -> None:
                run_locked_write_transaction(
                    engine,
                    lambda db: AuditService.record_in_tx(
                        db,
                        event_category=AuditEventCategory.AUTH_SECURITY,
                        event_type="CROSS_PROCESS_AFTER_LOCK",
                        actor_type=AuditActorType.SYSTEM,
                        actor_id=None,
                        actor_role=None,
                        entity_type="system",
                        entity_id="cross-proc-1",
                        payload={"source": "app_process"},
                    ),
                    retry_attempts=10,
                    on_retry=_on_retry,
                )

            _record_with_retry()
            rc = proc.wait(timeout=10)
            assert rc == 0
        finally:
            if proc.poll() is None:
                proc.kill()

        assert len(retry_events) >= 1, "Expected at least one SQLITE_BUSY retry under external lock"

        with session_factory() as db:
            logs = db.execute(select(AuditLog)).scalars().all()
            assert len(logs) == 1
            assert logs[0].event_type == "CROSS_PROCESS_AFTER_LOCK"
            verify = AuditService.verify_chain(db)
            assert verify.valid is True
            assert verify.checked_count == 1
    finally:
        engine.dispose()
