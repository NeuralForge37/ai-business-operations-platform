"""Live PostgreSQL integration tests (requires isolated POSTGRES_TEST_URL).

These tests ONLY execute when `POSTGRES_TEST_URL` points to an isolated PostgreSQL
test database. They are explicitly skipped (never faked or mocked as passing) when
no live PostgreSQL server is available in the current environment.
"""

from __future__ import annotations

import io
import os
import threading
import uuid
from collections.abc import Generator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from app.core.authorization import CurrentUser
from app.core.database import (
    create_db_engine,
    create_session_factory,
    is_postgresql_url,
    normalize_database_url,
    run_locked_write_transaction,
)
from app.core.exceptions import ConflictError, UnauthorizedError
from app.main import create_app
from app.models.ai import AIJobType
from app.models.approval import ApprovalDecisionType
from app.models.audit import AuditActorType, AuditEventCategory
from app.models.department import Department
from app.models.hr import AccrualMode
from app.models.procurement import (
    CurrencyCode,
    DepartmentBudget,
    FXRate,
    PolicyRule,
    PolicyRuleType,
    Vendor,
    VendorStatus,
)
from app.models.user import Role, User
from app.schemas.ai_jobs import AIJobEnqueueRequest
from app.schemas.approval import ApprovalDecisionCreateRequest
from app.schemas.hr import (
    EmployeeProfileCreateRequest,
    LeaveAccrualRunRequest,
    LeaveDecisionAction,
    LeavePolicyCreateRequest,
    LeaveRequestCancelRequest,
    LeaveRequestCreateRequest,
    LeaveRequestDecisionRequest,
    LeaveRequestSubmitRequest,
    LeaveTypeCreateRequest,
    WorkCalendarCreateRequest,
)
from app.schemas.procurement import PurchaseRequestCreateRequest, PurchaseRequestItemInput
from app.services.audit_service import AuditService
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from sqlalchemy import Engine, inspect, select, text
from sqlalchemy.exc import DatabaseError
from sqlalchemy.orm import Session

from tests.conftest import (
    TEST_VALID_PASSWORD,
    login_as,
    make_test_settings,
    run_alembic_upgrade,
    seed_world,
)

_LIVE_PG_URL = os.environ.get("POSTGRES_TEST_URL", "").strip()

pytestmark = pytest.mark.skipif(
    not _LIVE_PG_URL,
    reason=(
        "Live PostgreSQL server is not configured in this environment "
        "(set POSTGRES_TEST_URL to an isolated test database to run)."
    ),
)


def _assert_safe_isolated_pg_test_url(raw_url: str) -> str:
    if not is_postgresql_url(raw_url):
        raise RuntimeError("POSTGRES_TEST_URL must be a PostgreSQL URL.")
    parsed = urlsplit(raw_url)
    db_name = parsed.path.lstrip("/").lower()
    allow_override = os.environ.get("ALLOW_NON_TEST_POSTGRES_DB") == "1"
    if "test" not in db_name and not allow_override:
        raise RuntimeError(
            f"Refusing to run destructive test migrations on non-test DB {db_name!r}. "
            "Database name must contain 'test'."
        )
    return normalize_database_url(raw_url)


def _reset_public_schema(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))


def _quote_pdf_bytes(tag: str) -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue() + f"\n% {tag}".encode("ascii")


def _next_future_monday(min_days_ahead: int = 30) -> date:
    candidate = datetime.now(UTC).date() + timedelta(days=min_days_ahead)
    days_until_monday = (7 - candidate.weekday()) % 7
    monday = candidate + timedelta(days=days_until_monday)
    # Keep Monday + Tuesday inside the same calendar year
    if monday.month == 12 and monday.day >= 30:
        return date(monday.year + 1, 1, 5) + timedelta(
            days=(7 - date(monday.year + 1, 1, 5).weekday()) % 7
        )
    return monday


@pytest.fixture
def pg_app(tmp_path: Path) -> Generator[FastAPI, None, None]:
    pg_url = _assert_safe_isolated_pg_test_url(_LIVE_PG_URL)
    admin_engine = create_db_engine(pg_url)
    try:
        _reset_public_schema(admin_engine)
    finally:
        admin_engine.dispose()

    run_alembic_upgrade(pg_url)
    app = create_app(
        make_test_settings(
            pg_url,
            upload_storage_dir=str(tmp_path / "pg_uploads"),
        )
    )
    try:
        yield app
    finally:
        app.state.container.engine.dispose()


