"""Unit tests for ADIM 6.3 PostgreSQL lock SQL, AST write boundaries, and error handling."""

from __future__ import annotations

import ast
import re
import uuid
from pathlib import Path

from app.ai.exceptions import AIProviderError, DocumentProcessingError
from app.core.database import with_row_lock
from app.models.document import Document
from app.models.procurement import PurchaseRequest
from app.services.ai_analysis_service import classify_worker_exception
from app.services.precheck_gate import (
    POL_AI_PRECHECK_RULE_CODE,
    build_lock_active_documents_stmt,
    build_lock_ai_jobs_stmt,
    build_lock_latest_analyses_stmt,
    build_lock_policy_rule_by_code_stmt,
    build_lock_precheck_gate_rules_stmt,
)
from sqlalchemy import select
from sqlalchemy.dialects import postgresql, sqlite


class _FakeConn:
    def __init__(self, dialect_name: str) -> None:
        self.dialect = type("D", (), {"name": dialect_name})()


class _FakeSession:
    def __init__(self, dialect_name: str) -> None:
        self._conn = _FakeConn(dialect_name)

    def connection(self) -> _FakeConn:
        return self._conn


def test_postgresql_and_sqlite_submit_precheck_and_document_lock_sql() -> None:
    pg = postgresql.dialect()
    sq = sqlite.dialect()
    req_id = uuid.uuid4()
    doc_id = uuid.uuid4()
    job_id = uuid.uuid4()

    pg_session = _FakeSession("postgresql")
    sq_session = _FakeSession("sqlite")

    # Canonical lock steps for PRECHECK submit and DocumentService mutations (1 -> 2 -> 3 -> 4 -> 5)
    pg_stmts = [
        with_row_lock(
            select(PurchaseRequest).where(PurchaseRequest.id == req_id), pg_session  # type: ignore[arg-type]
        ),
        build_lock_policy_rule_by_code_stmt(POL_AI_PRECHECK_RULE_CODE, pg_session),  # type: ignore[arg-type]
        build_lock_precheck_gate_rules_stmt(pg_session),  # type: ignore[arg-type]
        with_row_lock(
            select(Document).where(Document.id == doc_id), pg_session  # type: ignore[arg-type]
        ),
        build_lock_active_documents_stmt(req_id, pg_session),  # type: ignore[arg-type]
        build_lock_latest_analyses_stmt([doc_id], pg_session),  # type: ignore[arg-type]
        build_lock_ai_jobs_stmt([job_id], pg_session),  # type: ignore[arg-type]
    ]
    for stmt in pg_stmts:
        assert str(stmt.compile(dialect=pg)).endswith("FOR UPDATE")

    sq_stmts = [
        with_row_lock(
            select(PurchaseRequest).where(PurchaseRequest.id == req_id), sq_session  # type: ignore[arg-type]
        ),
        build_lock_precheck_gate_rules_stmt(sq_session),  # type: ignore[arg-type]
        build_lock_active_documents_stmt(req_id, sq_session),  # type: ignore[arg-type]
        build_lock_latest_analyses_stmt([doc_id], sq_session),  # type: ignore[arg-type]
        build_lock_ai_jobs_stmt([job_id], sq_session),  # type: ignore[arg-type]
    ]
    for stmt in sq_stmts:
        assert "FOR UPDATE" not in str(stmt.compile(dialect=sq))


def test_ai_analysis_service_ast_forbids_operational_writes() -> None:
    backend_dir = Path(__file__).resolve().parents[2]
    source = (backend_dir / "app/services/ai_analysis_service.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)
    imported_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imported_names.add(alias.name)
        elif isinstance(node, ast.Name):
            imported_names.add(node.id)

    forbidden_symbols = {
        "ApprovalService",
        "ApprovalWorkflow",
        "ApprovalStep",
        "ApprovalDecision",
        "DepartmentBudget",
        "DocumentService",
        "RequestService",
        "ReferenceService",
        "insert",
        "update",
        "delete",
    }
    assert imported_names.isdisjoint(forbidden_symbols), (
        f"Forbidden symbols found in ai_analysis_service.py: "
        f"{imported_names & forbidden_symbols}"
    )
    assert not re.search(
        r"\b(?:update|insert|delete)\(",
        source,
    )


def test_worker_error_classification_and_sensitive_redaction() -> None:
    transient_ai = AIProviderError(
        "HTTP 502 from C:\\keys\\key.pem with sk-proj-secret1234567890abcdef and "
        "alice@corp.example",
        error_code="AI_UPSTREAM_TIMEOUT",
        retryable=True,
    )
    code1, detail1, retry1 = classify_worker_exception(transient_ai)
    assert code1 == "AI_UPSTREAM_TIMEOUT"
    assert retry1 is True
    assert "sk-proj-secret" not in detail1
    assert "C:\\keys" not in detail1
    assert "alice@corp.example" not in detail1

    perm_doc = DocumentProcessingError(
        "Corrupt PDF at /var/data/uploads/secret.pdf",
        error_code="CORRUPT_PDF",
        retryable=False,
    )
    code2, detail2, retry2 = classify_worker_exception(perm_doc)
    assert code2 == "CORRUPT_PDF"
    assert retry2 is False
    assert "/var/data" not in detail2

    code3, detail3, retry3 = classify_worker_exception(TimeoutError("subprocess stalled"))
    assert code3 == "WORKER_EXECUTION_TIMEOUT"
    assert retry3 is True
    assert "stalled" in detail3

    code4, detail4, retry4 = classify_worker_exception(
        RuntimeError("Bearer secret_jwt_token_999 failed TCKN 12345678901")
    )
    assert code4 == "WORKER_INTERNAL_ERROR"
    assert retry4 is False
    assert "secret_jwt_token_999" not in detail4
    assert "12345678901" not in detail4
