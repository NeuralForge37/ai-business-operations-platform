"""Unit tests for AI job state machine, backoff, redaction, RBAC, and PostgreSQL SQL."""

from __future__ import annotations

import ast
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from app.core.authorization import (
    CurrentUser,
    assert_can_cancel_ai_job,
    assert_can_read_ai_job,
    assert_can_trigger_ai_job,
)
from app.core.exceptions import (
    ConflictError,
    ForbiddenError,
    UnauthorizedError,
    ValidationDomainError,
)
from app.models.ai import AIJobStatus, AIJobType
from app.models.user import Role
from app.schemas.ai_jobs import AIJobCancelRequest, AIJobEnqueueRequest
from app.services.ai_job_queue import (
    ALLOWED_JOB_TRANSITIONS,
    RUNNING_JOB_STATUSES,
    TERMINAL_JOB_STATUSES,
    build_claim_next_job_stmt,
    build_lock_job_by_id_stmt,
    build_reap_expired_jobs_stmt,
    compute_retry_backoff_seconds,
    initial_running_status_for_job_type,
    sanitize_job_error_code,
    sanitize_job_error_detail,
    validate_job_transition,
)
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql, sqlite


def _actor(
    *,
    role: Role,
    dept_id: uuid.UUID,
    user_id: uuid.UUID | None = None,
    is_active: bool = True,
) -> CurrentUser:
    return CurrentUser(
        id=user_id or uuid.uuid4(),
        email="actor@example.com",
        full_name="Test Actor",
        role=role,
        department_id=dept_id,
        token_version=1,
        is_active=is_active,
    )


def test_job_state_transition_matrix_and_initial_stages() -> None:
    assert initial_running_status_for_job_type(AIJobType.DOCUMENT_ANALYSIS) == (
        AIJobStatus.EXTRACTING_TEXT.value
    )
    assert initial_running_status_for_job_type(AIJobType.REQUEST_SUMMARY) == (
        AIJobStatus.RUNNING_AI.value
    )
    with pytest.raises(ValidationDomainError) as bad_type_exc:
        initial_running_status_for_job_type("UNKNOWN_TYPE")
    assert bad_type_exc.value.error_code == "INVALID_JOB_TYPE"

    for source, targets in ALLOWED_JOB_TRANSITIONS.items():
        for target in targets:
            validate_job_transition(source, target)

    # All terminal states strictly block every outgoing transition
    for term in TERMINAL_JOB_STATUSES:
        for dst in AIJobStatus:
            with pytest.raises(ConflictError) as exc:
                validate_job_transition(term, dst.value)
            assert exc.value.error_code == "INVALID_JOB_STATE_TRANSITION"

    # Invalid direct QUEUED shortcuts are blocked
    for forbidden_from_queued in (
        AIJobStatus.COMPLETED.value,
        AIJobStatus.FAILED.value,
        AIJobStatus.TIMED_OUT.value,
        AIJobStatus.STALE.value,
        AIJobStatus.VALIDATING.value,
    ):
        with pytest.raises(ConflictError) as exc:
            validate_job_transition(AIJobStatus.QUEUED.value, forbidden_from_queued)
        assert exc.value.error_code == "INVALID_JOB_STATE_TRANSITION"

    for running in RUNNING_JOB_STATUSES:
        assert AIJobStatus.QUEUED.value in ALLOWED_JOB_TRANSITIONS[running]
        assert AIJobStatus.COMPLETED.value in ALLOWED_JOB_TRANSITIONS[running]
        assert AIJobStatus.CANCELLED.value in ALLOWED_JOB_TRANSITIONS[running]


def test_deterministic_retry_backoff_calculation() -> None:
    d1 = compute_retry_backoff_seconds(1, base_delay_sec=6.0, max_delay_sec=20.0)
    d2 = compute_retry_backoff_seconds(2, base_delay_sec=6.0, max_delay_sec=20.0)
    d3 = compute_retry_backoff_seconds(3, base_delay_sec=6.0, max_delay_sec=20.0)
    d4 = compute_retry_backoff_seconds(4, base_delay_sec=6.0, max_delay_sec=20.0)

    assert d1 == 6.0
    assert d2 == 12.0
    assert d3 == 20.0
    assert d4 == 20.0
    assert compute_retry_backoff_seconds(2, base_delay_sec=6.0, max_delay_sec=20.0) == d2

    with pytest.raises(ValueError, match="positive"):
        compute_retry_backoff_seconds(1, base_delay_sec=0.0, max_delay_sec=10.0)


