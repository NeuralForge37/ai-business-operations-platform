"""Unit tests for Phase 5 DDL helpers, FTS5 fail-fast checks, and PostgreSQL SQL compat."""

from __future__ import annotations

import pytest
from app.models.ai import (
    AIAnalysisJob,
    DocumentAIAnalysis,
    DocumentDiscrepancy,
    DocumentExtractionReview,
    DocumentTextArtifact,
    RequestAISummary,
    RequestAISummaryCitation,
)
from app.models.document import Document
from app.models.phase5_ddl import (
    APPEND_ONLY_TABLES,
    CONTROLLED_TRANSITION_SPECS,
    assert_sqlite_fts5_available,
    postgresql_immutability_downgrade_statements,
    postgresql_immutability_upgrade_statements,
    sqlite_fts5_downgrade_statements,
    sqlite_fts5_upgrade_statements,
    sqlite_immutability_downgrade_statements,
    sqlite_immutability_upgrade_statements,
)
from app.models.policy import PolicyChunk, PolicyDocument, normalize_turkish_search_text
from app.models.procurement import PolicyRule
from sqlalchemy import create_engine
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable


class _FakeScalarResult:
    def __init__(self, values: list[str]) -> None:
        self._values = values

    def all(self) -> list[str]:
        return self._values


class _FakeExecResult:
    def __init__(self, values: list[str]) -> None:
        self._values = values

    def scalars(self) -> _FakeScalarResult:
        return _FakeScalarResult(self._values)


class _FakeDialect:
    def __init__(self, name: str) -> None:
        self.name = name


class _FakeConn:
    def __init__(self, dialect_name: str, compile_options: list[str]) -> None:
        self.dialect = _FakeDialect(dialect_name)
        self._compile_options = compile_options

    def execute(self, _stmt: object) -> _FakeExecResult:
        return _FakeExecResult(self._compile_options)


def test_assert_sqlite_fts5_available_fails_loudly_without_fts5() -> None:
    real_engine = create_engine("sqlite:///:memory:")
    try:
        with real_engine.connect() as conn:
            assert_sqlite_fts5_available(conn)
    finally:
        real_engine.dispose()

    fake_no_fts5 = _FakeConn("sqlite", ["ENABLE_JSON1", "THREADSAFE=1"])
    with pytest.raises(RuntimeError, match="ENABLE_FTS5"):
        assert_sqlite_fts5_available(fake_no_fts5)  # type: ignore[arg-type]

    # Non-SQLite dialects skip SQLite PRAGMA check cleanly
    fake_pg = _FakeConn("postgresql", [])
    assert_sqlite_fts5_available(fake_pg)  # type: ignore[arg-type]


def test_normalize_turkish_search_text_handles_dotted_and_diacritics() -> None:
    sample = "BÖLÜNMÜŞ ALIM VE TEKLİF SINIRI — İşlem Bütçesi (İç Denetim)"
    normalized = normalize_turkish_search_text(sample)
    assert normalized == "bolunmus alim ve teklif siniri — islem butcesi (ic denetim)"
    assert normalize_turkish_search_text("  IĞDIR   ışık  İSTANBUL  ") == "igdir isik istanbul"


def test_postgresql_dialect_compilation_for_all_phase5_tables_and_indexes() -> None:
    pg_dialect = postgresql.dialect()
    models = (
        Document,
        PolicyRule,
        PolicyDocument,
        PolicyChunk,
        AIAnalysisJob,
        DocumentTextArtifact,
        DocumentAIAnalysis,
        DocumentDiscrepancy,
        DocumentExtractionReview,
        RequestAISummary,
        RequestAISummaryCitation,
    )
    compiled_sql: dict[str, str] = {}
    for model in models:
        table = model.__table__
        ddl_table = str(CreateTable(table).compile(dialect=pg_dialect))
        idx_sql = "\n".join(
            str(CreateIndex(idx).compile(dialect=pg_dialect)) for idx in table.indexes
        )
        compiled_sql[table.name] = ddl_table + "\n" + idx_sql

    assert "UUID" in compiled_sql["ai_analysis_jobs"]
    assert "WHERE is_latest IS TRUE" in compiled_sql["document_ai_analyses"]
    assert "WHERE is_latest IS TRUE" in compiled_sql["request_ai_summaries"]
    assert "WHERE is_active IS TRUE" in compiled_sql["policy_documents"]
    assert "WHERE idempotency_key IS NOT NULL" in compiled_sql["ai_analysis_jobs"]
    assert "NUMERIC(5, 4)" in compiled_sql["document_ai_analyses"]
    assert "AI_PRECHECK_GATE" in compiled_sql["policy_rules"]
    assert "metadata_version" in compiled_sql["documents"]


def test_postgresql_and_sqlite_trigger_ddl_symmetry_and_syntax() -> None:
    pg_up = postgresql_immutability_upgrade_statements()
    pg_down = postgresql_immutability_downgrade_statements()

    pg_up_joined = "\n".join(pg_up)
    pg_down_joined = "\n".join(pg_down)

    assert "fn_phase5_append_only_immutable()" in pg_up_joined
    assert "DROP FUNCTION IF EXISTS fn_phase5_append_only_immutable();" in pg_down_joined

    for tbl in APPEND_ONLY_TABLES:
        assert f"BEFORE UPDATE OR DELETE ON {tbl}" in pg_up_joined
        assert f"DROP TRIGGER IF EXISTS trg_{tbl}_prevent_update_delete ON {tbl};" in pg_down_joined

    for spec in CONTROLLED_TRANSITION_SPECS:
        tbl = spec.table_name
        assert f"fn_phase5_{tbl}_controlled_update()" in pg_up_joined
        assert "IF TG_OP = 'DELETE' THEN" in pg_up_joined
        assert f"OLD.{spec.flag_column} IS TRUE AND NEW.{spec.flag_column} IS FALSE" in pg_up_joined
        assert "IS DISTINCT FROM" in pg_up_joined
        assert (
            f"DROP TRIGGER IF EXISTS trg_{tbl}_controlled_update_delete ON {tbl};"
            in pg_down_joined
        )
        assert (
            f"DROP FUNCTION IF EXISTS fn_phase5_{tbl}_controlled_update();"
            in pg_down_joined
        )

    for stmt in pg_up:
        if "$$" in stmt:
            assert stmt.count("$$") == 2

    # Check SQLite upgrade/downgrade statement counts are symmetric
    assert len(sqlite_fts5_upgrade_statements()) == 4
    assert len(sqlite_fts5_downgrade_statements()) == 4
    expected_sq_count = len(APPEND_ONLY_TABLES) * 2 + len(CONTROLLED_TRANSITION_SPECS) * 3
    assert len(sqlite_immutability_upgrade_statements()) == expected_sq_count
    assert len(sqlite_immutability_downgrade_statements()) == expected_sq_count