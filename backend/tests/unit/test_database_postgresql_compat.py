"""Unit and dialect-compilation tests for PostgreSQL compatibility (NOT live DB tests)."""

from __future__ import annotations

import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from app.core.config import Settings
from app.core.database import (
    create_db_engine,
    create_session_factory,
    is_postgresql_url,
    is_sqlite_url,
    normalize_database_url,
    with_row_lock,
)
from app.core.types import ExactDecimal
from app.models import Base
from app.models.department import Department
from app.models.phase6_ddl import (
    postgresql_phase6_immutability_downgrade_statements,
    postgresql_phase6_immutability_upgrade_statements,
)
from app.models.phase6_hr_ddl import (
    postgresql_phase6_hr_immutability_downgrade_statements,
    postgresql_phase6_hr_immutability_upgrade_statements,
)
from app.models.procurement import DepartmentBudget
from app.models.session import RefreshSession
from app.models.user import Role, User
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.schema import CreateIndex, CreateTable

from tests.conftest import run_alembic_upgrade


class _FakeDialect:
    def __init__(self, name: str) -> None:
        self.name = name


class _FakeConnection:
    def __init__(self, dialect_name: str) -> None:
        self.dialect = _FakeDialect(dialect_name)


class _FakeSession:
    def __init__(self, dialect_name: str) -> None:
        self._conn = _FakeConnection(dialect_name)

    def connection(self) -> _FakeConnection:
        return self._conn


def test_database_url_detection_and_psycopg3_normalization() -> None:
    # SQLite remains untouched and default
    assert is_sqlite_url("sqlite:///./copilot_dev.db") is True
    assert is_postgresql_url("sqlite:///./copilot_dev.db") is False
    assert normalize_database_url("sqlite:///./copilot_dev.db") == "sqlite:///./copilot_dev.db"

    # Bare postgresql:// and legacy postgres:// normalize to psycopg v3 driver
    assert is_postgresql_url("postgresql://user:pass@db.example:5432/ops") is True
    assert is_postgresql_url("postgres://user:pass@db.example:5432/ops") is True
    assert (
        normalize_database_url("postgresql://user:pass@db.example:5432/ops")
        == "postgresql+psycopg://user:pass@db.example:5432/ops"
    )
    assert (
        normalize_database_url("postgres://user:pass@db.example:5432/ops")
        == "postgresql+psycopg://user:pass@db.example:5432/ops"
    )

    # Explicit drivers are preserved verbatim
    assert (
        normalize_database_url("postgresql+psycopg://user:pass@db.example:5432/ops")
        == "postgresql+psycopg://user:pass@db.example:5432/ops"
    )
    assert (
        normalize_database_url("postgresql+psycopg2://user:pass@db.example:5432/ops")
        == "postgresql+psycopg2://user:pass@db.example:5432/ops"
    )

    # Default Settings.DATABASE_URL stays SQLite
    cfg = Settings(
        APP_ENV="test",
        JWT_SECRET_KEY=SecretStr("x9K2mP7qR4vT8wZ1cB5nH3jL6fD0sA9yU2eW4"),
    )
    assert is_sqlite_url(cfg.DATABASE_URL) is True


def test_exact_decimal_binds_strict_decimal_on_postgresql_and_rejects_floats() -> None:
    pg_dialect = postgresql.dialect()
    sq_dialect = sqlite.dialect()
    col_type = ExactDecimal(14, 2)

    pg_impl = col_type.load_dialect_impl(pg_dialect)
    assert str(pg_impl) == "NUMERIC(14, 2)"

    bound_pg = col_type.process_bind_param("12345.675", pg_dialect)
    assert isinstance(bound_pg, Decimal)
    assert bound_pg == Decimal("12345.68")

    bound_sq = col_type.process_bind_param("12345.675", sq_dialect)
    assert isinstance(bound_sq, str)
    assert bound_sq == "12345.68"

    result_pg = col_type.process_result_value(Decimal("12345.68"), pg_dialect)
    assert isinstance(result_pg, Decimal)
    assert result_pg == Decimal("12345.68")

    with pytest.raises(TypeError, match="float is forbidden"):
        col_type.process_bind_param(123.45, pg_dialect)


