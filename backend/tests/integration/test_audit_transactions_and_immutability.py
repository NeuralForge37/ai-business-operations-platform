"""Integration tests for two-channel audit transactions, DB triggers, and tamper detection."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from app.core.database import create_db_engine, create_session_factory, run_locked_write_transaction
from app.models.audit import AuditActorType, AuditEventCategory, AuditLog
from app.models.department import Department
from app.services.audit_service import AuditService
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session


def _setup_migrated_db(tmp_path: Path, name: str):
    db_file = tmp_path / name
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
    return create_db_engine(db_url)


def test_atomic_business_rollback_leaves_no_phantom_audit(tmp_path: Path) -> None:
    engine = _setup_migrated_db(tmp_path, "rollback_atomic.db")
    session_factory = create_session_factory(engine)
    try:
        def _failing_tx(db: Session) -> None:
            dept = Department(code="ENG", name="Engineering", cost_center="CC-100")
            db.add(dept)
            db.flush()
            AuditService.record_in_tx(
                db,
                event_category=AuditEventCategory.IDENTITY_ADMIN,
                event_type="DEPARTMENT_CREATED",
                actor_type=AuditActorType.SYSTEM,
                actor_id=None,
                actor_role=None,
                entity_type="department",
                entity_id=str(dept.id),
                payload={"code": "ENG"},
            )
            raise RuntimeError("Simulated mid-transaction failure")

        with pytest.raises(RuntimeError, match="Simulated"):
            run_locked_write_transaction(engine, _failing_tx)

        with session_factory() as db:
            assert db.execute(select(Department)).scalars().all() == []
            assert db.execute(select(AuditLog)).scalars().all() == []
            verify = AuditService.verify_chain(db)
            assert verify.valid is True
            assert verify.checked_count == 0
    finally:
        engine.dispose()


def test_security_event_persists_after_request_rollback(tmp_path: Path) -> None:
    engine = _setup_migrated_db(tmp_path, "security_persist.db")
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as req_db:
            # Start an uncommitted read/write on request_db, then record security event
            req_db.execute(select(Department)).scalars().all()
            assert req_db.in_transaction()

            AuditService.record_security_event(
                engine,
                request_db=req_db,
                event_category=AuditEventCategory.AUTH_SECURITY,
                event_type="AUTHZ_DENIED",
                actor_type=AuditActorType.USER,
                actor_id=None,
                actor_role="employee",
                entity_type="department",
                entity_id=str(uuid.uuid4()),
                payload={"reason": "SCOPE_FORBIDDEN", "password": "never_store_this"},
                ip_address="127.0.0.1",
            )
            # Simulate FastAPI error cleanup rollback on request_db
            req_db.rollback()

        with session_factory() as db:
            logs = db.execute(select(AuditLog)).scalars().all()
            assert len(logs) == 1
            assert logs[0].event_type == "AUTHZ_DENIED"
            assert "never_store_this" not in logs[0].payload_json
            assert "[REDACTED]" in logs[0].payload_json
            assert AuditService.verify_chain(db).valid is True
    finally:
        engine.dispose()


def test_audit_logs_reject_direct_sql_update_and_delete_and_detect_tampering(
    tmp_path: Path,
) -> None:
    engine = _setup_migrated_db(tmp_path, "immutability.db")
    session_factory = create_session_factory(engine)
    try:
        for i in range(3):
            AuditService.record_security_event(
                engine,
                event_category=AuditEventCategory.AUTH_SECURITY,
                event_type=f"TEST_EVENT_{i}",
                actor_type=AuditActorType.SYSTEM,
                actor_id=None,
                actor_role=None,
                entity_type="system",
                entity_id=f"item-{i}",
                payload={"idx": i},
            )

        with (
            engine.begin() as conn,
            pytest.raises((OperationalError, IntegrityError), match="immutable"),
        ):
            conn.execute(
                text("UPDATE audit_logs SET event_type = 'TAMPERED' WHERE sequence_no = 2")
            )

        with (
            engine.begin() as conn,
            pytest.raises((OperationalError, IntegrityError), match="immutable"),
        ):
            conn.execute(text("DELETE FROM audit_logs WHERE sequence_no = 2"))

        with session_factory() as db:
            assert AuditService.verify_chain(db).valid is True

        # Simulate privileged attacker dropping triggers and altering row 2
        with engine.begin() as conn:
            conn.execute(text("DROP TRIGGER trg_audit_logs_prevent_update"))
            conn.execute(
                text("UPDATE audit_logs SET event_type = 'TAMPERED' WHERE sequence_no = 2")
            )

        with session_factory() as db:
            result = AuditService.verify_chain(db)
            assert result.valid is False
            assert result.first_broken_sequence == 2
    finally:
        engine.dispose()


def test_sqlite_rejects_unlocked_audit_write(tmp_path: Path) -> None:
    engine = _setup_migrated_db(tmp_path, "require_lock.db")
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as db, db.begin(), pytest.raises(
            RuntimeError, match="BEGIN IMMEDIATE"
        ):
            AuditService.record_in_tx(
                db,
                event_category=AuditEventCategory.AUTH_SECURITY,
                event_type="UNLOCKED_ATTEMPT",
                actor_type=AuditActorType.SYSTEM,
                actor_id=None,
                actor_role=None,
                entity_type="system",
                entity_id="x",
            )
    finally:
        engine.dispose()
