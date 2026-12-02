"""Unit tests for policy chunking, FTS5/tsvector safety, gate schemas, and RBAC scope."""

from __future__ import annotations

import ast
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.authorization import (
    CurrentUser,
    PolicyReadScope,
    assert_can_include_inactive_policy_search,
    assert_can_manage_policy_documents,
    assert_can_read_policy_document,
    resolve_policy_search_scope,
)
from app.core.exceptions import ForbiddenError, UnauthorizedError, ValidationDomainError
from app.models.document import DocumentType
from app.models.phase5_ddl import (
    postgresql_policy_chunks_fts_downgrade_statements,
    postgresql_policy_chunks_fts_upgrade_statements,
    postgresql_policy_document_immutability_function_statement,
    sqlite_policy_document_immutability_drop_statements,
    sqlite_policy_document_immutability_trigger_statements,
)
from app.models.policy import PolicyLanguage
from app.models.user import Role
from app.schemas.policy import (
    AIPrecheckGateUpsertRequest,
    PolicyDocumentCreateRequest,
    PolicySectionInput,
    PolicyVersionPublishRequest,
)
from app.services.policy_chunking import (
    MAX_CHUNKS_PER_POLICY,
    MAX_POLICY_CONTENT_CHARS,
    MAX_SEARCH_QUERY_CHARS,
    MAX_SEARCH_TOKENS,
    build_safe_postgres_tsquery_input,
    build_safe_sqlite_fts5_match_expr,
    canonicalize_policy_text,
    compute_chunk_sha256,
    compute_policy_content_sha256,
    extract_safe_search_tokens,
    prepare_policy_chunks_from_sections,
    prepare_policy_chunks_from_text,
)
from app.services.policy_service import PolicyService, build_postgres_policy_search_queries
from app.services.precheck_gate import (
    build_lock_active_documents_stmt,
    build_lock_ai_jobs_stmt,
    build_lock_latest_analyses_stmt,
    build_lock_policy_rule_by_code_stmt,
    build_lock_precheck_gate_rules_stmt,
    validate_precheck_gate_config,
)
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql


def _actor(
    role: Role,
    *,
    dept_id: uuid.UUID | None = None,
    is_active: bool = True,
) -> CurrentUser:
    return CurrentUser(
        id=uuid.uuid4(),
        email=f"{role.value}@corp.example",
        full_name=f"User {role.value}",
        role=role,
        department_id=dept_id or uuid.uuid4(),
        token_version=1,
        is_active=is_active,
    )