def _to_current_user(user: User) -> CurrentUser:
    return CurrentUser(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        role=Role(user.role),
        department_id=user.department_id,
        token_version=user.token_version,
        is_active=user.is_active,
    )


def test_pg_live_alembic_heads_and_full_upgrade_0001_to_0007(pg_app: FastAPI) -> None:
    backend_dir = Path(__file__).resolve().parents[2]
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    assert script.get_heads() == ["0007_phase6_hr_leave"]

    engine = pg_app.state.container.engine
    assert engine.dialect.name == "postgresql"
    with engine.connect() as conn:
        pg_version = str(conn.execute(text("SELECT version()")).scalar_one())
        assert "PostgreSQL" in pg_version

        tables = set(inspect(conn).get_table_names())
        assert {
            "departments",
            "users",
            "refresh_sessions",
            "audit_chain_state",
            "audit_logs",
            "purchase_requests",
            "department_budgets",
            "approval_workflows",
            "approval_decisions",
            "ai_analysis_jobs",
            "policy_chunks",
            "operational_tasks",
            "operational_task_events",
            "employee_profiles",
            "leave_balances",
            "leave_balance_ledger",
            "leave_requests",
        }.issubset(tables)

        rev = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        assert rev == "0007_phase6_hr_leave"

        # Verify GIN tsvector index from 0005 exists on PostgreSQL
        idx_exists = conn.execute(
            text(
                "SELECT count(*) FROM pg_indexes "
                "WHERE indexname = 'ix_policy_chunks_search_tsvector'"
            )
        ).scalar_one()
        assert int(idx_exists) == 1

    # Dispose pooled app connections before downgrade to avoid lingering locks on PostgreSQL
    engine.dispose()

    pg_url = _assert_safe_isolated_pg_test_url(_LIVE_PG_URL)
    cfg.set_main_option("sqlalchemy.url", pg_url)
    old_env = os.environ.pop("DATABASE_URL", None)
    try:
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")
    finally:
        if old_env is not None:
            os.environ["DATABASE_URL"] = old_env

    verify_engine = create_db_engine(pg_url)
    try:
        with verify_engine.connect() as conn:
            rev_after: str = conn.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            assert rev_after == "0007_phase6_hr_leave"
    finally:
        verify_engine.dispose()


def test_pg_live_exact_decimal_precision(pg_app: FastAPI) -> None:
    world = seed_world(pg_app)
    engine = pg_app.state.container.engine

    def _insert(tx_db: Session) -> tuple[uuid.UUID, uuid.UUID]:
        fx = FXRate(
            from_currency=CurrencyCode.USD.value,
            to_currency=CurrencyCode.TRY.value,
            rate=Decimal("34.123456"),
            effective_date=date(2026, 6, 1),
            source="TCMB",
            created_by=world.finance.id,
        )
        budget = DepartmentBudget(
            department_id=world.dept_eng.id,
            fiscal_year=2026,
            fiscal_quarter=2,
            category="IT_EQUIPMENT",
            currency=CurrencyCode.TRY.value,
            allocated_amount=Decimal("123456.78"),
            committed_amount=Decimal("0.01"),
            spent_amount=Decimal("0.00"),
            version=1,
        )
        tx_db.add_all([fx, budget])
        tx_db.flush()
        return fx.id, budget.id

    fx_id, budget_id = run_locked_write_transaction(engine, _insert)
    sf = create_session_factory(engine)
    with sf() as db:
        fx_row = db.execute(select(FXRate).where(FXRate.id == fx_id)).scalar_one()
        b_row = db.execute(
            select(DepartmentBudget).where(DepartmentBudget.id == budget_id)
        ).scalar_one()
        assert isinstance(fx_row.rate, Decimal)
        assert fx_row.rate == Decimal("34.123456")
        assert isinstance(b_row.allocated_amount, Decimal)
        assert b_row.allocated_amount == Decimal("123456.78")
        assert b_row.committed_amount == Decimal("0.01")


