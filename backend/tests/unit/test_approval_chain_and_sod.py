"""Unit tests for ApprovalChainBuilder, cross-step SoD, decision projections, and row locks."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from app.core.authorization import (
    CurrentUser,
    assert_can_cancel_approved_request,
    assert_can_list_pending_approvals,
    authorize_approval_step_decision,
    project_approval_decision_for_actor,
    project_approval_workflow_budget_for_actor,
)
from app.core.database import with_row_lock
from app.core.exceptions import ConflictError, ForbiddenError
from app.models.approval import ApprovalDecision, ApprovalWorkflow
from app.models.procurement import DepartmentBudget, RiskLevel
from app.models.user import Role
from app.rules import build_approval_chain
from sqlalchemy import select
from sqlalchemy.dialects import postgresql, sqlite


def _user(
    role: Role,
    *,
    user_id: uuid.UUID | None = None,
    dept_id: uuid.UUID | None = None,
) -> CurrentUser:
    return CurrentUser(
        id=user_id or uuid.uuid4(),
        email=f"{role.value}@corp-test.example",
        full_name=f"Test {role.value}",
        role=role,
        department_id=dept_id or uuid.uuid4(),
        token_version=1,
        is_active=True,
    )


def _counts(mgr: int = 1, proc: int = 1, fin: int = 1) -> dict[Role, int]:
    return {
        Role.DEPARTMENT_MANAGER: mgr,
        Role.PROCUREMENT_OFFICER: proc,
        Role.FINANCE_OFFICER: fin,
    }


def test_approval_chain_tiers_escalations_dedup_and_canonical_order() -> None:
    cfg = {"approval_tier_1_max": "25000.00", "approval_tier_2_max": "100000.00"}

    # Tier 1 (<= 25K, LOW risk, no failed checks) -> 1 step
    p1 = build_approval_chain(
        base_currency_amount=Decimal("25000.00"),
        risk_level=RiskLevel.LOW,
        failed_rule_codes=[],
        requester_role=Role.EMPLOYEE,
        eligible_other_counts=_counts(),
        policy_config=cfg,
    )
    assert p1.roles == (Role.DEPARTMENT_MANAGER,)
    assert p1.adjustments == ()

    # Tier 2 (25,000.01 .. 100,000.00) -> 2 steps
    p2 = build_approval_chain(
        base_currency_amount=Decimal("25000.01"),
        risk_level=RiskLevel.LOW,
        failed_rule_codes=[],
        requester_role=Role.EMPLOYEE,
        eligible_other_counts=_counts(),
        policy_config=cfg,
    )
    assert p2.roles == (Role.DEPARTMENT_MANAGER, Role.PROCUREMENT_OFFICER)

    # Tier 3 (> 100K) -> 3 canonical steps without system_admin
    p3 = build_approval_chain(
        base_currency_amount=Decimal("100000.01"),
        risk_level=RiskLevel.LOW,
        failed_rule_codes=[],
        requester_role=Role.EMPLOYEE,
        eligible_other_counts=_counts(),
        policy_config=cfg,
    )
    assert p3.roles == (
        Role.DEPARTMENT_MANAGER,
        Role.PROCUREMENT_OFFICER,
        Role.FINANCE_OFFICER,
    )
    assert Role.SYSTEM_ADMIN not in p3.roles

    # Escalation on R004_VENDOR / R008_SPLIT_PURCHASE and HIGH/CRITICAL risk (deduplicated)
    p_esc = build_approval_chain(
        base_currency_amount=Decimal("5000.00"),
        risk_level=RiskLevel.HIGH,
        failed_rule_codes=["R004_VENDOR", "R008_SPLIT_PURCHASE", "R003_BUDGET"],
        requester_role=Role.EMPLOYEE,
        eligible_other_counts=_counts(),
        policy_config=cfg,
    )
    assert p_esc.roles == (
        Role.DEPARTMENT_MANAGER,
        Role.PROCUREMENT_OFFICER,
        Role.FINANCE_OFFICER,
    )


def test_approval_chain_sole_approver_sod_escalations_and_rejection() -> None:
    cfg = {"approval_tier_1_max": "25000.00", "approval_tier_2_max": "100000.00"}

    # Sole department manager submits low-value request -> escalates to procurement + finance
    p_mgr = build_approval_chain(
        base_currency_amount=Decimal("10000.00"),
        risk_level=RiskLevel.LOW,
        failed_rule_codes=[],
        requester_role=Role.DEPARTMENT_MANAGER,
        eligible_other_counts=_counts(mgr=0, proc=1, fin=1),
        policy_config=cfg,
    )
    assert p_mgr.roles == (Role.PROCUREMENT_OFFICER, Role.FINANCE_OFFICER)
    assert "REQUESTER_IS_SOLE_DEPT_MANAGER_ESCALATED" in p_mgr.adjustments

    # Sole procurement officer on tier 2 -> escalates procurement to finance
    p_proc = build_approval_chain(
        base_currency_amount=Decimal("50000.00"),
        risk_level=RiskLevel.LOW,
        failed_rule_codes=[],
        requester_role=Role.PROCUREMENT_OFFICER,
        eligible_other_counts=_counts(mgr=1, proc=0, fin=1),
        policy_config=cfg,
    )
    assert p_proc.roles == (Role.DEPARTMENT_MANAGER, Role.FINANCE_OFFICER)
    assert "REQUESTER_IS_SOLE_PROCUREMENT_ESCALATED" in p_proc.adjustments

    # Sole finance officer cannot bypass finance sign-off
    with pytest.raises(ConflictError) as exc_info:
        build_approval_chain(
            base_currency_amount=Decimal("150000.00"),
            risk_level=RiskLevel.LOW,
            failed_rule_codes=[],
            requester_role=Role.FINANCE_OFFICER,
            eligible_other_counts=_counts(mgr=1, proc=1, fin=0),
            policy_config=cfg,
        )
    assert exc_info.value.error_code == "NO_ELIGIBLE_SOD_APPROVER"


def test_cross_step_sod_queues_and_role_projections() -> None:
    dept_id = uuid.uuid4()
    req_owner = uuid.uuid4()
    prior_actor = uuid.uuid4()

    mgr = _user(Role.DEPARTMENT_MANAGER, dept_id=dept_id)
    proc_same_person = _user(Role.PROCUREMENT_OFFICER, user_id=prior_actor)
    emp = _user(Role.EMPLOYEE, dept_id=dept_id)
    fin = _user(Role.FINANCE_OFFICER, dept_id=dept_id)
    admin = _user(Role.SYSTEM_ADMIN, dept_id=dept_id)

    # First step succeeds for eligible dept manager
    authorize_approval_step_decision(
        mgr,
        requester_id=req_owner,
        target_department_id=dept_id,
        required_role=Role.DEPARTMENT_MANAGER,
        prior_actor_ids_in_workflow=(),
    )

    # Same user after role change to procurement_officer cannot decide Step 2 in same workflow
    with pytest.raises(ForbiddenError) as exc_dup:
        authorize_approval_step_decision(
            proc_same_person,
            requester_id=req_owner,
            target_department_id=dept_id,
            required_role=Role.PROCUREMENT_OFFICER,
            prior_actor_ids_in_workflow=(prior_actor,),
        )
    assert exc_dup.value.error_code == "SOD_DUPLICATE_APPROVER"

    assert_can_list_pending_approvals(mgr)
    assert_can_list_pending_approvals(proc_same_person)
    assert_can_cancel_approved_request(fin)
    for denied in (emp, admin):
        with pytest.raises(ForbiddenError):
            assert_can_list_pending_approvals(denied)
    for denied_cancel in (emp, mgr, proc_same_person, admin):
        with pytest.raises(ForbiddenError):
            assert_can_cancel_approved_request(denied_cancel)

    now = datetime.now(UTC)
    dec = ApprovalDecision(
        id=uuid.uuid4(),
        workflow_id=uuid.uuid4(),
        step_id=uuid.uuid4(),
        request_id=uuid.uuid4(),
        evaluation_id=uuid.uuid4(),
        decided_by=fin.id,
        actor_role_at_decision=Role.FINANCE_OFFICER.value,
        decision="APPROVE",
        reason="Q2 hardware budget confirmed and reserved.",
        request_version=5,
        payload_hash="a" * 64,
        budget_reserved_amount=Decimal("45000.00"),
        decided_at=now,
    )
    wf = ApprovalWorkflow(
        id=dec.workflow_id,
        request_id=dec.request_id,
        cycle_no=1,
        evaluation_id=dec.evaluation_id,
        request_version_at_submit=4,
        current_request_version=6,
        documents_digest_at_submit="b" * 64,
        status="APPROVED",
        current_step_order=3,
        total_steps=3,
        chain_snapshot_json="{}",
        reserved_budget_id=uuid.uuid4(),
        reserved_amount=Decimal("45000.00"),
        reservation_status="COMMITTED",
        release_reason="Vendor withdrew offer",
        started_by=req_owner,
        started_at=now,
    )

    emp_proj = project_approval_decision_for_actor(emp, dec)
    assert emp_proj["reason"] == dec.reason
    assert emp_proj["budget_reserved_amount"] is None
    assert project_approval_workflow_budget_for_actor(emp, wf) == (None, None, None)

    admin_proj = project_approval_decision_for_actor(admin, dec)
    assert admin_proj["reason"] is None
    assert admin_proj["summary_only"] is True
    assert admin_proj["budget_reserved_amount"] is None
    assert project_approval_workflow_budget_for_actor(admin, wf) == (None, None, None)

    fin_proj = project_approval_decision_for_actor(fin, dec)
    assert fin_proj["reason"] == dec.reason
    assert fin_proj["budget_reserved_amount"] == Decimal("45000.00")
    assert project_approval_workflow_budget_for_actor(fin, wf)[1] == Decimal("45000.00")


def test_with_row_lock_compiles_for_update_on_postgresql_and_omits_on_sqlite() -> None:
    base_stmt = select(DepartmentBudget)

    pg_db = MagicMock()
    pg_db.connection.return_value.dialect.name = "postgresql"
    pg_stmt = with_row_lock(base_stmt, pg_db)
    pg_sql = str(pg_stmt.compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE" in pg_sql

    sq_db = MagicMock()
    sq_db.connection.return_value.dialect.name = "sqlite"
    sq_stmt = with_row_lock(base_stmt, sq_db)
    sq_sql = str(sq_stmt.compile(dialect=sqlite.dialect()))
    assert "FOR UPDATE" not in sq_sql