def test_error_detail_and_error_code_redaction_strips_secrets_pii_and_paths() -> None:
    raw = (
        "Failed reading C:\\Users\\admin\\secrets\\doc.pdf and /var/app/keys/cert.pem; "
        "Bearer abcdefghijklmnop sk-proj-1234567890abcdef1234567890 "
        "AIzaSyDummyKeyValue123456789012345 "
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig12345 "
        "TCKN: 12345678901 IBAN TR330006100519786457841326 "
        "contact alice.smith@corp.example +90 555 123 45 67"
    )
    sanitized = sanitize_job_error_detail(raw)
    assert sanitized is not None
    assert len(sanitized) <= 240
    for forbidden in (
        "C:\\Users",
        "/var/app",
        "abcdefghijklmnop",
        "sk-proj-1234567890",
        "AIzaSyDummyKeyValue",
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
        "12345678901",
        "TR330006100519786457841326",
        "alice.smith@corp.example",
        "555 123 45 67",
    ):
        assert forbidden not in sanitized

    assert sanitize_job_error_detail("   ") is None
    assert sanitize_job_error_detail(None) is None
    assert sanitize_job_error_code("provider-timeout 502!") == "PROVIDER_TIMEOUT_502"
    assert sanitize_job_error_code("!!!") == "AI_JOB_FAILED"
    assert sanitize_job_error_code(None, default="WORKER_ERR") == "WORKER_ERR"


def test_postgresql_and_sqlite_sql_dialect_compilation() -> None:
    pg_dialect = postgresql.dialect()
    sqlite_dialect = sqlite.dialect()
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    sample_id = uuid.uuid4()

    claim_pg = str(
        build_claim_next_job_stmt(
            now=now,
            dialect_name="postgresql",
            job_type=AIJobType.DOCUMENT_ANALYSIS,
        ).compile(dialect=pg_dialect)
    )
    assert "FOR UPDATE SKIP LOCKED" in claim_pg
    assert "ORDER BY ai_analysis_jobs.created_at ASC, ai_analysis_jobs.id ASC" in claim_pg
    assert "LIMIT" in claim_pg
    assert "ai_analysis_jobs.cancel_requested IS false" in claim_pg
    assert "ai_analysis_jobs.attempt_count < ai_analysis_jobs.max_attempts" in claim_pg

    claim_sqlite = str(
        build_claim_next_job_stmt(
            now=now,
            dialect_name="sqlite",
            job_type=None,
        ).compile(dialect=sqlite_dialect)
    )
    assert "FOR UPDATE" not in claim_sqlite
    assert "ORDER BY ai_analysis_jobs.created_at ASC, ai_analysis_jobs.id ASC" in claim_sqlite

    lock_pg = str(
        build_lock_job_by_id_stmt(job_id=sample_id, dialect_name="postgresql").compile(
            dialect=pg_dialect
        )
    )
    assert lock_pg.endswith("FOR UPDATE")

    lock_sqlite = str(
        build_lock_job_by_id_stmt(job_id=sample_id, dialect_name="sqlite").compile(
            dialect=sqlite_dialect
        )
    )
    assert "FOR UPDATE" not in lock_sqlite

    reap_pg = str(
        build_reap_expired_jobs_stmt(
            now=now,
            dialect_name="postgresql",
            batch_size=15,
        ).compile(dialect=pg_dialect)
    )
    assert "FOR UPDATE SKIP LOCKED" in reap_pg
    assert "ORDER BY ai_analysis_jobs.id ASC" in reap_pg
    assert "ai_analysis_jobs.cancel_requested IS false" in reap_pg
    assert "ai_analysis_jobs.deadline_at <=" in reap_pg
    assert "ai_analysis_jobs.lease_expires_at <" in reap_pg

    reap_sqlite = str(
        build_reap_expired_jobs_stmt(
            now=now,
            dialect_name="sqlite",
            batch_size=15,
        ).compile(dialect=sqlite_dialect)
    )
    assert "FOR UPDATE" not in reap_sqlite


def test_ai_job_schemas_strict_validation() -> None:
    req_id = uuid.uuid4()
    doc_id = uuid.uuid4()

    valid_doc = AIJobEnqueueRequest(
        job_type=AIJobType.DOCUMENT_ANALYSIS,
        request_id=req_id,
        document_id=doc_id,
        provider_name=" mock ",
        model_name=" mock-deterministic-v1 ",
        idempotency_key="idem-key-123456",
    )
    assert valid_doc.provider_name == "mock"
    assert valid_doc.model_name == "mock-deterministic-v1"
    assert valid_doc.idempotency_key == "idem-key-123456"

    valid_summary = AIJobEnqueueRequest(
        job_type=AIJobType.REQUEST_SUMMARY,
        request_id=req_id,
        analyses_digest_at_enqueue="A" * 64,
    )
    assert valid_summary.analyses_digest_at_enqueue == "a" * 64

    with pytest.raises(ValidationError):
        AIJobEnqueueRequest(
            job_type=AIJobType.DOCUMENT_ANALYSIS,
            request_id=req_id,
            document_id=None,
        )

    with pytest.raises(ValidationError):
        AIJobEnqueueRequest(
            job_type=AIJobType.REQUEST_SUMMARY,
            request_id=req_id,
            document_id=doc_id,
        )

    with pytest.raises(ValidationError):
        AIJobEnqueueRequest(
            job_type=AIJobType.REQUEST_SUMMARY,
            request_id=req_id,
            analyses_digest_at_enqueue="not-hex",
        )

    with pytest.raises(ValidationError):
        AIJobEnqueueRequest.model_validate(
            {
                "job_type": "REQUEST_SUMMARY",
                "request_id": str(req_id),
                "unexpected_extra": True,
            }
        )

    with pytest.raises(ValidationError):
        AIJobCancelRequest.model_validate({"reason": "ok", "force": True})


