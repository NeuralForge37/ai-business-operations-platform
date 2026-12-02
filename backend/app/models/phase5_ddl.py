"""Phase 5 database DDL helpers for SQLite FTS5 sync and cross-dialect immutability."""

from __future__ import annotations

from dataclasses import dataclass

import sqlalchemy as sa

APPEND_ONLY_TABLES: tuple[str, ...] = (
    "document_text_artifacts",
    "document_discrepancies",
    "document_extraction_reviews",
    "request_ai_summary_citations",
)


@dataclass(frozen=True)
class ControlledTransitionTableSpec:
    """Table permitting ONLY one-way flag deactivation (1 -> 0) without content edits."""

    table_name: str
    flag_column: str
    immutable_columns: tuple[str, ...]


POLICY_DOCUMENT_IMMUTABLE_COLUMNS_V4: tuple[str, ...] = (
    "id",
    "policy_code",
    "version",
    "title",
    "language",
    "effective_date",
    "sha256_hash",
    "created_by",
    "created_at",
)

POLICY_DOCUMENT_IMMUTABLE_COLUMNS_V5: tuple[str, ...] = (
    *POLICY_DOCUMENT_IMMUTABLE_COLUMNS_V4,
    "department_id",
)

CONTROLLED_TRANSITION_SPECS: tuple[ControlledTransitionTableSpec, ...] = (
    ControlledTransitionTableSpec(
        table_name="document_ai_analyses",
        flag_column="is_latest",
        immutable_columns=(
            "id",
            "job_id",
            "document_id",
            "request_id",
            "text_artifact_id",
            "document_sha256",
            "document_metadata_version",
            "analysis_seq",
            "provider_name",
            "model_name",
            "prompt_version",
            "schema_version",
            "detected_language",
            "document_classification",
            "overall_confidence",
            "extracted_payload_json",
            "normalized_totals_json",
            "prompt_injection_flagged",
            "prompt_injection_details_json",
            "token_usage_json",
            "latency_ms",
            "created_at",
        ),
    ),
    ControlledTransitionTableSpec(
        table_name="request_ai_summaries",
        flag_column="is_latest",
        immutable_columns=(
            "id",
            "job_id",
            "request_id",
            "request_version_at_run",
            "documents_digest_at_run",
            "rule_evaluation_id",
            "analyses_digest_at_run",
            "summary_seq",
            "provider_name",
            "model_name",
            "prompt_version",
            "language",
            "summary_text",
            "key_findings_json",
            "discrepancy_highlights_json",
            "recommended_human_checks_json",
            "disclaimer",
            "created_at",
        ),
    ),
    ControlledTransitionTableSpec(
        table_name="policy_documents",
        flag_column="is_active",
        immutable_columns=POLICY_DOCUMENT_IMMUTABLE_COLUMNS_V4,
    ),
    ControlledTransitionTableSpec(
        table_name="policy_chunks",
        flag_column="is_active",
        immutable_columns=(
            "id",
            "policy_document_id",
            "policy_code",
            "policy_version",
            "section_ref",
            "heading",
            "content",
            "search_text_normalized",
            "chunk_sha256",
            "language",
            "chunk_order",
            "created_at",
        ),
    ),
)


def assert_sqlite_fts5_available(conn: sa.Connection) -> None:
    """Fail explicitly when SQLite FTS5 support is missing (no silent fallback)."""
    if conn.dialect.name != "sqlite":
        return
    options: list[object] = list(
        conn.execute(sa.text("PRAGMA compile_options")).scalars().all()
    )
    if any("ENABLE_FTS5" in str(opt).upper() for opt in options):
        return
    raise RuntimeError(
        "SQLite FTS5 extension (ENABLE_FTS5) is required for Phase 5 policy search "
        "but is not enabled in this SQLite build."
    )