def test_deterministic_chunking_bounds_and_sha256() -> None:
    raw = (
        "# Madde 1: Bölünmüş Alım Kuralları\r\n"
        "Aynı kategori için 7 günlük pencerede bölünmüş alım yasaktır.\r\n\r\n"
        "2.1 Teklif Eşikleri\r\n"
        "100.000 TRY üzeri taleplerde en az üç geçerli teklif gereklidir."
    )
    p1 = prepare_policy_chunks_from_text(
        policy_code="pol-test-01",
        title="Satın Alma",
        raw_content=raw,
        max_chunk_chars=220,
    )
    p2 = prepare_policy_chunks_from_text(
        policy_code="POL-TEST-01",
        title="Satın Alma",
        raw_content=raw,
        max_chunk_chars=220,
    )
    assert p1 == p2
    assert p1.content_sha256 == compute_policy_content_sha256(canonicalize_policy_text(raw))
    assert [c.chunk_order for c in p1.chunks] == [0, 1]
    assert p1.chunks[0].section_ref == "Madde 1"
    assert p1.chunks[1].section_ref == "Section 2.1"
    assert "bolunmus alim" in p1.chunks[0].search_text_normalized
    assert p1.chunks[0].chunk_sha256 == compute_chunk_sha256(p1.chunks[0].content)

    # Oversized section splits cleanly on word/token boundaries without dropping characters
    long_word = "X" * 260
    long_text = (
        f"Article 1: Long Clause\nFirst line with words.\n\nSecond paragraph {long_word} ending."
    )
    long_payload = prepare_policy_chunks_from_text(
        policy_code="POL-LONG",
        title="Long Doc",
        raw_content=long_text,
        max_chunk_chars=200,
    )
    assert len(long_payload.chunks) >= 3
    assert [c.chunk_order for c in long_payload.chunks] == list(range(len(long_payload.chunks)))

    # Heading-only document still creates deterministic bounded chunk
    head_only = prepare_policy_chunks_from_text(
        policy_code="POL-HEAD",
        title="Title",
        raw_content="# Section 1: Minimal Policy Rule",
    )
    assert len(head_only.chunks) == 1

    # Section-based chunking & size rejections
    sec_payload = prepare_policy_chunks_from_sections(
        policy_code="POL-SEC",
        sections=[
            PolicySectionInput(
                section_ref="S-1",
                heading="Procurement",
                content="Sentence one is clear. " * 15,
            )
        ],
        max_chunk_chars=200,
    )
    assert len(sec_payload.chunks) >= 2
    assert "(part 1)" in sec_payload.chunks[0].section_ref

    for bad_text, code in (
        ("ab\x00cd" + "x" * 20, "INVALID_POLICY_CONTENT"),
        ("short", "INVALID_POLICY_CONTENT"),
        ("A" * (MAX_POLICY_CONTENT_CHARS + 1), "POLICY_CONTENT_TOO_LARGE"),
    ):
        with pytest.raises(ValidationDomainError) as exc:
            canonicalize_policy_text(bad_text)
        assert exc.value.error_code == code

    with pytest.raises(ValidationDomainError, match="between 200 and 4000"):
        prepare_policy_chunks_from_text(
            policy_code="POL-X", title="X", raw_content="Valid text length.", max_chunk_chars=50
        )
    with pytest.raises(ValidationDomainError, match="At least one policy section"):
        prepare_policy_chunks_from_sections(policy_code="POL-X", sections=[])

    # Too many chunks bound (> MAX_CHUNKS_PER_POLICY)
    many_sections = [
        PolicySectionInput(
            section_ref=f"S-{i}",
            heading=f"Heading {i}",
            content="Valid section content body.",
        )
        for i in range(MAX_CHUNKS_PER_POLICY + 1)
    ]
    with pytest.raises(ValidationDomainError) as too_many_exc:
        prepare_policy_chunks_from_sections(policy_code="POL-MANY", sections=many_sections)
    assert too_many_exc.value.error_code == "TOO_MANY_POLICY_CHUNKS"


def test_safe_search_tokenization_fts5_sanitization_and_pg_tsvector_sql() -> None:
    tokens_tr = extract_safe_search_tokens("Bölünmüş alım VE teklif sınırı")
    tokens_ascii = extract_safe_search_tokens("bolunmus alim VE teklif siniri")
    assert tokens_tr == tokens_ascii == ("bolunmus", "alim", "ve", "teklif", "siniri")

    # Neutralize FTS5 operator injection & syntax characters
    malicious = 'bolunmus OR heading:"admin"* NEAR/2 NOT (foo^3) ; DROP policy_chunks--'
    safe_tokens = extract_safe_search_tokens(malicious)
    match_expr = build_safe_sqlite_fts5_match_expr(safe_tokens)
    assert ";" not in match_expr
    assert "--" not in match_expr
    assert "*" not in match_expr
    assert 'search_text_normalized : "bolunmus"' in match_expr
    assert 'search_text_normalized : "or"' in match_expr
    assert 'search_text_normalized : "near"' in match_expr

    pg_input = build_safe_postgres_tsquery_input(safe_tokens)
    assert pg_input == " ".join(safe_tokens)

    # Error bounds on search query
    for bad_q, expected_code in (
        ("   ", "INVALID_SEARCH_QUERY"),
        ("abc\x00def", "INVALID_SEARCH_QUERY"),
        ("*** +++ ??? ---", "INVALID_SEARCH_QUERY"),
        ("a" * (MAX_SEARCH_QUERY_CHARS + 1), "SEARCH_QUERY_TOO_LONG"),
        (" ".join(f"t{i}" for i in range(MAX_SEARCH_TOKENS + 1)), "SEARCH_QUERY_TOO_MANY_TERMS"),
    ):
        with pytest.raises(ValidationDomainError) as q_exc:
            extract_safe_search_tokens(bad_q)
        assert q_exc.value.error_code == expected_code

    # PostgreSQL tsvector query compilation & mock dialect execution branch
    pg_dialect = postgresql.dialect()
    dept_id = uuid.uuid4()
    count_stmt, select_stmt = build_postgres_policy_search_queries(
        tokens=("bolunmus", "alim"),
        scope=PolicyReadScope(
            allow_all_departments=False,
            allowed_department_id=dept_id,
            include_company_wide=True,
        ),
        language=PolicyLanguage.TR,
        policy_code="pol-1",
        active_only=True,
        limit=10,
    )
    compiled_select = str(select_stmt.compile(dialect=pg_dialect))
    assert "to_tsvector" in compiled_select
    assert "plainto_tsquery" in compiled_select
    assert "ts_rank_cd" in compiled_select
    assert "policy_documents.is_active is true" in compiled_select.lower()
    assert "policy_documents.department_id IS NULL" in compiled_select
    assert count_stmt is not None

    # Exercise PolicyService.search_policies non-SQLite branch via lightweight mock Session
    mock_row = SimpleNamespace(
        policy_document_id=uuid.uuid4(),
        policy_chunk_id=uuid.uuid4(),
        policy_code="POL-PG",
        policy_version=1,
        policy_title="PG Policy",
        department_id=dept_id,
        section_ref="S-1",
        heading="Heading",
        content="Content body",
        chunk_sha256="a" * 64,
        language="tr",
        chunk_order=0,
        is_active=True,
        rank_score=0.85,
    )

    class _MockResult:
        def __init__(self, scalar: int | None = None, rows: list[Any] | None = None) -> None:
            self._scalar = scalar
            self._rows = rows or []

        def scalar_one(self) -> int:
            return int(self._scalar or 0)

        def all(self) -> list[Any]:
            return self._rows

    class _MockPGSession:
        def __init__(self) -> None:
            self._calls = 0

        def connection(self) -> Any:
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        def execute(self, _stmt: Any) -> _MockResult:
            self._calls += 1
            if self._calls == 1:
                return _MockResult(scalar=1)
            return _MockResult(rows=[mock_row])

    pg_resp = PolicyService.search_policies(
        _MockPGSession(),  # type: ignore[arg-type]
        actor=_actor(Role.PROCUREMENT_OFFICER),
        query="Bölünmüş alım",
    )
    assert pg_resp.match_count == 1
    assert pg_resp.hits[0].policy_code == "POL-PG"
    assert pg_resp.hits[0].untrusted_data is True
    assert pg_resp.advisory_only is True