def test_with_row_lock_compiles_for_update_only_on_postgresql() -> None:
    pg_dialect = postgresql.dialect()
    sq_dialect = sqlite.dialect()
    pg_session: Any = _FakeSession("postgresql")
    sq_session: Any = _FakeSession("sqlite")

    for stmt in (
        select(User).where(User.id == uuid.uuid4()),
        select(RefreshSession).where(RefreshSession.token_hash == "a" * 64),
        select(DepartmentBudget).where(DepartmentBudget.id == uuid.uuid4()),
    ):
        locked_pg = with_row_lock(stmt, pg_session)
        locked_sq = with_row_lock(stmt, sq_session)
        pg_sql = str(locked_pg.compile(dialect=pg_dialect))
        sq_sql = str(locked_sq.compile(dialect=sq_dialect))
        assert "FOR UPDATE" in pg_sql
        assert "FOR UPDATE" not in sq_sql

    skip_pg = with_row_lock(select(User), pg_session, skip_locked=True)
    assert "FOR UPDATE SKIP LOCKED" in str(skip_pg.compile(dialect=pg_dialect))


def test_user_row_lock_has_no_outer_join_on_postgresql_and_loads_department(
    tmp_path: Path,
) -> None:
    """Prevent PostgreSQL `FOR UPDATE cannot be applied to the nullable side of an outer join`."""
    pg_dialect = postgresql.dialect()
    pg_session: Any = _FakeSession("postgresql")

    locked_user_stmt = with_row_lock(select(User).where(User.id == uuid.uuid4()), pg_session)
    pg_sql = str(locked_user_stmt.compile(dialect=pg_dialect))
    upper_sql = pg_sql.upper()
    assert "FOR UPDATE" in upper_sql
    assert "LEFT OUTER JOIN" not in upper_sql
    assert "OUTER JOIN" not in upper_sql
    assert " JOIN " not in upper_sql

    # Ensure no ORM relationship across the entire metadata uses lazy="joined"
    joined_rels = [
        f"{mapper.class_.__name__}.{rel.key}"
        for mapper in Base.registry.mappers
        for rel in mapper.relationships
        if rel.lazy == "joined"
    ]
    assert joined_rels == []

    # Verify User.department still loads eagerly via selectin (safe even after session close)
    db_url = f"sqlite:///{(tmp_path / 'user_dept_selectin.db').as_posix()}"
    run_alembic_upgrade(db_url)
    engine = create_db_engine(db_url)
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as db:
            dept = Department(code="OPS_SEL", name="Operations Selectin", cost_center="CC-OPS")
            db.add(dept)
            db.flush()
            user = User(
                email="selectin.user@example.com",
                full_name="Selectin Test User",
                password_hash="argon2-placeholder",
                role=Role.EMPLOYEE.value,
                department_id=dept.id,
                is_active=True,
            )
            db.add(user)
            db.commit()
            user_id = user.id

        with session_factory() as db:
            loaded = db.execute(select(User).where(User.id == user_id)).scalar_one()

        # Session is closed; department must already be populated via lazy="selectin"
        assert loaded.department is not None
        assert loaded.department.code == "OPS_SEL"
        assert loaded.department.id == loaded.department_id
    finally:
        engine.dispose()


def test_all_orm_tables_and_phase6_triggers_compile_for_postgresql() -> None:
    pg_dialect = postgresql.dialect()
    compiled_tables: dict[str, str] = {}
    for table in Base.metadata.sorted_tables:
        ddl = str(CreateTable(table).compile(dialect=pg_dialect))
        idxs = "\n".join(
            str(CreateIndex(idx).compile(dialect=pg_dialect)) for idx in table.indexes
        )
        compiled_tables[table.name] = ddl + "\n" + idxs

    assert len(compiled_tables) >= 25
    assert "NUMERIC(14, 2)" in compiled_tables["department_budgets"]
    assert "NUMERIC(6, 2)" in compiled_tables["leave_balances"]
    assert "TIMESTAMP WITH TIME ZONE" in compiled_tables["audit_logs"]
    assert "WHERE is_default IS TRUE" in compiled_tables["work_calendar_configs"]

    p6_up = "\n".join(postgresql_phase6_immutability_upgrade_statements())
    p6_down = "\n".join(postgresql_phase6_immutability_downgrade_statements())
    assert "BEFORE UPDATE OR DELETE ON operational_task_events" in p6_up
    assert "DROP TRIGGER IF EXISTS trg_operational_task_events_prevent_modify" in p6_down

    hr_up = "\n".join(postgresql_phase6_hr_immutability_upgrade_statements())
    hr_down = "\n".join(postgresql_phase6_hr_immutability_downgrade_statements())
    assert "BEFORE UPDATE OR DELETE ON leave_balance_ledger" in hr_up
    assert "BEFORE UPDATE OR DELETE ON leave_approval_events" in hr_up
    assert "DROP FUNCTION IF EXISTS fn_phase6_hr_append_only_immutable();" in hr_down
