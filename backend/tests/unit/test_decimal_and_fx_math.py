"""Unit tests for strict Decimal math, ROUND_HALF_UP, and ExactDecimal SQL comparison ban."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from app.core.database import create_db_engine, create_session_factory, run_locked_write_transaction
from app.core.types import (
    ExactDecimal,
    quantize_fx_rate,
    quantize_money,
    quantize_qty,
    quantize_tax_rate,
)
from app.models.department import Department
from app.models.procurement import DepartmentBudget, FXRate
from app.models.user import Role, User
from sqlalchemy import select


def test_round_half_up_and_rejects_float_or_non_finite() -> None:
    assert quantize_money("0.005") == Decimal("0.01")
    assert quantize_money("10.015") == Decimal("10.02")
    assert quantize_money("0.10") + quantize_money("0.20") == Decimal("0.30")
    assert quantize_qty("2.3455") == Decimal("2.346")
    assert quantize_tax_rate("0.2") == Decimal("0.2000")
    assert quantize_fx_rate("34.1234565") == Decimal("34.123457")

    with pytest.raises(TypeError, match="float is forbidden"):
        quantize_money(12.34)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="Non-finite"):
        quantize_money(Decimal("NaN"))

    with pytest.raises(ValueError, match="Non-finite"):
        quantize_money(Decimal("Infinity"))


def test_exact_decimal_forbids_sql_numeric_comparisons_and_preserves_precision(
    tmp_path: Path,
) -> None:
    # 1. Direct SQL comparisons on ExactDecimal columns must raise TypeError (prevents SQLite
    # lexicographical bug where "9000.00" > "25000.00" > "100000.00" in TEXT)
    with pytest.raises(TypeError, match="forbidden"):
        _ = DepartmentBudget.allocated_amount > Decimal("25000.00")
    with pytest.raises(TypeError, match="forbidden"):
        _ = DepartmentBudget.allocated_amount < Decimal("25000.00")
    with pytest.raises(TypeError, match="forbidden"):
        _ = DepartmentBudget.allocated_amount >= Decimal("25000.00")
    with pytest.raises(TypeError, match="forbidden"):
        _ = DepartmentBudget.allocated_amount <= Decimal("25000.00")
    with pytest.raises(TypeError, match="forbidden"):
        _ = DepartmentBudget.allocated_amount + Decimal("1.00")
    with pytest.raises(TypeError, match="forbidden"):
        _ = FXRate.rate - Decimal("1.000000")

    # 2. Verify round-trip precision and lexicographical vs numeric correctness via SQLite
    db_file = tmp_path / "exact_dec.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    backend_dir = Path(__file__).resolve().parents[2]
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    import os

    old_env = os.environ.pop("DATABASE_URL", None)
    try:
        command.upgrade(cfg, "head")
    finally:
        if old_env is not None:
            os.environ["DATABASE_URL"] = old_env

    engine = create_db_engine(db_url)
    session_factory = create_session_factory(engine)
    try:
        def _seed(tx_db: object) -> None:
            from sqlalchemy.orm import Session

            assert isinstance(tx_db, Session)
            dept = Department(code="ENG", name="Engineering", cost_center="CC-1")
            tx_db.add(dept)
            tx_db.flush()
            user = User(
                email="fin@corp-test.example",
                full_name="Fin",
                password_hash="h",
                role=Role.FINANCE_OFFICER.value,
                department_id=dept.id,
            )
            tx_db.add(user)
            tx_db.flush()

            for cat, amt in (
                ("CAT_9K", Decimal("9000.00")),
                ("CAT_25K", Decimal("25000.00")),
                ("CAT_100K", Decimal("100000.00")),
            ):
                tx_db.add(
                    DepartmentBudget(
                        department_id=dept.id,
                        fiscal_year=2026,
                        fiscal_quarter=1,
                        category=cat,
                        currency="TRY",
                        allocated_amount=amt,
                        committed_amount=Decimal("0.00"),
                        spent_amount=Decimal("0.00"),
                    )
                )
            tx_db.add(
                FXRate(
                    from_currency="USD",
                    to_currency="TRY",
                    rate=Decimal("34.123456"),
                    effective_date=date(2026, 11, 1),
                    source="TCMB_DEMO",
                    created_by=user.id,
                )
            )

        run_locked_write_transaction(engine, _seed)

        with session_factory() as db:
            budgets = db.execute(select(DepartmentBudget)).scalars().all()
            amounts = sorted(b.allocated_amount for b in budgets)
            assert amounts == [
                Decimal("9000.00"),
                Decimal("25000.00"),
                Decimal("100000.00"),
            ]
            assert sum(amounts, Decimal("0.00")) == Decimal("134000.00")

            fx = db.execute(select(FXRate)).scalar_one()
            assert fx.rate == Decimal("34.123456")

        col_type = ExactDecimal(14, 2)
        with pytest.raises(TypeError, match="float is forbidden"):
            col_type.process_bind_param(1.23, engine.dialect)
    finally:
        engine.dispose()
