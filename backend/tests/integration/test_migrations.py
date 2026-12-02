"""Integration tests for Alembic migrations, SQLite WAL/FK pragmas, and acyclic schema."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from app.core.database import create_db_engine
from sqlalchemy import inspect, text


def _make_alembic_config(db_url: str) -> Config:
    backend_dir = Path(__file__).resolve().parents[2]
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def test_alembic_upgrade_downgrade_and_sqlite_pragmas(
    tmp_path: Path, monkeypatch: object
) -> None:
    db_file = tmp_path / "migration_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    cfg = _make_alembic_config(db_url)

    # Clear env DATABASE_URL so alembic uses sqlalchemy.url from cfg
    import os

    old_env = os.environ.pop("DATABASE_URL", None)
    try:
        command.upgrade(cfg, "head")

        engine = create_db_engine(db_url)
        try:
            with engine.connect() as conn:
                fk_status = conn.execute(text("PRAGMA foreign_keys")).scalar_one()
                journal_mode = conn.execute(text("PRAGMA journal_mode")).scalar_one()
                assert fk_status == 1
                assert str(journal_mode).lower() == "wal"

                inspector = inspect(conn)
                tables = set(inspector.get_table_names())
                assert {
                    "departments",
                    "users",
                    "refresh_sessions",
                    "audit_chain_state",
                    "audit_logs",
                }.issubset(tables)

                # Verify acyclic department schema (manager_user_id must NOT exist)
                dept_cols = {col["name"] for col in inspector.get_columns("departments")}
                assert "manager_user_id" not in dept_cols

                # Verify triggers exist on audit_logs
                trigger_names = {
                    row[0]
                    for row in conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='trigger'")
                    ).fetchall()
                }
                assert "trg_audit_logs_prevent_update" in trigger_names
                assert "trg_audit_logs_prevent_delete" in trigger_names

            # Verify foreign key enforcement blocks invalid department_id
            with engine.begin() as write_conn:
                try:
                    write_conn.execute(
                        text(
                            "INSERT INTO users (id, email, full_name, password_hash, "
                            "role, department_id, is_active, token_version, "
                            "failed_login_attempts, created_at, updated_at) "
                            "VALUES ('11111111111111111111111111111111', 'x@test.local', "
                            "'Test', 'hash', 'employee', "
                            "'99999999999999999999999999999999', 1, 1, 0, "
                            "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
                        )
                    )
                    raise AssertionError("Expected FK constraint failure")
                except Exception as exc:
                    assert "foreign key" in str(exc).lower()
        finally:
            engine.dispose()

        command.downgrade(cfg, "base")
        engine_after_down = create_db_engine(db_url)
        try:
            with engine_after_down.connect() as conn:
                tables_after = set(inspect(conn).get_table_names()) - {"alembic_version"}
                assert tables_after == set()
        finally:
            engine_after_down.dispose()

        command.upgrade(cfg, "head")
    finally:
        if old_env is not None:
            os.environ["DATABASE_URL"] = old_env


def test_phase3_migration_0001_to_0002_rollback_preserves_phase2_data(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "phase3_mig.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    cfg = _make_alembic_config(db_url)

    import os

    from app.core.database import create_session_factory, run_locked_write_transaction
    from app.models.audit import AuditActorType, AuditEventCategory
    from app.models.department import Department
    from app.services.audit_service import AuditService

    old_env = os.environ.pop("DATABASE_URL", None)
    try:
        # Step 1: Migrate only to FAZ 2 (0001) and insert FAZ 2 department + audit log
        command.upgrade(cfg, "0001_phase2_core")
        engine = create_db_engine(db_url)
        try:
            def _seed_phase2(tx_db: object) -> None:
                from sqlalchemy.orm import Session

                assert isinstance(tx_db, Session)
                dept = Department(code="ENG", name="Engineering", cost_center="CC-100")
                tx_db.add(dept)
                tx_db.flush()
                AuditService.record_in_tx(
                    tx_db,
                    event_category=AuditEventCategory.IDENTITY_ADMIN,
                    event_type="PHASE2_PRE_MIGRATION",
                    actor_type=AuditActorType.SYSTEM,
                    actor_id=None,
                    actor_role=None,
                    entity_type="department",
                    entity_id=str(dept.id),
                )

            run_locked_write_transaction(engine, _seed_phase2)
        finally:
            engine.dispose()

        # Step 2: Upgrade to FAZ 3 (0002)
        command.upgrade(cfg, "0002_phase3_procurement")
        engine2 = create_db_engine(db_url)
        try:
            with engine2.connect() as conn:
                tables = set(inspect(conn).get_table_names())
                assert {
                    "request_sequences",
                    "fx_rates",
                    "vendors",
                    "department_budgets",
                    "policy_rules",
                    "purchase_requests",
                    "purchase_request_items",
                    "documents",
                    "rule_evaluations",
                    "validation_findings",
                }.issubset(tables)
        finally:
            engine2.dispose()

        # Step 3: Downgrade back to 0001 and verify FAZ 2 data + triggers survived intact
        command.downgrade(cfg, "0001_phase2_core")
        engine3 = create_db_engine(db_url)
        sf3 = create_session_factory(engine3)
        try:
            with engine3.connect() as conn:
                tables_down = set(inspect(conn).get_table_names())
                assert "purchase_requests" not in tables_down
                assert "documents" not in tables_down
                assert "departments" in tables_down
                triggers = {
                    row[0]
                    for row in conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='trigger'")
                    ).fetchall()
                }
                assert "trg_audit_logs_prevent_update" in triggers
                assert "trg_audit_logs_prevent_delete" in triggers
            with sf3() as db:
                assert AuditService.verify_chain(db).valid is True
                assert AuditService.verify_chain(db).checked_count == 1
        finally:
            engine3.dispose()

        # Step 4: Re-upgrade cleanly back to head
        command.upgrade(cfg, "head")
    finally:
        if old_env is not None:
            os.environ["DATABASE_URL"] = old_env


def test_phase4_migration_0002_to_0003_rollback_and_immutability_triggers(
    tmp_path: Path,
) -> None:
    import os
    import uuid
    from datetime import UTC, datetime

    from app.core.database import create_session_factory, run_locked_write_transaction
    from app.models.approval import (
        ApprovalDecision,
        ApprovalEvent,
        ApprovalStep,
        ApprovalWorkflow,
    )
    from app.models.audit import AuditActorType, AuditEventCategory
    from app.models.department import Department
    from app.models.evaluation import RuleEvaluation
    from app.models.procurement import PurchaseRequest, PurchaseRequestItem, RequestSequence
    from app.models.user import Role, User
    from app.services.audit_service import AuditService
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session

    db_file = tmp_path / "phase4_mig.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    cfg = _make_alembic_config(db_url)

    old_env = os.environ.pop("DATABASE_URL", None)
    ids: dict[str, uuid.UUID] = {}
    try:
        # Step 1: Migrate to 0002 and populate Phase 2 + Phase 3 child records
        command.upgrade(cfg, "0002_phase3_procurement")
        engine = create_db_engine(db_url)
        try:
            def _seed_p2_p3(tx_db: Session) -> None:
                dept = Department(code="ENG", name="Engineering", cost_center="CC-100")
                tx_db.add(dept)
                tx_db.flush()

                u_emp = User(
                    email="emp@p4mig.example",
                    full_name="Emp Mig",
                    password_hash="$argon2id$v=19$m=1024,t=1,p=1$c2FsdHNhbHQ$hash",
                    role=Role.EMPLOYEE.value,
                    department_id=dept.id,
                )
                u_mgr = User(
                    email="mgr@p4mig.example",
                    full_name="Mgr Mig",
                    password_hash="$argon2id$v=19$m=1024,t=1,p=1$c2FsdHNhbHQ$hash",
                    role=Role.DEPARTMENT_MANAGER.value,
                    department_id=dept.id,
                )
                tx_db.add_all([u_emp, u_mgr])
                tx_db.flush()

                now = datetime.now(UTC)
                ts_iso = now.isoformat().replace("+00:00", "Z")
                tx_db.add(RequestSequence(fiscal_year=2026, last_number=1, updated_at=now))
                req_id = uuid.uuid4()
                item_id = uuid.uuid4()
                ev_id = uuid.uuid4()
                tx_db.flush()
                tx_db.execute(
                    text(
                        "INSERT INTO purchase_requests ("
                        "id, request_number, requester_id, department_id, vendor_id, "
                        "vendor_name_input, title, description, category, currency, "
                        "declared_amount, computed_subtotal, computed_tax_total, "
                        "computed_total, base_currency, fx_rate_used, fx_rate_date, "
                        "base_currency_amount, fiscal_year, fiscal_quarter, "
                        "needed_by_date, status, risk_level, risk_score, version, "
                        "created_at, updated_at"
                        ") VALUES ("
                        ":id, 'PR-2026-000001', :req_by, :dept_id, NULL, NULL, "
                        "'Migration Preserved Request', 'Verifying batch_alter_table.', "
                        "'IT_EQUIPMENT', 'TRY', '1000.00', '1000.00', '0.00', "
                        "'1000.00', 'TRY', '1.000000', :d, '1000.00', 2026, 2, "
                        "NULL, 'DRAFT', NULL, NULL, 1, :ts, :ts)"
                    ),
                    {
                        "id": req_id.hex,
                        "req_by": u_emp.id.hex,
                        "dept_id": dept.id.hex,
                        "d": now.date().isoformat(),
                        "ts": ts_iso,
                    },
                )
                tx_db.execute(
                    text(
                        "INSERT INTO purchase_request_items ("
                        "id, request_id, sort_order, description, quantity, unit, "
                        "unit_price, tax_rate, line_subtotal, line_tax, line_total, "
                        "created_at, updated_at"
                        ") VALUES ("
                        ":id, :req_id, 0, 'Switch', '1.000', 'unit', '1000.00', "
                        "'0.0000', '1000.00', '0.00', '1000.00', :ts, :ts)"
                    ),
                    {"id": item_id.hex, "req_id": req_id.hex, "ts": ts_iso},
                )
                tx_db.execute(
                    text(
                        "INSERT INTO rule_evaluations ("
                        "id, request_id, triggered_by, request_version, "
                        "documents_digest, input_snapshot_json, has_blocking_findings, "
                        "risk_score, risk_level, recommended_approval_chain_json, evaluated_at"
                        ") VALUES ("
                        ":id, :req_id, :trig_by, 1, :dig, '{}', 0, 0, 'LOW', "
                        "'[\"department_manager\"]', :ts)"
                    ),
                    {
                        "id": ev_id.hex,
                        "req_id": req_id.hex,
                        "trig_by": u_emp.id.hex,
                        "dig": "0" * 64,
                        "ts": ts_iso,
                    },
                )

                AuditService.record_in_tx(
                    tx_db,
                    event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                    event_type="PRE_PHASE4_SEEDED",
                    actor_type=AuditActorType.SYSTEM,
                    actor_id=None,
                    actor_role=None,
                    entity_type="purchase_request",
                    entity_id=str(req_id),
                )
                ids.update(
                    {
                        "dept": dept.id,
                        "emp": u_emp.id,
                        "mgr": u_mgr.id,
                        "req": req_id,
                        "ev": ev_id,
                    }
                )

            run_locked_write_transaction(engine, _seed_p2_p3)
        finally:
            engine.dispose()

        # Step 2: Upgrade to 0003 with populated purchase_requests child rows!
        command.upgrade(cfg, "0003_phase4_approvals")
        engine_p4 = create_db_engine(db_url)
        try:
            with engine_p4.connect() as conn:
                tables_p4 = set(inspect(conn).get_table_names())
                assert {
                    "approval_workflows",
                    "approval_steps",
                    "approval_decisions",
                    "approval_events",
                    "notifications",
                }.issubset(tables_p4)
                pr_cols = {c["name"] for c in inspect(conn).get_columns("purchase_requests")}
                assert {"submitted_at", "finalized_at"}.issubset(pr_cols)
                triggers_p4 = {
                    r[0]
                    for r in conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='trigger'")
                    ).fetchall()
                }
                assert {
                    "trg_approval_decisions_prevent_update",
                    "trg_approval_decisions_prevent_delete",
                    "trg_approval_events_prevent_update",
                    "trg_approval_events_prevent_delete",
                }.issubset(triggers_p4)

            # Verify child rows survived + ANALYZING status works + immutability triggers fire
            def _test_p4_constraints(tx_db: Session) -> tuple[uuid.UUID, uuid.UUID]:
                req = tx_db.execute(
                    select(PurchaseRequest).where(PurchaseRequest.id == ids["req"])
                ).scalar_one()
                assert len(req.items) == 1
                wf = ApprovalWorkflow(
                    request_id=req.id,
                    cycle_no=1,
                    evaluation_id=ids["ev"],
                    request_version_at_submit=1,
                    current_request_version=1,
                    documents_digest_at_submit="0" * 64,
                    status="ACTIVE",
                    current_step_order=1,
                    total_steps=1,
                    chain_snapshot_json='{"roles":["department_manager"]}',
                    reservation_status="NONE",
                    started_by=ids["emp"],
                )
                tx_db.add(wf)
                tx_db.flush()
                step = ApprovalStep(
                    workflow_id=wf.id,
                    request_id=req.id,
                    step_order=1,
                    required_role=Role.DEPARTMENT_MANAGER.value,
                    target_department_id=ids["dept"],
                    status="PENDING",
                    is_final_step=True,
                )
                tx_db.add(step)
                tx_db.flush()
                dec = ApprovalDecision(
                    workflow_id=wf.id,
                    step_id=step.id,
                    request_id=req.id,
                    evaluation_id=ids["ev"],
                    decided_by=ids["mgr"],
                    actor_role_at_decision=Role.DEPARTMENT_MANAGER.value,
                    decision="APPROVE",
                    reason="Approved migration trigger test",
                    request_version=1,
                    payload_hash="a" * 64,
                )
                evt = ApprovalEvent(
                    request_id=req.id,
                    workflow_id=wf.id,
                    step_id=step.id,
                    event_type="SUBMIT_TO_REVIEW",
                    from_status="DRAFT",
                    to_status="ANALYZING",
                    actor_id=ids["emp"],
                    actor_role=Role.EMPLOYEE.value,
                    metadata_json="{}",
                )
                tx_db.add_all([dec, evt])
                tx_db.flush()
                return dec.id, evt.id

            dec_id, evt_id = run_locked_write_transaction(engine_p4, _test_p4_constraints)

            for sql_stmt in (
                "UPDATE approval_decisions SET reason = 'tampered' WHERE id = :id",
                "DELETE FROM approval_decisions WHERE id = :id",
            ):
                with engine_p4.begin() as wconn:
                    try:
                        wconn.execute(text(sql_stmt), {"id": dec_id.hex})
                        raise AssertionError("Expected SQLite immutability trigger abort")
                    except Exception as exc:
                        assert "immutable" in str(exc).lower()

            for sql_stmt in (
                "UPDATE approval_events SET to_status = 'TAMPERED' WHERE id = :id",
                "DELETE FROM approval_events WHERE id = :id",
            ):
                with engine_p4.begin() as wconn:
                    try:
                        wconn.execute(text(sql_stmt), {"id": evt_id.hex})
                        raise AssertionError("Expected SQLite immutability trigger abort")
                    except Exception as exc:
                        assert "immutable" in str(exc).lower()
        finally:
            engine_p4.dispose()

        # Step 3: Downgrade back to 0002 -> Phase 2 & 3 rows stay intact, PR cols reverted
        command.downgrade(cfg, "0002_phase3_procurement")
        engine_down = create_db_engine(db_url)
        sf_down = create_session_factory(engine_down)
        try:
            with engine_down.connect() as conn:
                tables_down = set(inspect(conn).get_table_names())
                assert "approval_workflows" not in tables_down
                assert "notifications" not in tables_down
                pr_cols_down = {
                    c["name"] for c in inspect(conn).get_columns("purchase_requests")
                }
                assert "submitted_at" not in pr_cols_down
                assert "finalized_at" not in pr_cols_down
            with sf_down() as db:
                assert (
                    db.execute(select(func.count(PurchaseRequest.id))).scalar_one() == 1
                )
                assert (
                    db.execute(select(func.count(PurchaseRequestItem.id))).scalar_one() == 1
                )
                assert db.execute(select(func.count(RuleEvaluation.id))).scalar_one() == 1
                assert AuditService.verify_chain(db).valid is True
        finally:
            engine_down.dispose()

        # Step 4: Re-upgrade cleanly back to head
        command.upgrade(cfg, "head")
    finally:
        if old_env is not None:
            os.environ["DATABASE_URL"] = old_env


def test_phase5_migration_0003_to_0004_rollback_and_reupgrade(tmp_path: Path) -> None:
    """Verify 0003 -> 0004 -> 0003 -> head preserves Phase 2-4 data and manages FTS5/triggers."""
    import os
    import uuid
    from datetime import UTC

    from app.core.database import create_session_factory, run_locked_write_transaction
    from app.core.types import utc_now
    from app.models.audit import AuditActorType, AuditEventCategory
    from app.models.department import Department
    from app.models.procurement import PurchaseRequest
    from app.models.user import Role, User
    from app.services.audit_service import AuditService
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session

    db_file = tmp_path / "phase5_mig_rollback.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    cfg = _make_alembic_config(db_url)

    old_env = os.environ.pop("DATABASE_URL", None)
    try:
        command.upgrade(cfg, "0003_phase4_approvals")

        engine = create_db_engine(db_url)
        doc_id = uuid.uuid4()
        req_id = uuid.uuid4()
        try:
            def _seed_p4(tx_db: Session) -> None:
                dept = Department(code="ENG", name="Engineering", cost_center="CC-500")
                tx_db.add(dept)
                tx_db.flush()

                emp = User(
                    email="emp.p5mig@corp-test.example",
                    full_name="Phase5 Migration User",
                    password_hash="argon2-placeholder-hash",
                    role=Role.EMPLOYEE.value,
                    department_id=dept.id,
                    is_active=True,
                )
                tx_db.add(emp)
                tx_db.flush()

                now = utc_now()
                ts_iso = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                tx_db.execute(
                    text(
                        "INSERT INTO purchase_requests ("
                        "id, request_number, requester_id, department_id, vendor_id, "
                        "vendor_name_input, title, description, category, currency, "
                        "declared_amount, computed_subtotal, computed_tax_total, computed_total, "
                        "base_currency, fx_rate_used, fx_rate_date, base_currency_amount, "
                        "fiscal_year, fiscal_quarter, needed_by_date, status, risk_level, "
                        "risk_score, version, submitted_at, finalized_at, created_at, updated_at"
                        ") VALUES ("
                        ":id, 'PR-2026-000101', :emp, :dept, NULL, NULL, "
                        "'Workstation Quote', 'Phase5 migration test', 'IT_EQUIPMENT', 'TRY', "
                        "'5000.00', '5000.00', '0.00', '5000.00', 'TRY', '1.000000', "
                        ":d, '5000.00', 2026, 4, NULL, 'DRAFT', NULL, NULL, 1, NULL, NULL, "
                        ":ts, :ts)"
                    ),
                    {
                        "id": req_id.hex,
                        "emp": emp.id.hex,
                        "dept": dept.id.hex,
                        "d": now.date().isoformat(),
                        "ts": ts_iso,
                    },
                )
                tx_db.execute(
                    text(
                        "INSERT INTO documents ("
                        "id, request_id, uploaded_by, doc_type, metadata_source, "
                        "original_filename_sanitized, storage_key, mime_type_verified, "
                        "size_bytes, sha256_hash, page_count, image_width, image_height, "
                        "document_number, document_number_normalized, vendor_tax_id_declared, "
                        "document_amount, document_currency, document_date, valid_until, "
                        "is_active, uploaded_at"
                        ") VALUES ("
                        ":did, :rid, :emp, 'QUOTE', 'USER_DECLARED', 'quote.pdf', "
                        ":skey, 'application/pdf', 1024, :sha, 1, NULL, NULL, "
                        "'Q-500', 'Q500', '1234567890', '5000.00', 'TRY', :d, NULL, 1, :ts)"
                    ),
                    {
                        "did": doc_id.hex,
                        "rid": req_id.hex,
                        "emp": emp.id.hex,
                        "skey": f"2026/11/{doc_id.hex}.pdf",
                        "sha": "b" * 64,
                        "d": now.date().isoformat(),
                        "ts": ts_iso,
                    },
                )
                tx_db.execute(
                    text(
                        "INSERT INTO policy_rules ("
                        "id, rule_code, name, version, rule_type, config_json, is_active, "
                        "updated_by, created_at, updated_at"
                        ") VALUES ("
                        ":pid, 'POL-QUOTE-TEST', 'Quote Rule', 1, 'QUOTE_THRESHOLDS', "
                        "'{}', 1, :emp, :ts, :ts)"
                    ),
                    {"pid": uuid.uuid4().hex, "emp": emp.id.hex, "ts": ts_iso},
                )
                AuditService.record_in_tx(
                    tx_db,
                    event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                    event_type="PRE_PHASE5_SEEDED",
                    actor_type=AuditActorType.SYSTEM,
                    actor_id=None,
                    actor_role=None,
                    entity_type="purchase_request",
                    entity_id=str(req_id),
                )

            run_locked_write_transaction(engine, _seed_p4)
        finally:
            engine.dispose()

        # Upgrade to 0004_phase5_ai_policy
        command.upgrade(cfg, "0004_phase5_ai_policy")
        engine_p5 = create_db_engine(db_url)
        try:
            with engine_p5.connect() as conn:
                tables_p5 = set(inspect(conn).get_table_names())
                expected_p5_tables = {
                    "ai_analysis_jobs",
                    "document_text_artifacts",
                    "document_ai_analyses",
                    "document_discrepancies",
                    "document_extraction_reviews",
                    "policy_documents",
                    "policy_chunks",
                    "policy_chunks_fts",
                    "request_ai_summaries",
                    "request_ai_summary_citations",
                }
                assert expected_p5_tables.issubset(tables_p5)

                doc_cols = {c["name"] for c in inspect(conn).get_columns("documents")}
                assert "metadata_version" in doc_cols
                meta_ver = conn.execute(
                    text("SELECT metadata_version FROM documents WHERE id = :id"),
                    {"id": doc_id.hex},
                ).scalar_one()
                assert meta_ver == 1

                triggers_p5 = {
                    r[0]
                    for r in conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='trigger'")
                    ).fetchall()
                }
                assert {
                    "trg_policy_chunks_fts_ai",
                    "trg_policy_chunks_fts_au",
                    "trg_policy_chunks_fts_ad",
                    "trg_document_text_artifacts_prevent_update",
                    "trg_document_ai_analyses_controlled_update_flag",
                    "trg_document_extraction_reviews_prevent_delete",
                    "trg_policy_documents_controlled_update_content",
                    "trg_request_ai_summary_citations_prevent_update",
                }.issubset(triggers_p5)
        finally:
            engine_p5.dispose()

        # Downgrade back to 0003 -> Phase 5 tables/FTS5/triggers gone, Phase 2-4 data intact
        command.downgrade(cfg, "0003_phase4_approvals")
        engine_down = create_db_engine(db_url)
        sf_down = create_session_factory(engine_down)
        try:
            with engine_down.connect() as conn:
                tables_down = set(inspect(conn).get_table_names())
                for removed in (
                    "ai_analysis_jobs",
                    "document_text_artifacts",
                    "document_ai_analyses",
                    "document_discrepancies",
                    "document_extraction_reviews",
                    "policy_documents",
                    "policy_chunks",
                    "policy_chunks_fts",
                    "request_ai_summaries",
                    "request_ai_summary_citations",
                ):
                    assert removed not in tables_down
                doc_cols_down = {c["name"] for c in inspect(conn).get_columns("documents")}
                assert "metadata_version" not in doc_cols_down
                triggers_down = {
                    r[0]
                    for r in conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='trigger'")
                    ).fetchall()
                }
                assert "trg_policy_chunks_fts_ai" not in triggers_down
                assert "trg_document_ai_analyses_controlled_update_flag" not in triggers_down

            with sf_down() as db:
                assert db.execute(select(func.count(PurchaseRequest.id))).scalar_one() == 1
                assert AuditService.verify_chain(db).valid is True
        finally:
            engine_down.dispose()

        # Re-upgrade cleanly to head
        command.upgrade(cfg, "head")
    finally:
        if old_env is not None:
            os.environ["DATABASE_URL"] = old_env


def test_phase6_migration_0005_to_0006_backfill_safe_downgrade_and_refused_unsafe_downgrade(
    tmp_path: Path,
) -> None:
    import os
    import uuid
    from datetime import UTC, datetime

    import pytest
    from app.core.database import create_session_factory, run_locked_write_transaction
    from app.models.approval import (
        ApprovalEvent,
        ApprovalStep,
        ApprovalWorkflow,
        Notification,
    )
    from app.models.audit import AuditActorType, AuditEventCategory
    from app.models.department import Department
    from app.models.evaluation import RuleEvaluation
    from app.models.procurement import PurchaseRequest, RequestSequence
    from app.models.task import (
        OperationalTaskEvent,
        TaskEventType,
        TaskStatus,
        TaskType,
    )
    from app.models.user import Role, User
    from app.services.audit_service import AuditService
    from sqlalchemy import func, select
    from sqlalchemy.exc import DatabaseError, IntegrityError
    from sqlalchemy.orm import Session

    db_file = tmp_path / "phase6_mig.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    cfg = _make_alembic_config(db_url)

    old_env = os.environ.pop("DATABASE_URL", None)
    ids: dict[str, uuid.UUID] = {}
    try:
        # Step 1: Migrate to 0005 and seed real Phase 2-5 data with an active PENDING step
        # and an existing Phase 4 Notification (request_id + event_id populated).
        command.upgrade(cfg, "0005_phase5_policy_dept_scope")
        engine_p5 = create_db_engine(db_url)
        try:
            def _seed_p5(tx_db: Session) -> None:
                dept = Department(code="ENG", name="Engineering", cost_center="CC-100")
                tx_db.add(dept)
                tx_db.flush()

                emp = User(
                    email="emp@p6mig.example",
                    full_name="Emp P6",
                    password_hash="$argon2id$v=19$m=1024,t=1,p=1$c2FsdHNhbHQ$hash",
                    role=Role.EMPLOYEE.value,
                    department_id=dept.id,
                )
                mgr = User(
                    email="mgr@p6mig.example",
                    full_name="Mgr P6",
                    password_hash="$argon2id$v=19$m=1024,t=1,p=1$c2FsdHNhbHQ$hash",
                    role=Role.DEPARTMENT_MANAGER.value,
                    department_id=dept.id,
                )
                tx_db.add_all([emp, mgr])
                tx_db.flush()

                now = datetime.now(UTC)
                ts_iso = now.isoformat().replace("+00:00", "Z")
                tx_db.add(RequestSequence(fiscal_year=2026, last_number=1, updated_at=now))
                req_id = uuid.uuid4()
                ev_id = uuid.uuid4()
                wf_id = uuid.uuid4()
                step1_id = uuid.uuid4()
                step2_id = uuid.uuid4()
                app_evt_id = uuid.uuid4()
                notif_id = uuid.uuid4()
                tx_db.flush()

                tx_db.execute(
                    text(
                        "INSERT INTO purchase_requests ("
                        "id, request_number, requester_id, department_id, vendor_id, "
                        "vendor_name_input, title, description, category, currency, "
                        "declared_amount, computed_subtotal, computed_tax_total, "
                        "computed_total, base_currency, fx_rate_used, fx_rate_date, "
                        "base_currency_amount, fiscal_year, fiscal_quarter, "
                        "needed_by_date, status, risk_level, risk_score, version, "
                        "created_at, updated_at"
                        ") VALUES ("
                        ":id, 'PR-2026-000001', :req_by, :dept_id, NULL, NULL, "
                        "'Pre-Phase6 In-Review Request', 'Backfill verification.', "
                        "'IT_EQUIPMENT', 'TRY', '25000.00', '25000.00', '0.00', "
                        "'25000.00', 'TRY', '1.000000', :d, '25000.00', 2026, 2, "
                        "NULL, 'IN_REVIEW', 'MEDIUM', 20, 2, :ts, :ts)"
                    ),
                    {
                        "id": req_id.hex,
                        "req_by": emp.id.hex,
                        "dept_id": dept.id.hex,
                        "d": now.date().isoformat(),
                        "ts": ts_iso,
                    },
                )
                tx_db.execute(
                    text(
                        "INSERT INTO rule_evaluations ("
                        "id, request_id, triggered_by, request_version, "
                        "documents_digest, input_snapshot_json, has_blocking_findings, "
                        "risk_score, risk_level, recommended_approval_chain_json, evaluated_at"
                        ") VALUES ("
                        ":id, :req_id, :trig_by, 2, :dig, '{}', 0, 20, 'MEDIUM', "
                        "'[\"department_manager\",\"procurement_officer\"]', :ts)"
                    ),
                    {
                        "id": ev_id.hex,
                        "req_id": req_id.hex,
                        "trig_by": emp.id.hex,
                        "dig": "0" * 64,
                        "ts": ts_iso,
                    },
                )
                tx_db.add(
                    ApprovalWorkflow(
                        id=wf_id,
                        request_id=req_id,
                        cycle_no=1,
                        evaluation_id=ev_id,
                        documents_digest_at_submit="0" * 64,
                        request_version_at_submit=2,
                        current_request_version=2,
                        status="ACTIVE",
                        current_step_order=1,
                        total_steps=2,
                        chain_snapshot_json='["department_manager","procurement_officer"]',
                        reservation_status="NONE",
                        started_by=emp.id,
                        started_at=now,
                    )
                )
                tx_db.flush()
                tx_db.add_all(
                    [
                        ApprovalStep(
                            id=step1_id,
                            workflow_id=wf_id,
                            request_id=req_id,
                            step_order=1,
                            required_role=Role.DEPARTMENT_MANAGER.value,
                            target_department_id=dept.id,
                            status="PENDING",
                            is_final_step=False,
                            activated_at=now,
                            created_at=now,
                        ),
                        ApprovalStep(
                            id=step2_id,
                            workflow_id=wf_id,
                            request_id=req_id,
                            step_order=2,
                            required_role=Role.PROCUREMENT_OFFICER.value,
                            target_department_id=dept.id,
                            status="WAITING",
                            is_final_step=True,
                            activated_at=None,
                            created_at=now,
                        ),
                    ]
                )
                tx_db.flush()
                audit_entry = AuditService.record_in_tx(
                    tx_db,
                    event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                    event_type="PURCHASE_REQUEST_SUBMITTED",
                    actor_type=AuditActorType.USER,
                    actor_id=emp.id,
                    actor_role=Role.EMPLOYEE.value,
                    entity_type="purchase_request",
                    entity_id=str(req_id),
                )
                tx_db.add(
                    ApprovalEvent(
                        id=app_evt_id,
                        request_id=req_id,
                        workflow_id=wf_id,
                        step_id=step1_id,
                        event_type="SUBMIT_TO_REVIEW",
                        from_status="ANALYZING",
                        to_status="IN_REVIEW",
                        actor_id=emp.id,
                        actor_role=Role.EMPLOYEE.value,
                        audit_log_id=audit_entry.id,
                        metadata_json="{}",
                        created_at=now,
                    )
                )
                tx_db.flush()
                tx_db.execute(
                    text(
                        "INSERT INTO notifications ("
                        "id, recipient_user_id, request_id, event_id, notification_type, "
                        "title, body_safe, is_read, read_at, created_at"
                        ") VALUES ("
                        ":id, :rec, :req_id, :evt_id, 'APPROVAL_STEP_ASSIGNED', "
                        "'Approval required: PR-2026-000001', 'Legacy Phase 4 notification.', "
                        "0, NULL, :ts)"
                    ),
                    {
                        "id": notif_id.hex,
                        "rec": mgr.id.hex,
                        "req_id": req_id.hex,
                        "evt_id": app_evt_id.hex,
                        "ts": ts_iso,
                    },
                )
                ids.update(
                    {
                        "dept_id": dept.id,
                        "emp_id": emp.id,
                        "mgr_id": mgr.id,
                        "req_id": req_id,
                        "step1_id": step1_id,
                        "step2_id": step2_id,
                        "app_evt_id": app_evt_id,
                        "audit_id": audit_entry.id,
                        "notif_id": notif_id,
                    }
                )

            run_locked_write_transaction(engine_p5, _seed_p5)
        finally:
            engine_p5.dispose()

        # Step 2: Upgrade to 0006 -> backfill PENDING only, zero new notifications
        command.upgrade(cfg, "0006_phase6_tasks_notif")
        engine_p6 = create_db_engine(db_url)
        sf_p6 = create_session_factory(engine_p6)
        try:
            with engine_p6.connect() as conn:
                tables = set(inspect(conn).get_table_names())
                assert {"operational_tasks", "operational_task_events"}.issubset(tables)
                triggers = {
                    r[0]
                    for r in conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='trigger'")
                    ).fetchall()
                }
                assert "trg_operational_task_events_prevent_update" in triggers
                assert "trg_operational_task_events_prevent_delete" in triggers

            with sf_p6() as db:
                # Query 0006 schema directly (0007 adds leave_request_id later)
                task_rows = db.execute(
                    text(
                        "SELECT task_type, approval_step_id, purchase_request_id, status, "
                        "due_at, assigned_role, assigned_user_id FROM operational_tasks"
                    )
                ).fetchall()
                assert len(task_rows) == 1
                t = task_rows[0]
                assert t[0] == TaskType.PROCUREMENT_APPROVAL.value
                assert t[1] == ids["step1_id"].hex
                assert t[2] == ids["req_id"].hex
                assert t[3] == TaskStatus.OPEN.value
                assert t[4] is None
                assert t[5] == Role.DEPARTMENT_MANAGER.value
                assert t[6] is None

                events = list(db.execute(select(OperationalTaskEvent)).scalars().all())
                assert len(events) == 1
                assert events[0].event_type == TaskEventType.SYNCED_FROM_APPROVAL.value
                assert events[0].audit_log_id == ids["audit_id"]
                assert events[0].source_approval_event_id == ids["app_evt_id"]

                # Existing Phase 4 notification preserved; ZERO new notifications generated
                notifs = list(db.execute(select(Notification)).scalars().all())
                assert len(notifs) == 1
                assert notifs[0].id == ids["notif_id"]
                assert notifs[0].request_id == ids["req_id"]
                assert notifs[0].event_id == ids["app_evt_id"]
                assert notifs[0].source_domain == "PROCUREMENT_APPROVAL"
                assert AuditService.verify_chain(db).valid is True

            # Verify operational_task_events immutability trigger blocks UPDATE & DELETE
            with engine_p6.begin() as write_conn, pytest.raises(
                (DatabaseError, IntegrityError)
            ):
                write_conn.execute(
                    text("UPDATE operational_task_events SET note_safe = 'tampered'")
                )
            with engine_p6.begin() as write_conn, pytest.raises(
                (DatabaseError, IntegrityError)
            ):
                write_conn.execute(text("DELETE FROM operational_task_events"))
        finally:
            engine_p6.dispose()

        # Step 3: Safe downgrade back to 0005 (only reproducible backfill exists, no new data)
        command.downgrade(cfg, "0005_phase5_policy_dept_scope")
        engine_down = create_db_engine(db_url)
        sf_down = create_session_factory(engine_down)
        try:
            with engine_down.connect() as conn:
                tables_down = set(inspect(conn).get_table_names())
                assert "operational_tasks" not in tables_down
                assert "operational_task_events" not in tables_down
                notif_cols = {c["name"] for c in inspect(conn).get_columns("notifications")}
                assert "task_id" not in notif_cols
                assert "dedup_key" not in notif_cols
                legacy_count = conn.execute(
                    text(
                        "SELECT COUNT(*) FROM notifications "
                        "WHERE request_id IS NOT NULL AND event_id IS NOT NULL"
                    )
                ).scalar_one()
                assert legacy_count == 1
            with sf_down() as db:
                assert db.execute(select(func.count(PurchaseRequest.id))).scalar_one() == 1
                assert db.execute(select(func.count(RuleEvaluation.id))).scalar_one() == 1
                assert AuditService.verify_chain(db).valid is True
        finally:
            engine_down.dispose()

        # Step 4: Re-upgrade cleanly to 0006 -> backfill reproduces Step 1 with zero notifications
        command.upgrade(cfg, "0006_phase6_tasks_notif")
        engine_reup = create_db_engine(db_url)
        sf_reup = create_session_factory(engine_reup)
        try:
            with sf_reup() as db:
                assert (
                    db.execute(text("SELECT COUNT(*) FROM operational_tasks")).scalar_one()
                    == 1
                )
                assert db.execute(select(func.count(Notification.id))).scalar_one() == 1

            # Step 5: Insert a preserved Phase 6 standalone task + task-only notification
            # using 0006 schema and prove downgrade REFUSES loudly without deleting rows.
            def _insert_preserved_0006_task_and_notif(tx_db: Session) -> None:
                now_ts = datetime.now(UTC)
                ts_str = now_ts.isoformat().replace("+00:00", "Z")
                new_task_id = uuid.uuid4()
                new_evt_id = uuid.uuid4()
                new_notif_id = uuid.uuid4()
                audit_e = AuditService.record_in_tx(
                    tx_db,
                    event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                    event_type="OPERATIONAL_TASK_CREATED",
                    actor_type=AuditActorType.USER,
                    actor_id=ids["mgr_id"],
                    actor_role=Role.DEPARTMENT_MANAGER.value,
                    entity_type="operational_task",
                    entity_id=str(new_task_id),
                    created_at=now_ts,
                )
                tx_db.execute(
                    text(
                        "INSERT INTO operational_tasks ("
                        "id, task_type, source_domain, title, description, status, priority, "
                        "origin_department_id, assigned_department_id, assigned_user_id, "
                        "created_by_user_id, version, created_at, updated_at"
                        ") VALUES ("
                        ":id, 'OPERATIONAL_TASK', 'OPERATIONS', "
                        "'Quarterly vendor compliance audit', 'Verify certificates.', "
                        "'OPEN', 'HIGH', :dept, :dept, :emp, :mgr, 1, :ts, :ts)"
                    ),
                    {
                        "id": new_task_id.hex,
                        "dept": ids["dept_id"].hex,
                        "emp": ids["emp_id"].hex,
                        "mgr": ids["mgr_id"].hex,
                        "ts": ts_str,
                    },
                )
                tx_db.execute(
                    text(
                        "INSERT INTO operational_task_events ("
                        "id, task_id, event_type, to_status, to_department_id, to_user_id, "
                        "actor_id, actor_role, audit_log_id, metadata_json, created_at"
                        ") VALUES ("
                        ":eid, :tid, 'TASK_CREATED', 'OPEN', :dept, :emp, :mgr, "
                        "'department_manager', :aid, '{}', :ts)"
                    ),
                    {
                        "eid": new_evt_id.hex,
                        "tid": new_task_id.hex,
                        "dept": ids["dept_id"].hex,
                        "emp": ids["emp_id"].hex,
                        "mgr": ids["mgr_id"].hex,
                        "aid": audit_e.id.hex,
                        "ts": ts_str,
                    },
                )
                tx_db.execute(
                    text(
                        "INSERT INTO notifications ("
                        "id, recipient_user_id, source_domain, request_id, event_id, "
                        "task_id, task_event_id, dedup_key, notification_type, title, "
                        "body_safe, is_read, created_at"
                        ") VALUES ("
                        ":nid, :emp, 'OPERATIONAL_TASK', NULL, NULL, :tid, :eid, "
                        ":dk, 'TASK_ASSIGNED', 'New task', 'Assigned', 0, :ts)"
                    ),
                    {
                        "nid": new_notif_id.hex,
                        "emp": ids["emp_id"].hex,
                        "tid": new_task_id.hex,
                        "eid": new_evt_id.hex,
                        "dk": f"task_event:{new_evt_id}:TASK_ASSIGNED",
                        "ts": ts_str,
                    },
                )

            run_locked_write_transaction(engine_reup, _insert_preserved_0006_task_and_notif)
        finally:
            engine_reup.dispose()

        with pytest.raises(RuntimeError, match="Unsafe downgrade blocked"):
            command.downgrade(cfg, "0005_phase5_policy_dept_scope")

        # Verify ZERO data was deleted after refused downgrade
        engine_verify = create_db_engine(db_url)
        sf_verify = create_session_factory(engine_verify)
        try:
            with sf_verify() as db:
                assert (
                    db.execute(text("SELECT COUNT(*) FROM operational_tasks")).scalar_one()
                    == 2
                )
                assert db.execute(select(func.count(Notification.id))).scalar_one() == 2
                assert AuditService.verify_chain(db).valid is True
        finally:
            engine_verify.dispose()

        # Step 6: Also prove refused downgrade when ONLY a standalone task exists (0 task notifs)
        db_file_2 = tmp_path / "phase6_mig_task_only.db"
        db_url_2 = f"sqlite:///{db_file_2.as_posix()}"
        cfg_2 = _make_alembic_config(db_url_2)
        command.upgrade(cfg_2, "0006_phase6_tasks_notif")
        engine_2 = create_db_engine(db_url_2)
        try:
            def _seed_user_and_task_only(tx_db: Session) -> None:
                now_ts = datetime.now(UTC)
                ts_str = now_ts.isoformat().replace("+00:00", "Z")
                d = Department(code="OPS", name="Operations", cost_center="CC-999")
                tx_db.add(d)
                tx_db.flush()
                u = User(
                    email="self@p6mig.example",
                    full_name="Self Task Creator",
                    password_hash="$argon2id$v=19$m=1024,t=1,p=1$c2FsdHNhbHQ$hash",
                    role=Role.EMPLOYEE.value,
                    department_id=d.id,
                )
                tx_db.add(u)
                tx_db.flush()
                tid = uuid.uuid4()
                audit_e = AuditService.record_in_tx(
                    tx_db,
                    event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                    event_type="OPERATIONAL_TASK_CREATED",
                    actor_type=AuditActorType.USER,
                    actor_id=u.id,
                    actor_role=Role.EMPLOYEE.value,
                    entity_type="operational_task",
                    entity_id=str(tid),
                    created_at=now_ts,
                )
                tx_db.execute(
                    text(
                        "INSERT INTO operational_tasks ("
                        "id, task_type, source_domain, title, description, status, priority, "
                        "origin_department_id, assigned_department_id, assigned_user_id, "
                        "created_by_user_id, version, created_at, updated_at"
                        ") VALUES ("
                        ":id, 'OPERATIONAL_TASK', 'OPERATIONS', 'Self checklist', '', "
                        "'OPEN', 'NORMAL', :dept, :dept, :uid, :uid, 1, :ts, :ts)"
                    ),
                    {"id": tid.hex, "dept": d.id.hex, "uid": u.id.hex, "ts": ts_str},
                )
                tx_db.execute(
                    text(
                        "INSERT INTO operational_task_events ("
                        "id, task_id, event_type, to_status, actor_id, actor_role, "
                        "audit_log_id, metadata_json, created_at"
                        ") VALUES ("
                        ":eid, :tid, 'TASK_CREATED', 'OPEN', :uid, 'employee', :aid, '{}', :ts)"
                    ),
                    {
                        "eid": uuid.uuid4().hex,
                        "tid": tid.hex,
                        "uid": u.id.hex,
                        "aid": audit_e.id.hex,
                        "ts": ts_str,
                    },
                )

            run_locked_write_transaction(engine_2, _seed_user_and_task_only)
            sf_2 = create_session_factory(engine_2)
            with sf_2() as db2:
                assert db2.execute(select(func.count(Notification.id))).scalar_one() == 0
                assert (
                    db2.execute(text("SELECT COUNT(*) FROM operational_tasks")).scalar_one()
                    == 1
                )
        finally:
            engine_2.dispose()

        with pytest.raises(RuntimeError, match="Unsafe downgrade blocked"):
            command.downgrade(cfg_2, "0005_phase5_policy_dept_scope")
    finally:
        if old_env is not None:
            os.environ["DATABASE_URL"] = old_env


def test_phase6_migration_0006_to_0007_hr_schema_triggers_and_safe_downgrade(
    tmp_path: Path,
) -> None:
    import os
    import uuid
    from datetime import UTC, date, datetime
    from decimal import Decimal

    import pytest
    from app.core.database import create_session_factory, run_locked_write_transaction
    from app.models.audit import AuditActorType, AuditEventCategory
    from app.models.department import Department
    from app.models.hr import (
        EmployeeProfile,
        LeaveApprovalEvent,
        LeaveBalance,
        LeaveBalanceLedger,
        LeaveRequest,
        LeaveType,
        WorkCalendarConfig,
    )
    from app.models.user import Role, User
    from app.services.audit_service import AuditService
    from sqlalchemy import func, select
    from sqlalchemy.exc import DatabaseError, IntegrityError
    from sqlalchemy.orm import Session

    db_file = tmp_path / "phase6_hr_mig.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    cfg = _make_alembic_config(db_url)

    old_env = os.environ.pop("DATABASE_URL", None)
    try:
        # Step 1: Migrate to 0006 and seed Phase 2-6 data (department, employee, audit log)
        command.upgrade(cfg, "0006_phase6_tasks_notif")
        engine_06 = create_db_engine(db_url)
        try:
            def _seed_06(tx_db: Session) -> tuple[uuid.UUID, uuid.UUID]:
                dept = Department(code="ENG", name="Engineering", cost_center="CC-100")
                tx_db.add(dept)
                tx_db.flush()
                emp = User(
                    email="emp@hr07.example",
                    full_name="Emp 07",
                    password_hash="$argon2id$v=19$m=1024,t=1,p=1$c2FsdHNhbHQ$hash",
                    role=Role.EMPLOYEE.value,
                    department_id=dept.id,
                )
                tx_db.add(emp)
                tx_db.flush()
                AuditService.record_in_tx(
                    tx_db,
                    event_category=AuditEventCategory.IDENTITY_ADMIN,
                    event_type="PRE_0007_USER_SEEDED",
                    actor_type=AuditActorType.SYSTEM,
                    actor_id=None,
                    actor_role=None,
                    entity_type="user",
                    entity_id=str(emp.id),
                )
                return dept.id, emp.id

            dept_id, emp_id = run_locked_write_transaction(engine_06, _seed_06)
        finally:
            engine_06.dispose()

        # Step 2: Upgrade 0006 -> 0007 and verify tables, triggers, indexes, and FK cleanliness
        command.upgrade(cfg, "0007_phase6_hr_leave")
        engine_07 = create_db_engine(db_url)
        try:
            with engine_07.connect() as conn:
                tables = set(inspect(conn).get_table_names())
                expected_hr = {
                    "work_calendar_configs",
                    "public_holidays",
                    "employee_profiles",
                    "leave_types",
                    "leave_policies",
                    "leave_balances",
                    "leave_balance_ledger",
                    "leave_requests",
                    "leave_request_sequences",
                    "leave_approval_events",
                }
                assert expected_hr.issubset(tables)
                assert conn.execute(text("PRAGMA foreign_key_check")).fetchall() == []

                triggers = {
                    r[0]
                    for r in conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='trigger'")
                    ).fetchall()
                }
                assert {
                    "trg_leave_balance_ledger_prevent_update",
                    "trg_leave_balance_ledger_prevent_delete",
                    "trg_leave_approval_events_prevent_update",
                    "trg_leave_approval_events_prevent_delete",
                    "trg_operational_task_events_prevent_update",
                    "trg_operational_task_events_prevent_delete",
                }.issubset(triggers)

                task_indexes = {
                    idx["name"] for idx in inspect(conn).get_indexes("operational_tasks")
                }
                assert {
                    "uq_operational_tasks_approval_step",
                    "uq_operational_tasks_creator_idem",
                    "uq_operational_tasks_leave_active",
                    "ix_operational_tasks_leave_req",
                }.issubset(task_indexes)

                notif_indexes = {idx["name"] for idx in inspect(conn).get_indexes("notifications")}
                assert "uq_notifications_recipient_dedup" in notif_indexes
        finally:
            engine_07.dispose()

        # Step 3: Clean downgrade 0007 -> 0006 (zero HR data present) preserves Phase 2-6 data
        command.downgrade(cfg, "0006_phase6_tasks_notif")
        engine_down = create_db_engine(db_url)
        sf_down = create_session_factory(engine_down)
        try:
            with engine_down.connect() as conn:
                tables_down = set(inspect(conn).get_table_names())
                assert "employee_profiles" not in tables_down
                assert "leave_requests" not in tables_down
                assert conn.execute(text("PRAGMA foreign_key_check")).fetchall() == []
            with sf_down() as db:
                assert db.execute(select(func.count(User.id))).scalar_one() == 1
                assert AuditService.verify_chain(db).valid is True
        finally:
            engine_down.dispose()

        # Step 4: Re-upgrade cleanly to 0007, insert HR data + hr_officer, test triggers & refusal
        command.upgrade(cfg, "0007_phase6_hr_leave")
        engine_reup = create_db_engine(db_url)
        try:
            def _seed_hr_and_check_immutability(tx_db: Session) -> None:
                now = datetime.now(UTC)
                hr_user = User(
                    email="hr@hr07.example",
                    full_name="HR Officer",
                    password_hash="$argon2id$v=19$m=1024,t=1,p=1$c2FsdHNhbHQ$hash",
                    role=Role.HR_OFFICER.value,
                    department_id=dept_id,
                )
                cal = WorkCalendarConfig(
                    code="TR_STD",
                    name="Standard Mon-Fri",
                    weekend_days_json="[5,6]",
                    is_default=True,
                    is_active=True,
                )
                lt = LeaveType(
                    code="ANNUAL",
                    name_tr="Yıllık İzin",
                    name_en="Annual Leave",
                    is_paid=True,
                    deducts_from_balance=True,
                    requires_second_approval=True,
                    second_approval_role=Role.HR_OFFICER.value,
                )
                tx_db.add_all([hr_user, cal, lt])
                tx_db.flush()

                profile = EmployeeProfile(
                    user_id=emp_id,
                    employee_number="EMP-0001",
                    manager_user_id=None,
                    calendar_code=cal.code,
                    job_title="Software Engineer",
                    hire_date=date(2024, 1, 10),
                )
                bal = LeaveBalance(
                    employee_user_id=emp_id,
                    leave_type_id=lt.id,
                    accrual_year=2026,
                    entitled_days=Decimal("14.00"),
                )
                lreq = LeaveRequest(
                    request_number="LR-2026-000001",
                    employee_user_id=emp_id,
                    department_id=dept_id,
                    leave_type_id=lt.id,
                    accrual_year=2026,
                    start_date=date(2026, 6, 1),
                    end_date=date(2026, 6, 3),
                    requested_days=Decimal("3.00"),
                )
                tx_db.add_all([profile, bal, lreq])
                tx_db.flush()

                audit_entry = AuditService.record_in_tx(
                    tx_db,
                    event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                    event_type="HR_MIGRATION_TEST_LEDGER",
                    actor_type=AuditActorType.USER,
                    actor_id=hr_user.id,
                    actor_role=Role.HR_OFFICER.value,
                    entity_type="leave_request",
                    entity_id=str(lreq.id),
                    created_at=now,
                )
                tx_db.add(
                    LeaveBalanceLedger(
                        balance_id=bal.id,
                        leave_request_id=lreq.id,
                        entry_type="ACCRUAL_GRANT",
                        delta_entitled=Decimal("14.00"),
                        actor_id=hr_user.id,
                        actor_role=Role.HR_OFFICER.value,
                        audit_log_id=audit_entry.id,
                        reason_safe="Annual grant",
                        created_at=now,
                    )
                )
                tx_db.add(
                    LeaveApprovalEvent(
                        leave_request_id=lreq.id,
                        event_type="CREATED",
                        from_status=None,
                        to_status="DRAFT",
                        actor_id=emp_id,
                        actor_role=Role.EMPLOYEE.value,
                        audit_log_id=audit_entry.id,
                        created_at=now,
                    )
                )
                tx_db.flush()

            run_locked_write_transaction(engine_reup, _seed_hr_and_check_immutability)

            # Verify append-only triggers block UPDATE & DELETE on both HR audit tables
            for sql_stmt in (
                "UPDATE leave_balance_ledger SET actor_role = 'tampered'",
                "DELETE FROM leave_balance_ledger",
                "UPDATE leave_approval_events SET actor_role = 'tampered'",
                "DELETE FROM leave_approval_events",
            ):
                with engine_reup.begin() as conn, pytest.raises(
                    (DatabaseError, IntegrityError)
                ):
                    conn.execute(text(sql_stmt))
        finally:
            engine_reup.dispose()

        # Step 5: Unsafe downgrade MUST refuse loudly and leave ALL HR rows intact
        with pytest.raises(RuntimeError, match="Unsafe downgrade blocked"):
            command.downgrade(cfg, "0006_phase6_tasks_notif")

        engine_verify = create_db_engine(db_url)
        sf_verify = create_session_factory(engine_verify)
        try:
            with sf_verify() as db:
                assert db.execute(select(func.count(User.id))).scalar_one() == 2
                assert db.execute(select(func.count(EmployeeProfile.id))).scalar_one() == 1
                assert db.execute(select(func.count(LeaveRequest.id))).scalar_one() == 1
                assert db.execute(select(func.count(LeaveBalanceLedger.id))).scalar_one() == 1
                assert db.execute(select(func.count(LeaveApprovalEvent.id))).scalar_one() == 1
                assert AuditService.verify_chain(db).valid is True
        finally:
            engine_verify.dispose()

        # Step 6: Also prove unsafe downgrade refusal when ONLY HR data (no hr_officer) exists
        db_file_2 = tmp_path / "phase6_hr_data_only.db"
        db_url_2 = f"sqlite:///{db_file_2.as_posix()}"
        cfg_2 = _make_alembic_config(db_url_2)
        command.upgrade(cfg_2, "0007_phase6_hr_leave")
        engine_2 = create_db_engine(db_url_2)
        try:
            def _seed_cal_only(tx_db: Session) -> None:
                tx_db.add(
                    WorkCalendarConfig(
                        code="ONLY_CAL",
                        name="Only Calendar",
                        weekend_days_json="[5,6]",
                    )
                )
                tx_db.flush()

            run_locked_write_transaction(engine_2, _seed_cal_only)
        finally:
            engine_2.dispose()

        with pytest.raises(RuntimeError, match="Unsafe downgrade blocked"):
            command.downgrade(cfg_2, "0006_phase6_tasks_notif")
    finally:
        if old_env is not None:
            os.environ["DATABASE_URL"] = old_env