def sqlite_fts5_upgrade_statements() -> list[str]:
    """Return SQLite FTS5 virtual table and policy_chunks sync trigger DDL."""
    return [
        """CREATE VIRTUAL TABLE policy_chunks_fts USING fts5(
    id UNINDEXED,
    policy_code,
    section_ref,
    heading,
    content,
    search_text_normalized,
    content='policy_chunks',
    content_rowid='rowid',
    tokenize='unicode61 remove_diacritics 2'
);""",
        """CREATE TRIGGER trg_policy_chunks_fts_ai
AFTER INSERT ON policy_chunks
BEGIN
    INSERT INTO policy_chunks_fts(
        rowid, id, policy_code, section_ref, heading, content, search_text_normalized
    )
    VALUES (
        new.rowid, new.id, new.policy_code, new.section_ref,
        new.heading, new.content, new.search_text_normalized
    );
END;""",
        """CREATE TRIGGER trg_policy_chunks_fts_ad
AFTER DELETE ON policy_chunks
BEGIN
    INSERT INTO policy_chunks_fts(
        policy_chunks_fts, rowid, id, policy_code, section_ref, heading,
        content, search_text_normalized
    )
    VALUES (
        'delete', old.rowid, old.id, old.policy_code, old.section_ref,
        old.heading, old.content, old.search_text_normalized
    );
END;""",
        """CREATE TRIGGER trg_policy_chunks_fts_au
AFTER UPDATE ON policy_chunks
BEGIN
    INSERT INTO policy_chunks_fts(
        policy_chunks_fts, rowid, id, policy_code, section_ref, heading,
        content, search_text_normalized
    )
    VALUES (
        'delete', old.rowid, old.id, old.policy_code, old.section_ref,
        old.heading, old.content, old.search_text_normalized
    );
    INSERT INTO policy_chunks_fts(
        rowid, id, policy_code, section_ref, heading, content, search_text_normalized
    )
    VALUES (
        new.rowid, new.id, new.policy_code, new.section_ref,
        new.heading, new.content, new.search_text_normalized
    );
END;""",
    ]


def sqlite_fts5_downgrade_statements() -> list[str]:
    """Return SQLite statements dropping FTS5 sync triggers and virtual table."""
    return [
        "DROP TRIGGER IF EXISTS trg_policy_chunks_fts_au;",
        "DROP TRIGGER IF EXISTS trg_policy_chunks_fts_ad;",
        "DROP TRIGGER IF EXISTS trg_policy_chunks_fts_ai;",
        "DROP TABLE IF EXISTS policy_chunks_fts;",
    ]


def _sqlite_controlled_table_statements(spec: ControlledTransitionTableSpec) -> list[str]:
    tbl = spec.table_name
    flag = spec.flag_column
    diff_checks = " OR\n    ".join(
        f"NEW.{col} IS NOT OLD.{col}" for col in spec.immutable_columns
    )
    return [
        (
            f"CREATE TRIGGER trg_{tbl}_prevent_delete\n"
            f"BEFORE DELETE ON {tbl}\n"
            "BEGIN\n"
            f"    SELECT RAISE(ABORT, '{tbl} is immutable: DELETE is forbidden');\n"
            "END;"
        ),
        (
            f"CREATE TRIGGER trg_{tbl}_controlled_update_flag\n"
            f"BEFORE UPDATE ON {tbl}\n"
            f"WHEN NOT (OLD.{flag} = 1 AND NEW.{flag} = 0)\n"
            "BEGIN\n"
            f"    SELECT RAISE(ABORT, '{tbl} is immutable: only controlled "
            f"{flag} 1->0 transition is permitted');\n"
            "END;"
        ),
        (
            f"CREATE TRIGGER trg_{tbl}_controlled_update_content\n"
            f"BEFORE UPDATE ON {tbl}\n"
            f"WHEN (\n    {diff_checks}\n)\n"
            "BEGIN\n"
            f"    SELECT RAISE(ABORT, '{tbl} is immutable: content columns "
            "cannot be modified');\n"
            "END;"
        ),
    ]


