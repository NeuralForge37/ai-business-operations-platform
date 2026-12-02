"""Integration tests for idempotent, production-blocked demo_seed script."""

from __future__ import annotations

from pathlib import Path

import pytest
from app.core.config import Settings
from app.core.database import create_db_engine, create_session_factory
from app.models.department import Department
from app.models.procurement import DepartmentBudget, FXRate, PolicyRule, Vendor
from app.models.user import User
from app.seeds.demo_seed import seed_demo_data, seed_phase3_reference_data
from app.services.audit_service import AuditService
from pydantic import SecretStr
from sqlalchemy import func, select

from tests.conftest import run_alembic_upgrade


def test_demo_seed_is_idempotent_and_maintains_valid_audit_chain(tmp_path: Path) -> None:
    db_file = tmp_path / "seed_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    run_alembic_upgrade(db_url)

    settings = Settings(
        APP_ENV="test",
        DATABASE_URL=db_url,
        JWT_SECRET_KEY=SecretStr("K9!mP4#xQ8@zL2$vN7^wR5&tY1*bC6(fD3)hJ0+s"),
        ARGON2_MEMORY_COST=1024,
        ARGON2_TIME_COST=1,
        ARGON2_PARALLELISM=1,
        ARGON2_MAX_CONCURRENT=2,
    )

    first = seed_demo_data(settings)
    assert first.created_departments == 3
    assert first.created_users == 7
    assert len(first.credentials) == 7

    # Second execution must create 0 duplicates
    second = seed_demo_data(settings)
    assert second.created_departments == 0
    assert second.created_users == 0
    assert second.skipped_existing == 10
    assert second.credentials == ()

    engine = create_db_engine(db_url)
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as db:
            dept_count = db.execute(select(func.count(Department.id))).scalar_one()
            user_count = db.execute(select(func.count(User.id))).scalar_one()
            assert dept_count == 3
            assert user_count == 7
            verify = AuditService.verify_chain(db)
            assert verify.valid is True
            assert verify.checked_count == 10
    finally:
        engine.dispose()


def test_demo_seed_refuses_to_run_in_production() -> None:
    prod_settings = Settings(
        APP_ENV="production",
        DATABASE_URL="sqlite:///./ignored.db",
        JWT_SECRET_KEY=SecretStr("K9!mP4#xQ8@zL2$vN7^wR5&tY1*bC6(fD3)hJ0+s"),
        COOKIE_SECURE=True,
    )
    with pytest.raises(RuntimeError, match="forbidden in production"):
        seed_demo_data(prod_settings)
    with pytest.raises(RuntimeError, match="forbidden in production"):
        seed_phase3_reference_data(prod_settings)


def test_phase3_reference_seed_is_idempotent(tmp_path: Path) -> None:
    db_file = tmp_path / "seed_phase3_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    run_alembic_upgrade(db_url)

    settings = Settings(
        APP_ENV="test",
        DATABASE_URL=db_url,
        JWT_SECRET_KEY=SecretStr("K9!mP4#xQ8@zL2$vN7^wR5&tY1*bC6(fD3)hJ0+s"),
        ARGON2_MEMORY_COST=1024,
        ARGON2_TIME_COST=1,
        ARGON2_PARALLELISM=1,
        ARGON2_MAX_CONCURRENT=2,
    )
    seed_demo_data(settings)
    first_p3 = seed_phase3_reference_data(settings)
    assert first_p3.created_fx_rates == 2
    assert first_p3.created_vendors == 4
    assert first_p3.created_budgets == 4
    assert first_p3.created_policy_rules == 4
    assert first_p3.skipped_existing == 0

    second_p3 = seed_phase3_reference_data(settings)
    assert second_p3.created_fx_rates == 0
    assert second_p3.created_vendors == 0
    assert second_p3.created_budgets == 0
    assert second_p3.created_policy_rules == 0
    assert second_p3.skipped_existing == 14

    engine = create_db_engine(db_url)
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as db:
            assert db.execute(select(func.count(FXRate.id))).scalar_one() == 2
            assert db.execute(select(func.count(Vendor.id))).scalar_one() == 4
            assert db.execute(select(func.count(DepartmentBudget.id))).scalar_one() == 4
            assert db.execute(select(func.count(PolicyRule.id))).scalar_one() == 4
            assert AuditService.verify_chain(db).valid is True
    finally:
        engine.dispose()