def test_pg_live_audit_hash_chain_and_append_only_triggers(pg_app: FastAPI) -> None:
    world = seed_world(pg_app)
    engine = pg_app.state.container.engine
    sf = create_session_factory(engine)

    with sf() as db:
        res = AuditService.verify_chain(db)
        assert res.valid is True
        assert res.checked_count >= 1

    # Verify PostgreSQL BEFORE UPDATE OR DELETE trigger blocks tampering
    with pytest.raises(DatabaseError), engine.begin() as conn:
        conn.execute(
            text("UPDATE audit_logs SET event_type = 'TAMPERED' WHERE sequence_no = 1")
        )

    with pytest.raises(DatabaseError), engine.begin() as conn:
        conn.execute(text("DELETE FROM audit_logs WHERE sequence_no = 1"))

    # Concurrent appends across 4 separate PostgreSQL connections must produce gapless chain
    errors: list[Exception] = []
    barrier = threading.Barrier(4)

    def _append(worker_idx: int) -> None:
        try:
            barrier.wait(timeout=10)
            for i in range(3):
                AuditService.record_security_event(
                    engine,
                    event_category=AuditEventCategory.AUTH_SECURITY,
                    event_type="PG_CONCURRENT_TEST",
                    actor_type=AuditActorType.USER,
                    actor_id=world.admin.id,
                    actor_role=world.admin.role,
                    entity_type="test",
                    entity_id=f"w{worker_idx}-{i}",
                )
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_append, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not errors
    with sf() as db:
        verify_after = AuditService.verify_chain(db)
        assert verify_after.valid is True
        assert verify_after.checked_count >= 13