def _postgresql_controlled_function_statement(spec: ControlledTransitionTableSpec) -> str:
    tbl = spec.table_name
    flag = spec.flag_column
    fn_name = f"fn_phase5_{tbl}_controlled_update"
    diff_checks = " OR\n        ".join(
        f"NEW.{col} IS DISTINCT FROM OLD.{col}" for col in spec.immutable_columns
    )
    return (
        f"CREATE OR REPLACE FUNCTION {fn_name}()\n"
        "RETURNS TRIGGER AS $$\n"
        "BEGIN\n"
        "    IF TG_OP = 'DELETE' THEN\n"
        f"        RAISE EXCEPTION '{tbl} is immutable: DELETE is forbidden';\n"
        "    END IF;\n"
        f"    IF NOT (OLD.{flag} IS TRUE AND NEW.{flag} IS FALSE) THEN\n"
        f"        RAISE EXCEPTION '{tbl} is immutable: only controlled "
        f"{flag} 1->0 transition is permitted';\n"
        "    END IF;\n"
        f"    IF (\n        {diff_checks}\n    ) THEN\n"
        f"        RAISE EXCEPTION '{tbl} is immutable: content columns cannot be modified';\n"
        "    END IF;\n"
        "    RETURN NEW;\n"
        "END;\n"
        "$$ LANGUAGE plpgsql;"
    )


def sqlite_immutability_upgrade_statements() -> list[str]:
    """Return SQLite BEFORE UPDATE / BEFORE DELETE triggers for all Phase 5 tables."""
    stmts: list[str] = []
    for tbl in APPEND_ONLY_TABLES:
        stmts.append(
            f"CREATE TRIGGER trg_{tbl}_prevent_update\n"
            f"BEFORE UPDATE ON {tbl}\n"
            "BEGIN\n"
            f"    SELECT RAISE(ABORT, '{tbl} is immutable: UPDATE is forbidden');\n"
            "END;"
        )
        stmts.append(
            f"CREATE TRIGGER trg_{tbl}_prevent_delete\n"
            f"BEFORE DELETE ON {tbl}\n"
            "BEGIN\n"
            f"    SELECT RAISE(ABORT, '{tbl} is immutable: DELETE is forbidden');\n"
            "END;"
        )

    for spec in CONTROLLED_TRANSITION_SPECS:
        stmts.extend(_sqlite_controlled_table_statements(spec))
    return stmts


def sqlite_policy_document_immutability_drop_statements() -> list[str]:
    """Drop SQLite policy_documents immutability triggers before batch ALTER TABLE."""
    return [
        "DROP TRIGGER IF EXISTS trg_policy_documents_controlled_update_content;",
        "DROP TRIGGER IF EXISTS trg_policy_documents_controlled_update_flag;",
        "DROP TRIGGER IF EXISTS trg_policy_documents_prevent_delete;",
    ]


def sqlite_policy_document_immutability_trigger_statements(
    *, include_department_id: bool
) -> list[str]:
    """Recreate SQLite policy_documents immutability triggers for v4 or v5 schema."""
    cols = (
        POLICY_DOCUMENT_IMMUTABLE_COLUMNS_V5
        if include_department_id
        else POLICY_DOCUMENT_IMMUTABLE_COLUMNS_V4
    )
    return _sqlite_controlled_table_statements(
        ControlledTransitionTableSpec(
            table_name="policy_documents",
            flag_column="is_active",
            immutable_columns=cols,
        )
    )


def sqlite_immutability_downgrade_statements() -> list[str]:
    """Return SQLite trigger drop statements in reverse creation order."""
    stmts: list[str] = []
    for spec in reversed(CONTROLLED_TRANSITION_SPECS):
        tbl = spec.table_name
        stmts.append(f"DROP TRIGGER IF EXISTS trg_{tbl}_controlled_update_content;")
        stmts.append(f"DROP TRIGGER IF EXISTS trg_{tbl}_controlled_update_flag;")
        stmts.append(f"DROP TRIGGER IF EXISTS trg_{tbl}_prevent_delete;")
    for tbl in reversed(APPEND_ONLY_TABLES):
        stmts.append(f"DROP TRIGGER IF EXISTS trg_{tbl}_prevent_delete;")
        stmts.append(f"DROP TRIGGER IF EXISTS trg_{tbl}_prevent_update;")
    return stmts