def test_ai_job_authorization_boundaries() -> None:
    dept_a = uuid.uuid4()
    dept_b = uuid.uuid4()
    owner_id = uuid.uuid4()
    other_emp_id = uuid.uuid4()

    inactive = _actor(role=Role.PROCUREMENT_OFFICER, dept_id=dept_a, is_active=False)
    admin = _actor(role=Role.SYSTEM_ADMIN, dept_id=dept_a)
    owner = _actor(role=Role.EMPLOYEE, dept_id=dept_a, user_id=owner_id)
    other_emp = _actor(role=Role.EMPLOYEE, dept_id=dept_a, user_id=other_emp_id)
    mgr_a = _actor(role=Role.DEPARTMENT_MANAGER, dept_id=dept_a)
    mgr_b = _actor(role=Role.DEPARTMENT_MANAGER, dept_id=dept_b)
    proc = _actor(role=Role.PROCUREMENT_OFFICER, dept_id=dept_b)
    fin = _actor(role=Role.FINANCE_OFFICER, dept_id=dept_b)

    with pytest.raises(UnauthorizedError):
        assert_can_trigger_ai_job(inactive, requester_id=owner_id, department_id=dept_a)
    with pytest.raises(UnauthorizedError):
        assert_can_cancel_ai_job(
            inactive, requested_by=owner_id, requester_id=owner_id, department_id=dept_a
        )
    with pytest.raises(UnauthorizedError):
        assert_can_read_ai_job(inactive, requester_id=owner_id, department_id=dept_a)

    with pytest.raises(ForbiddenError) as admin_trig_exc:
        assert_can_trigger_ai_job(admin, requester_id=owner_id, department_id=dept_a)
    assert admin_trig_exc.value.error_code == "INSUFFICIENT_ROLE"

    with pytest.raises(ForbiddenError) as admin_cancel_exc:
        assert_can_cancel_ai_job(
            admin, requested_by=owner_id, requester_id=owner_id, department_id=dept_a
        )
    assert admin_cancel_exc.value.error_code == "INSUFFICIENT_ROLE"

    # Employee can trigger/cancel own request job, not another colleague's
    assert_can_trigger_ai_job(owner, requester_id=owner_id, department_id=dept_a)
    assert_can_cancel_ai_job(
        owner, requested_by=proc.id, requester_id=owner_id, department_id=dept_a
    )
    with pytest.raises(ForbiddenError):
        assert_can_trigger_ai_job(other_emp, requester_id=owner_id, department_id=dept_a)
    with pytest.raises(ForbiddenError):
        assert_can_cancel_ai_job(
            other_emp, requested_by=owner_id, requester_id=owner_id, department_id=dept_a
        )

    # Same-dept manager, procurement, and finance allowed; cross-dept manager blocked
    assert_can_cancel_ai_job(
        mgr_a, requested_by=owner_id, requester_id=owner_id, department_id=dept_a
    )
    assert_can_cancel_ai_job(
        proc, requested_by=owner_id, requester_id=owner_id, department_id=dept_a
    )
    assert_can_cancel_ai_job(
        fin, requested_by=owner_id, requester_id=owner_id, department_id=dept_a
    )
    with pytest.raises(ForbiddenError):
        assert_can_cancel_ai_job(
            mgr_b, requested_by=owner_id, requester_id=owner_id, department_id=dept_a
        )


def test_adim_6_1_scope_boundary_no_out_of_scope_model_mutations() -> None:
    """Static AST audit ensuring ADIM 6.1 touches ONLY job queue + audit models."""
    backend_dir = Path(__file__).resolve().parents[2]
    for rel in ("app/services/ai_job_queue.py", "app/schemas/ai_jobs.py"):
        source = (backend_dir / rel).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported_names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    imported_names.add(alias.name)
            elif isinstance(node, ast.Name):
                imported_names.add(node.id)

        forbidden_symbols = {
            "ApprovalWorkflow",
            "ApprovalStep",
            "ApprovalDecision",
            "DepartmentBudget",
            "DocumentAIAnalysis",
            "DocumentDiscrepancy",
            "DocumentTextArtifact",
            "DocumentExtractionReview",
            "RequestAISummary",
            "RequestAISummaryCitation",
            "ApprovalService",
            "evaluate_precheck_gate_in_tx",
        }
        assert imported_names.isdisjoint(forbidden_symbols), (
            f"Out-of-scope symbols referenced in {rel}: {imported_names & forbidden_symbols}"
        )
        assert "update(PurchaseRequest)" not in source
        assert "update(Document)" not in source