def test_pg_live_approval_and_budget_concurrency(pg_app: FastAPI) -> None:
    world = seed_world(pg_app)
    container = pg_app.state.container
    engine = container.engine
    today = datetime.now(UTC).date()
    quarter = ((today.month - 1) // 3) + 1
    valid_until = (today + timedelta(days=30)).isoformat()

    def _seed_budget_and_vendor(tx_db: Session) -> tuple[uuid.UUID, uuid.UUID]:
        vendor = Vendor(
            name="PG Vendor Ltd",
            tax_id="1122334455",
            status=VendorStatus.APPROVED.value,
            default_currency=CurrencyCode.TRY.value,
            created_by=world.procurement.id,
        )
        budget = DepartmentBudget(
            department_id=world.dept_eng.id,
            fiscal_year=today.year,
            fiscal_quarter=quarter,
            category="IT_EQUIPMENT",
            currency=CurrencyCode.TRY.value,
            allocated_amount=Decimal("10000.00"),
            committed_amount=Decimal("0.00"),
            spent_amount=Decimal("0.00"),
            version=1,
        )
        rule = PolicyRule(
            rule_code="QUOTE_THRESHOLDS",
            name="Quotes",
            version=1,
            rule_type=PolicyRuleType.QUOTE_THRESHOLDS.value,
            config_json='{"quote_tier_1_max":"25000.00","quote_tier_2_max":"100000.00"}',
            is_active=True,
            updated_by=world.admin.id,
        )
        tx_db.add_all([vendor, budget, rule])
        tx_db.flush()
        return vendor.id, budget.id

    vendor_id, budget_id = run_locked_write_transaction(engine, _seed_budget_and_vendor)
    emp_actor = _to_current_user(world.employee_eng)
    mgr_actor = _to_current_user(world.manager_eng)

    step_ids: list[tuple[uuid.UUID, int]] = []
    with TestClient(pg_app) as client:
        emp_tok, _ = login_as(client, world.employee_eng.email)
        for idx in range(2):
            req = container.request_service.create_request(
                actor=emp_actor,
                payload=PurchaseRequestCreateRequest(
                    title=f"PG Concurrent Request {idx}",
                    description="Testing PostgreSQL budget row lock serialization.",
                    category="IT_EQUIPMENT",
                    currency=CurrencyCode.TRY,
                    declared_amount=Decimal("7000.00"),
                    vendor_id=vendor_id,
                    fiscal_year=today.year,
                    fiscal_quarter=quarter,
                    items=[
                        PurchaseRequestItemInput(
                            description="Server RAM",
                            quantity=Decimal("1.000"),
                            unit="unit",
                            unit_price=Decimal("7000.00"),
                            tax_rate=Decimal("0.0000"),
                        )
                    ],
                ),
                client_ip="127.0.0.1",
            )
            upload_resp = client.post(
                f"/api/v1/requests/{req.id}/documents",
                headers={"Authorization": f"Bearer {emp_tok}"},
                files={
                    "file": (
                        f"quote-{idx}.pdf",
                        _quote_pdf_bytes(f"pg-quote-{req.id}-{idx}"),
                        "application/pdf",
                    )
                },
                data={
                    "doc_type": "QUOTE",
                    "document_number": f"PGQ-{idx}-{uuid.uuid4().hex[:6]}",
                    "document_amount": "7000.00",
                    "document_currency": "TRY",
                    "valid_until": valid_until,
                },
            )
            assert upload_resp.status_code == 201, upload_resp.text

            req_after_upload = client.get(
                f"/api/v1/requests/{req.id}",
                headers={"Authorization": f"Bearer {emp_tok}"},
            )
            assert req_after_upload.status_code == 200, req_after_upload.text
            current_version = int(req_after_upload.json()["version"])

            eval_res = container.evaluation_service.evaluate_request(
                actor=emp_actor,
                request_id=req.id,
                expected_version=current_version,
                client_ip="127.0.0.1",
            )
            assert eval_res.has_blocking_findings is False

            submitted = container.approval_service.submit_request(
                actor=emp_actor,
                request_id=req.id,
                expected_version=eval_res.request_version,
                idempotency_key=f"pg-sub-{idx}-{uuid.uuid4().hex[:8]}",
                client_ip="127.0.0.1",
            )
            step_ids.append((submitted.workflow.steps[0].id, submitted.version))

    outcomes: list[str] = []
    outcomes_lock = threading.Lock()
    barrier = threading.Barrier(2)

    def _decide(step_id: uuid.UUID, req_ver: int, idx: int) -> None:
        barrier.wait(timeout=10)
        try:
            container.approval_service.decide_step(
                actor=mgr_actor,
                step_id=step_id,
                payload=ApprovalDecisionCreateRequest(
                    decision=ApprovalDecisionType.APPROVE,
                    reason="Concurrent PostgreSQL approval check",
                    expected_request_version=req_ver,
                ),
                idempotency_key=f"pg-dec-{idx}-{uuid.uuid4().hex[:8]}",
                client_ip="127.0.0.1",
            )
            with outcomes_lock:
                outcomes.append("APPROVED")
        except ConflictError as exc:
            with outcomes_lock:
                outcomes.append(exc.error_code)

    t1 = threading.Thread(target=_decide, args=(step_ids[0][0], step_ids[0][1], 0))
    t2 = threading.Thread(target=_decide, args=(step_ids[1][0], step_ids[1][1], 1))
    t1.start()
    t2.start()
    t1.join(timeout=30)
    t2.join(timeout=30)

    assert sorted(outcomes) == ["APPROVED", "BUDGET_EXHAUSTED_ON_APPROVAL"]
    sf = create_session_factory(engine)
    with sf() as db:
        budget = db.execute(
            select(DepartmentBudget).where(DepartmentBudget.id == budget_id)
        ).scalar_one()
        assert budget.committed_amount == Decimal("7000.00")

    # Verify PostgreSQL approval_decisions / approval_events immutability triggers
    with pytest.raises(DatabaseError), engine.begin() as conn:
        conn.execute(text("DELETE FROM approval_decisions"))
    with pytest.raises(DatabaseError), engine.begin() as conn:
        conn.execute(text("DELETE FROM approval_events"))


def test_pg_live_hr_leave_reservation_commit_refund_and_ledger_immutability(
    pg_app: FastAPI,
) -> None:
    world = seed_world(pg_app)
    container = pg_app.state.container
    engine = container.engine

    def _add_hr_user(tx_db: Session) -> User:
        dept_hr = Department(code="HR", name="Human Resources", cost_center="CC-400")
        tx_db.add(dept_hr)
        tx_db.flush()
        hr_u = User(
            id=uuid.uuid4(),
            email="hr.pg@corp-test.example",
            full_name="HR PG",
            password_hash=container.password_service.hash_password(TEST_VALID_PASSWORD),
            role=Role.HR_OFFICER.value,
            department_id=dept_hr.id,
            is_active=True,
            token_version=1,
        )
        tx_db.add(hr_u)
        tx_db.flush()
        return hr_u

    hr_user = run_locked_write_transaction(engine, _add_hr_user)
    hr_actor = _to_current_user(hr_user)
    emp_actor = _to_current_user(world.employee_eng)
    mgr_actor = _to_current_user(world.manager_eng)

    pol_svc = container.leave_policy_service
    prof_svc = container.hr_profile_service

    pol_svc.create_work_calendar(
        actor=hr_actor,
        payload=WorkCalendarCreateRequest(
            code="TR_STD", name="Standard Mon-Fri", weekend_days=[5, 6], is_default=True
        ),
        client_ip="127.0.0.1",
    )
    annual = pol_svc.create_leave_type(
        actor=hr_actor,
        payload=LeaveTypeCreateRequest(
            code="ANNUAL",
            name_tr="Yıllık İzin",
            name_en="Annual Leave",
            deducts_from_balance=True,
            requires_second_approval=True,
            second_approval_role=Role.HR_OFFICER,
            allow_half_day=True,
        ),
        client_ip="127.0.0.1",
    )
    pol_svc.create_leave_policy(
        actor=hr_actor,
        payload=LeavePolicyCreateRequest(
            policy_code="POL_ANNUAL_PG",
            leave_type_id=annual.id,
            min_tenure_months=0,
            max_tenure_months=None,
            annual_entitlement_days=Decimal("14.00"),
            carryover_cap_days=Decimal("0.00"),
            accrual_mode=AccrualMode.ANNUAL_GRANT,
            effective_from=date(2024, 1, 1),
            reason="PostgreSQL live test policy",
        ),
        client_ip="127.0.0.1",
    )

    prof_svc.create_employee_profile(
        actor=hr_actor,
        payload=EmployeeProfileCreateRequest(
            user_id=world.manager_eng.id,
            employee_number="EMP-PG-MGR1",
            calendar_code="TR_STD",
            job_title="Eng Manager",
            hire_date=date(2022, 1, 1),
        ),
        client_ip="127.0.0.1",
    )
    prof_svc.create_employee_profile(
        actor=hr_actor,
        payload=EmployeeProfileCreateRequest(
            user_id=world.employee_eng.id,
            employee_number="EMP-PG-001",
            manager_user_id=world.manager_eng.id,
            calendar_code="TR_STD",
            job_title="Engineer",
            hire_date=date(2024, 1, 1),
        ),
        client_ip="127.0.0.1",
    )

    start_d = _next_future_monday(30)
    end_d = start_d + timedelta(days=1)  # Tuesday -> 2 working days
    accrual_year = start_d.year

    pol_svc.run_leave_accrual(
        actor=hr_actor,
        payload=LeaveAccrualRunRequest(
            employee_user_id=world.employee_eng.id,
            leave_type_id=annual.id,
            accrual_year=accrual_year,
            as_of_date=date(accrual_year, 1, 15),
            reason="PG live accrual test",
        ),
        idempotency_key=f"pg-acc-{uuid.uuid4().hex[:8]}",
        client_ip="127.0.0.1",
    )

    draft = container.leave_workflow_service.create_leave_request(
        actor=emp_actor,
        payload=LeaveRequestCreateRequest(
            leave_type_id=annual.id,
            start_date=start_d,
            end_date=end_d,
            start_half_day=False,
            end_half_day=False,
            reason="PostgreSQL leave lifecycle test",
        ),
        idempotency_key=f"pg-lv-cr-{uuid.uuid4().hex[:8]}",
        client_ip="127.0.0.1",
    )
    submitted = container.leave_workflow_service.submit_leave_request(
        actor=emp_actor,
        leave_request_id=draft.id,
        payload=LeaveRequestSubmitRequest(expected_version=draft.version),
        idempotency_key=f"pg-lv-sb-{uuid.uuid4().hex[:8]}",
        client_ip="127.0.0.1",
        today_override=start_d - timedelta(days=15),
    )
    after_mgr = container.leave_workflow_service.decide_leave_request(
        actor=mgr_actor,
        leave_request_id=submitted.id,
        payload=LeaveRequestDecisionRequest(
            decision=LeaveDecisionAction.APPROVE,
            expected_version=submitted.version,
            comment="Manager OK",
        ),
        idempotency_key=f"pg-lv-mg-{uuid.uuid4().hex[:8]}",
        client_ip="127.0.0.1",
    )
    approved = container.leave_workflow_service.decide_leave_request(
        actor=hr_actor,
        leave_request_id=after_mgr.id,
        payload=LeaveRequestDecisionRequest(
            decision=LeaveDecisionAction.APPROVE,
            expected_version=after_mgr.version,
            comment="HR OK",
        ),
        idempotency_key=f"pg-lv-hr-{uuid.uuid4().hex[:8]}",
        client_ip="127.0.0.1",
    )
    assert approved.status == "APPROVED"

    cancelled = container.leave_workflow_service.cancel_leave_request(
        actor=hr_actor,
        leave_request_id=approved.id,
        payload=LeaveRequestCancelRequest(
            expected_version=approved.version,
            reason="Refund verification on PostgreSQL",
        ),
        idempotency_key=f"pg-lv-cn-{uuid.uuid4().hex[:8]}",
        client_ip="127.0.0.1",
        today_override=start_d - timedelta(days=10),
    )
    assert cancelled.balance_refunded is True
    assert cancelled.balance_refunded_days == Decimal("2.00")

    with pytest.raises(DatabaseError), engine.begin() as conn:
        conn.execute(text("DELETE FROM leave_balance_ledger"))
    with pytest.raises(DatabaseError), engine.begin() as conn:
        conn.execute(text("DELETE FROM leave_approval_events"))


def test_pg_live_ai_job_queue_skip_locked_and_refresh_concurrency(pg_app: FastAPI) -> None:
    world = seed_world(pg_app)
    container = pg_app.state.container
    emp_actor = _to_current_user(world.employee_eng)

    # Create two purchase requests and enqueue 2 REQUEST_SUMMARY jobs
    for idx in range(2):
        req = container.request_service.create_request(
            actor=emp_actor,
            payload=PurchaseRequestCreateRequest(
                title=f"PG AI Queue Request {idx}",
                description="Testing FOR UPDATE SKIP LOCKED claim on PostgreSQL.",
                category="IT_EQUIPMENT",
                currency=CurrencyCode.TRY,
                declared_amount=Decimal("2000.00"),
                fiscal_year=2026,
                fiscal_quarter=2,
                items=[
                    PurchaseRequestItemInput(
                        description="Monitor",
                        quantity=Decimal("1.000"),
                        unit="unit",
                        unit_price=Decimal("2000.00"),
                        tax_rate=Decimal("0.0000"),
                    )
                ],
            ),
            client_ip="127.0.0.1",
        )
        container.ai_job_queue_service.enqueue_job(
            emp_actor,
            payload=AIJobEnqueueRequest(
                job_type=AIJobType.REQUEST_SUMMARY,
                request_id=req.id,
                idempotency_key=f"pg-ai-{idx}-{uuid.uuid4().hex[:8]}",
            ),
            client_ip="127.0.0.1",
        )

    claimed_jobs: list[tuple[uuid.UUID, int, str]] = []
    claim_lock = threading.Lock()
    barrier = threading.Barrier(2)

    def _claim(worker_name: str) -> None:
        barrier.wait(timeout=10)
        job = container.ai_job_queue_service.claim_next_job(worker_id=worker_name)
        if job is not None:
            with claim_lock:
                claimed_jobs.append((job.id, job.lease_generation, worker_name))

    t1 = threading.Thread(target=_claim, args=("pg-worker-1",))
    t2 = threading.Thread(target=_claim, args=("pg-worker-2",))
    t1.start()
    t2.start()
    t1.join(timeout=30)
    t2.join(timeout=30)
    assert len(claimed_jobs) == 2
    assert len({j[0] for j in claimed_jobs}) == 2

    # Verify fencing rejects stale lease_generation on PostgreSQL
    first_job_id, first_gen, first_owner = claimed_jobs[0]
    with pytest.raises(ConflictError):
        container.ai_job_queue_service.heartbeat_job(
            job_id=first_job_id,
            worker_id=first_owner,
            lease_generation=first_gen + 99,
        )

    # Concurrent refresh rotation with same token -> strictly 1 succeeds, 1 detects reuse
    login_res = container.auth_service.login(
        email=world.employee_eng.email,
        password=TEST_VALID_PASSWORD,
        client_ip="127.0.0.1",
        user_agent="pg-test",
    )
    refresh_outcomes: list[str] = []
    ref_lock = threading.Lock()
    ref_barrier = threading.Barrier(2)

    def _refresh() -> None:
        ref_barrier.wait(timeout=10)
        try:
            container.auth_service.refresh(
                raw_refresh_token=login_res.refresh_token,
                csrf_cookie=login_res.csrf_token,
                csrf_header=login_res.csrf_token,
                origin_header="http://localhost:5173",
                client_ip="127.0.0.1",
                user_agent="pg-test",
            )
            with ref_lock:
                refresh_outcomes.append("OK")
        except UnauthorizedError as exc:
            with ref_lock:
                refresh_outcomes.append(exc.error_code)

    r1 = threading.Thread(target=_refresh)
    r2 = threading.Thread(target=_refresh)
    r1.start()
    r2.start()
    r1.join(timeout=30)
    r2.join(timeout=30)
    assert sorted(refresh_outcomes) == ["OK", "REFRESH_TOKEN_REUSED"]