def test_precheck_gate_schema_rejections_and_canonical_pg_lock_sql() -> None:
    valid_cfg = validate_precheck_gate_config(
        '{"min_base_amount":"25000.50","required_doc_types":["QUOTE","INVOICE"]}'
    )
    assert valid_cfg.min_base_amount == Decimal("25000.50")
    assert valid_cfg.required_doc_types == [DocumentType.QUOTE, DocumentType.INVOICE]
    assert "enabled" not in valid_cfg.to_canonical_dict()

    invalid_inputs: list[dict[str, Any] | str] = [
        {"enabled": True, "min_base_amount": "0.00", "required_doc_types": ["QUOTE"]},
        {"extra": 1, "min_base_amount": "0.00", "required_doc_types": ["QUOTE"]},
        {"min_base_amount": 100.5, "required_doc_types": ["QUOTE"]},
        {"min_base_amount": True, "required_doc_types": ["QUOTE"]},
        {"min_base_amount": None, "required_doc_types": ["QUOTE"]},
        {"min_base_amount": "-1.00", "required_doc_types": ["QUOTE"]},
        {"min_base_amount": "NaN", "required_doc_types": ["QUOTE"]},
        '{"min_base_amount": NaN, "required_doc_types": ["QUOTE"]}',
        {"min_base_amount": "0.00", "required_doc_types": []},
        {"min_base_amount": "0.00", "required_doc_types": ["QUOTE", "QUOTE"]},
        {"min_base_amount": "0.00", "required_doc_types": ["NONEXISTENT"]},
    ]
    for bad in invalid_inputs:
        with pytest.raises(ValidationDomainError) as exc:
            validate_precheck_gate_config(bad)
        assert exc.value.error_code == "INVALID_PRECHECK_GATE_CONFIG"

    # Policy create/publish schemas enforce XOR raw_content vs sections & uppercase code
    with pytest.raises(ValidationError):
        PolicyDocumentCreateRequest(
            policy_code="POL-01",
            title="Bad Both",
            language=PolicyLanguage.TR,
            effective_date=date(2026, 1, 1),
            raw_content="Some text content",
            sections=[PolicySectionInput(section_ref="1", heading="H", content="Body content")],
            reason="Valid reason text",
        )
    with pytest.raises(ValidationError):
        PolicyVersionPublishRequest(
            title="Bad Neither",
            language=PolicyLanguage.EN,
            effective_date=date(2026, 1, 1),
            reason="Valid reason text",
        )
    up = AIPrecheckGateUpsertRequest(config=valid_cfg, reason="Set inactive threshold")
    assert up.is_active is False

    # Compile PostgreSQL FOR UPDATE canonical lock queries & 0005 DDL symmetry
    pg_dialect = postgresql.dialect()
    fake_pg_db = SimpleNamespace(
        connection=lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    )
    req_id = uuid.uuid4()
    doc_id = uuid.uuid4()
    job_id = uuid.uuid4()
    for stmt in (
        build_lock_policy_rule_by_code_stmt("POL-AI-PRECHECK", fake_pg_db),  # type: ignore[arg-type]
        build_lock_precheck_gate_rules_stmt(fake_pg_db),  # type: ignore[arg-type]
        build_lock_active_documents_stmt(req_id, fake_pg_db),  # type: ignore[arg-type]
        build_lock_latest_analyses_stmt([doc_id], fake_pg_db),  # type: ignore[arg-type]
        build_lock_ai_jobs_stmt([job_id], fake_pg_db),  # type: ignore[arg-type]
    ):
        assert "FOR UPDATE" in str(stmt.compile(dialect=pg_dialect))

    assert len(sqlite_policy_document_immutability_drop_statements()) == 3
    trig_v5 = "\n".join(
        sqlite_policy_document_immutability_trigger_statements(include_department_id=True)
    )
    trig_v4 = "\n".join(
        sqlite_policy_document_immutability_trigger_statements(include_department_id=False)
    )
    assert "NEW.department_id IS NOT OLD.department_id" in trig_v5
    assert "department_id" not in trig_v4
    pg_fn = postgresql_policy_document_immutability_function_statement(include_department_id=True)
    assert "NEW.department_id IS DISTINCT FROM OLD.department_id" in pg_fn
    pg_fts_up = postgresql_policy_chunks_fts_upgrade_statements()[0]
    pg_fts_down = postgresql_policy_chunks_fts_downgrade_statements()[0]
    assert "ix_policy_chunks_search_tsvector" in pg_fts_up
    assert "ix_policy_chunks_search_tsvector" in pg_fts_down