def postgresql_immutability_upgrade_statements() -> list[str]:
    """Return PostgreSQL PL/pgSQL functions and triggers enforcing Phase 5 immutability."""
    stmts: list[str] = [
        (
            "CREATE OR REPLACE FUNCTION fn_phase5_append_only_immutable()\n"
            "RETURNS TRIGGER AS $$\n"
            "BEGIN\n"
            "    RAISE EXCEPTION '% is immutable: % is forbidden', TG_TABLE_NAME, TG_OP;\n"
            "END;\n"
            "$$ LANGUAGE plpgsql;"
        )
    ]
    for tbl in APPEND_ONLY_TABLES:
        stmts.append(
            f"CREATE TRIGGER trg_{tbl}_prevent_update_delete\n"
            f"BEFORE UPDATE OR DELETE ON {tbl}\n"
            "FOR EACH ROW\n"
            "EXECUTE FUNCTION fn_phase5_append_only_immutable();"
        )

    for spec in CONTROLLED_TRANSITION_SPECS:
        tbl = spec.table_name
        fn_name = f"fn_phase5_{tbl}_controlled_update"
        stmts.append(_postgresql_controlled_function_statement(spec))
        stmts.append(
            f"CREATE TRIGGER trg_{tbl}_controlled_update_delete\n"
            f"BEFORE UPDATE OR DELETE ON {tbl}\n"
            "FOR EACH ROW\n"
            f"EXECUTE FUNCTION {fn_name}();"
        )
    return stmts


def postgresql_policy_document_immutability_function_statement(
    *, include_department_id: bool
) -> str:
    """Return PostgreSQL CREATE OR REPLACE FUNCTION for policy_documents v4/v5 columns."""
    cols = (
        POLICY_DOCUMENT_IMMUTABLE_COLUMNS_V5
        if include_department_id
        else POLICY_DOCUMENT_IMMUTABLE_COLUMNS_V4
    )
    return _postgresql_controlled_function_statement(
        ControlledTransitionTableSpec(
            table_name="policy_documents",
            flag_column="is_active",
            immutable_columns=cols,
        )
    )


def postgresql_policy_chunks_fts_upgrade_statements() -> list[str]:
    """Return PostgreSQL GIN tsvector index DDL matching normalized Turkish search."""
    return [
        "CREATE INDEX IF NOT EXISTS ix_policy_chunks_search_tsvector "
        "ON policy_chunks USING GIN (to_tsvector('simple', search_text_normalized));"
    ]


def postgresql_policy_chunks_fts_downgrade_statements() -> list[str]:
    """Drop PostgreSQL GIN tsvector index on policy_chunks."""
    return ["DROP INDEX IF EXISTS ix_policy_chunks_search_tsvector;"]


def postgresql_immutability_downgrade_statements() -> list[str]:
    """Return PostgreSQL trigger and function drop statements in reverse order."""
    stmts: list[str] = []
    for spec in reversed(CONTROLLED_TRANSITION_SPECS):
        tbl = spec.table_name
        stmts.append(f"DROP TRIGGER IF EXISTS trg_{tbl}_controlled_update_delete ON {tbl};")
        stmts.append(f"DROP FUNCTION IF EXISTS fn_phase5_{tbl}_controlled_update();")
    for tbl in reversed(APPEND_ONLY_TABLES):
        stmts.append(f"DROP TRIGGER IF EXISTS trg_{tbl}_prevent_update_delete ON {tbl};")
    stmts.append("DROP FUNCTION IF EXISTS fn_phase5_append_only_immutable();")
    return stmts