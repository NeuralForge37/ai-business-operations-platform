"""Phase 6 Step 2A database DDL helpers for cross-dialect HR append-only immutability."""

from __future__ import annotations

import sqlalchemy as sa

PHASE6_HR_APPEND_ONLY_TABLES: tuple[str, ...] = (
    "leave_balance_ledger",
    "leave_approval_events",
)


def sqlite_phase6_hr_immutability_upgrade_statements() -> list[str]:
    """Return SQLite BEFORE UPDATE / BEFORE DELETE immutability triggers for HR ledger/events."""
    stmts: list[str] = []
    for tbl in PHASE6_HR_APPEND_ONLY_TABLES:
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
    return stmts


def sqlite_phase6_hr_immutability_downgrade_statements() -> list[str]:
    """Return SQLite DROP TRIGGER statements for Phase 6 HR append-only tables."""
    stmts: list[str] = []
    for tbl in reversed(PHASE6_HR_APPEND_ONLY_TABLES):
        stmts.append(f"DROP TRIGGER IF EXISTS trg_{tbl}_prevent_delete;")
        stmts.append(f"DROP TRIGGER IF EXISTS trg_{tbl}_prevent_update;")
    return stmts


def postgresql_phase6_hr_immutability_upgrade_statements() -> list[str]:
    """Return PostgreSQL trigger function and triggers for Phase 6 HR append-only tables."""
    stmts: list[str] = [
        """CREATE OR REPLACE FUNCTION fn_phase6_hr_append_only_immutable()
RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION '% is immutable: % is forbidden', TG_TABLE_NAME, TG_OP;
END;
$$ LANGUAGE plpgsql;"""
    ]
    for tbl in PHASE6_HR_APPEND_ONLY_TABLES:
        stmts.append(
            f"CREATE TRIGGER trg_{tbl}_prevent_modify\n"
            f"BEFORE UPDATE OR DELETE ON {tbl}\n"
            "FOR EACH ROW\n"
            "EXECUTE FUNCTION fn_phase6_hr_append_only_immutable();"
        )
    return stmts


def postgresql_phase6_hr_immutability_downgrade_statements() -> list[str]:
    """Return PostgreSQL DROP TRIGGER / DROP FUNCTION statements for Phase 6 HR tables."""
    stmts: list[str] = []
    for tbl in reversed(PHASE6_HR_APPEND_ONLY_TABLES):
        stmts.append(f"DROP TRIGGER IF EXISTS trg_{tbl}_prevent_modify ON {tbl};")
    stmts.append("DROP FUNCTION IF EXISTS fn_phase6_hr_append_only_immutable();")
    return stmts


def install_phase6_hr_immutability(bind: sa.Connection) -> None:
    """Install dialect-appropriate immutability triggers for Phase 6 HR tables."""
    if bind.dialect.name == "sqlite":
        for stmt in sqlite_phase6_hr_immutability_upgrade_statements():
            bind.execute(sa.text(stmt))
    elif bind.dialect.name == "postgresql":
        for stmt in postgresql_phase6_hr_immutability_upgrade_statements():
            bind.execute(sa.text(stmt))


def drop_phase6_hr_immutability(bind: sa.Connection) -> None:
    """Drop dialect-appropriate immutability triggers for Phase 6 HR tables."""
    if bind.dialect.name == "sqlite":
        for stmt in sqlite_phase6_hr_immutability_downgrade_statements():
            bind.execute(sa.text(stmt))
    elif bind.dialect.name == "postgresql":
        for stmt in postgresql_phase6_hr_immutability_downgrade_statements():
            bind.execute(sa.text(stmt))
