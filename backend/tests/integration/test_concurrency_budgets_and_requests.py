"""Concurrency integration tests for gapless sequences, optimistic locks, and drafts."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal

from app.core.authorization import CurrentUser
from app.core.database import create_session_factory
from app.core.exceptions import ConflictError
from app.models.procurement import DepartmentBudget, PurchaseRequest
from app.models.user import Role
from app.schemas.procurement import (
    BudgetCreateRequest,
    BudgetUpdateRequest,
    PurchaseRequestCreateRequest,
    PurchaseRequestItemInput,
)
from app.services.audit_service import AuditService
from fastapi import FastAPI
from sqlalchemy import select

from tests.conftest import SeededTestWorld


def _actor(user: object, role: Role) -> CurrentUser:
    from app.models.user import User

    assert isinstance(user, User)
    return CurrentUser(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        role=role,
        department_id=user.department_id,
        token_version=user.token_version,
        is_active=user.is_active,
    )


def test_parallel_16_request_creations_gapless_numbers_and_valid_audit_chain(
    test_app: FastAPI,
    seeded_world: SeededTestWorld,
) -> None:
    container = test_app.state.container
    emp_actor = _actor(seeded_world.employee_eng, Role.EMPLOYEE)
    today = datetime.now(UTC).date()
    quarter = ((today.month - 1) // 3) + 1
    barrier = threading.Barrier(16)

    def _create_one(idx: int) -> str:
        barrier.wait(timeout=10)
        payload = PurchaseRequestCreateRequest(
            title=f"Concurrent Server Req {idx:02d}",
            description="Automated concurrency sequence validation request.",
            category="IT_EQUIPMENT",
            currency="TRY",
            declared_amount=Decimal("5000.00"),
            fiscal_year=today.year,
            fiscal_quarter=quarter,
            items=[
                PurchaseRequestItemInput(
                    description=f"Part {idx:02d}",
                    quantity=Decimal("1.0000"),
                    unit="unit",
                    unit_price=Decimal("5000.00"),
                    tax_rate=Decimal("0.0000"),
                )
            ],
        )
        req = container.request_service.create_request(
            actor=emp_actor, payload=payload, client_ip="127.0.0.1"
        )
        return req.request_number

    with ThreadPoolExecutor(max_workers=16) as pool:
        numbers = list(pool.map(_create_one, range(16)))

    expected = [f"PR-{today.year}-{n:06d}" for n in range(1, 17)]
    assert sorted(numbers) == expected

    session_factory = create_session_factory(container.engine)
    with session_factory() as db:
        rows = list(db.execute(select(PurchaseRequest)).scalars().all())
        assert len(rows) == 16
        verify = AuditService.verify_chain(db)
        assert verify.valid is True
        assert verify.checked_count >= 17


def test_concurrent_budget_version_conflicts_and_draft_readonly_evaluations(
    test_app: FastAPI,
    seeded_world: SeededTestWorld,
) -> None:
    container = test_app.state.container
    fin_actor = _actor(seeded_world.finance, Role.FINANCE_OFFICER)
    emp_actor = _actor(seeded_world.employee_eng, Role.EMPLOYEE)
    today = datetime.now(UTC).date()
    quarter = ((today.month - 1) // 3) + 1

    budget = container.reference_service.create_budget(
        actor=fin_actor,
        payload=BudgetCreateRequest(
            department_id=seeded_world.dept_eng.id,
            fiscal_year=today.year,
            fiscal_quarter=quarter,
            category="IT_EQUIPMENT",
            allocated_amount=Decimal("60000.00"),
        ),
        client_ip="127.0.0.1",
    )

    # 8 concurrent optimistic-lock updates all claiming expected_version=1 -> exactly 1 succeeds
    barrier = threading.Barrier(8)

    def _compete_budget_update(idx: int) -> str:
        barrier.wait(timeout=10)
        try:
            updated = container.reference_service.update_budget(
                actor=fin_actor,
                budget_id=budget.id,
                payload=BudgetUpdateRequest(
                    allocated_amount=Decimal(f"{61000 + idx * 1000}.00"),
                    expected_version=1,
                    reason=f"Concurrent update attempt {idx}",
                ),
                client_ip="127.0.0.1",
            )
            return f"OK:{updated.version}"
        except ConflictError as exc:
            return f"CONFLICT:{exc.error_code}"

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(_compete_budget_update, range(8)))

    assert outcomes.count("OK:2") == 1
    assert outcomes.count("CONFLICT:VERSION_CONFLICT") == 7

    # Two concurrent DRAFT requests each for 45,000 against ~60,000 remaining budget
    # Phase 3 does NOT reserve budget for DRAFT requests: both pass read-only R003_BUDGET
    def _mk_draft(name: str) -> PurchaseRequest:
        return container.request_service.create_request(
            actor=emp_actor,
            payload=PurchaseRequestCreateRequest(
                title=name,
                description="Draft budget concurrency non-reservation check.",
                category="IT_EQUIPMENT",
                currency="TRY",
                declared_amount=Decimal("45000.00"),
                fiscal_year=today.year,
                fiscal_quarter=quarter,
                items=[
                    PurchaseRequestItemInput(
                        description="Cluster appliance",
                        quantity=Decimal("1.0000"),
                        unit="unit",
                        unit_price=Decimal("45000.00"),
                        tax_rate=Decimal("0.0000"),
                    )
                ],
            ),
            client_ip="127.0.0.1",
        )

    req_a = _mk_draft("Draft Alpha")
    req_b = _mk_draft("Draft Beta")

    eval_a = container.evaluation_service.evaluate_request(
        actor=emp_actor,
        request_id=req_a.id,
        expected_version=1,
        client_ip="127.0.0.1",
    )
    eval_b = container.evaluation_service.evaluate_request(
        actor=emp_actor,
        request_id=req_b.id,
        expected_version=1,
        client_ip="127.0.0.1",
    )

    r003_a = next(f for f in eval_a.findings if f.rule_code == "R003_BUDGET")
    r003_b = next(f for f in eval_b.findings if f.rule_code == "R003_BUDGET")
    assert r003_a.passed is True
    assert r003_b.passed is True

    session_factory = create_session_factory(container.engine)
    with session_factory() as db:
        b_final = db.execute(
            select(DepartmentBudget).where(DepartmentBudget.id == budget.id)
        ).scalar_one()
        assert str(b_final.committed_amount) == "0.00"
        assert AuditService.verify_chain(db).valid is True