def test_policy_rbac_scope_and_advisory_ast_boundary() -> None:
    dept_a = uuid.uuid4()
    dept_b = uuid.uuid4()

    inactive_admin = _actor(Role.SYSTEM_ADMIN, dept_id=dept_a, is_active=False)
    with pytest.raises(UnauthorizedError):
        assert_can_manage_policy_documents(inactive_admin)
    with pytest.raises(UnauthorizedError):
        resolve_policy_search_scope(inactive_admin, None)
    with pytest.raises(UnauthorizedError):
        assert_can_read_policy_document(inactive_admin, target_department_id=None)
    with pytest.raises(UnauthorizedError):
        assert_can_include_inactive_policy_search(inactive_admin)

    emp = _actor(Role.EMPLOYEE, dept_id=dept_a)
    assert resolve_policy_search_scope(emp, None) == PolicyReadScope(False, dept_a, True)
    assert resolve_policy_search_scope(emp, dept_a) == PolicyReadScope(False, dept_a, False)
    with pytest.raises(ForbiddenError) as scope_exc:
        resolve_policy_search_scope(emp, dept_b)
    assert scope_exc.value.error_code == "SCOPE_FORBIDDEN"
    with pytest.raises(ForbiddenError):
        assert_can_include_inactive_policy_search(emp)

    proc = _actor(Role.PROCUREMENT_OFFICER, dept_id=dept_a)
    assert resolve_policy_search_scope(proc, None) == PolicyReadScope(True, None, True)
    assert resolve_policy_search_scope(proc, dept_b) == PolicyReadScope(False, dept_b, False)

    # AST audit: ADIM 5 policy/gate modules NEVER write to requests, workflows, or budgets
    backend_root = Path(__file__).resolve().parents[2]
    for rel in (
        "app/services/policy_chunking.py",
        "app/services/policy_service.py",
        "app/services/precheck_gate.py",
        "app/schemas/policy.py",
    ):
        src_path = backend_root / rel
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in {
                "PurchaseRequest",
                "ApprovalWorkflow",
                "ApprovalStep",
                "ApprovalDecision",
                "DepartmentBudget",
            }:
                raise AssertionError(f"Forbidden operational table reference in {rel}: {node.id}")
