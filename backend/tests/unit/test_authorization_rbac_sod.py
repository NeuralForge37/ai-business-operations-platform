"""Unit tests for RBAC, department scoping, admin self-modification guards, and SoD."""

from __future__ import annotations

import uuid

import pytest
from app.core.authorization import (
    CurrentUser,
    assert_can_change_user_role,
    assert_can_deactivate_user,
    assert_can_read_department,
    assert_can_read_user,
    authorize_approval_decision,
)
from app.core.exceptions import ConflictError, ForbiddenError, UnauthorizedError
from app.models.user import Role


def _actor(role: Role, *, dept_id: uuid.UUID | None = None, active: bool = True) -> CurrentUser:
    return CurrentUser(
        id=uuid.uuid4(),
        email=f"{role.value}@corp.local",
        full_name=role.value,
        role=role,
        department_id=dept_id or uuid.uuid4(),
        token_version=1,
        is_active=active,
    )


def test_sod_blocks_self_approval_for_all_business_approver_roles() -> None:
    dept_id = uuid.uuid4()
    for approver_role in (
        Role.DEPARTMENT_MANAGER,
        Role.PROCUREMENT_OFFICER,
        Role.FINANCE_OFFICER,
    ):
        actor = _actor(approver_role, dept_id=dept_id)
        with pytest.raises(ForbiddenError) as exc:
            authorize_approval_decision(
                actor,
                requester_id=actor.id,
                target_department_id=dept_id,
                required_role=approver_role,
            )
        assert exc.value.error_code == "SOD_VIOLATION"


def test_system_admin_is_strictly_barred_from_financial_approval() -> None:
    dept_id = uuid.uuid4()
    admin = _actor(Role.SYSTEM_ADMIN, dept_id=dept_id)
    requester_id = uuid.uuid4()

    for step_role in (
        Role.DEPARTMENT_MANAGER,
        Role.PROCUREMENT_OFFICER,
        Role.FINANCE_OFFICER,
        Role.SYSTEM_ADMIN,
    ):
        with pytest.raises(ForbiddenError) as exc:
            authorize_approval_decision(
                admin,
                requester_id=requester_id,
                target_department_id=dept_id,
                required_role=step_role,
            )
        assert exc.value.error_code == "ADMIN_APPROVAL_PROHIBITED"


def test_department_manager_cannot_approve_other_department_and_succeeds_in_own() -> None:
    eng_id = uuid.uuid4()
    fin_id = uuid.uuid4()
    mgr = _actor(Role.DEPARTMENT_MANAGER, dept_id=eng_id)
    requester_id = uuid.uuid4()

    with pytest.raises(ForbiddenError) as exc:
        authorize_approval_decision(
            mgr,
            requester_id=requester_id,
            target_department_id=fin_id,
            required_role=Role.DEPARTMENT_MANAGER,
        )
    assert exc.value.error_code == "SCOPE_FORBIDDEN"

    # Valid approval: matching role, matching dept, different requester
    authorize_approval_decision(
        mgr,
        requester_id=requester_id,
        target_department_id=eng_id,
        required_role=Role.DEPARTMENT_MANAGER,
    )


def test_inactive_actor_and_role_mismatch_rejected_in_approval_decision() -> None:
    dept_id = uuid.uuid4()
    inactive = _actor(Role.FINANCE_OFFICER, dept_id=dept_id, active=False)
    with pytest.raises(UnauthorizedError):
        authorize_approval_decision(
            inactive,
            requester_id=uuid.uuid4(),
            target_department_id=dept_id,
            required_role=Role.FINANCE_OFFICER,
        )

    emp = _actor(Role.EMPLOYEE, dept_id=dept_id)
    with pytest.raises(ForbiddenError) as exc:
        authorize_approval_decision(
            emp,
            requester_id=uuid.uuid4(),
            target_department_id=dept_id,
            required_role=Role.DEPARTMENT_MANAGER,
        )
    assert exc.value.error_code == "INSUFFICIENT_ROLE"


def test_admin_self_role_change_self_deactivate_and_last_admin_protections() -> None:
    admin = _actor(Role.SYSTEM_ADMIN)
    with pytest.raises(ForbiddenError) as exc1:
        assert_can_change_user_role(
            admin,
            target_user_id=admin.id,
            target_current_role=Role.SYSTEM_ADMIN,
            new_role=Role.FINANCE_OFFICER,
            active_admin_count=2,
        )
    assert exc1.value.error_code == "SELF_ROLE_CHANGE_FORBIDDEN"

    with pytest.raises(ForbiddenError) as exc2:
        assert_can_deactivate_user(
            admin,
            target_user_id=admin.id,
            target_role=Role.SYSTEM_ADMIN,
            target_is_active=True,
            active_admin_count=2,
        )
    assert exc2.value.error_code == "SELF_DEACTIVATION_FORBIDDEN"

    other_admin = uuid.uuid4()
    with pytest.raises(ConflictError) as exc3:
        assert_can_change_user_role(
            admin,
            target_user_id=other_admin,
            target_current_role=Role.SYSTEM_ADMIN,
            new_role=Role.EMPLOYEE,
            active_admin_count=1,
        )
    assert exc3.value.error_code == "LAST_ADMIN_PROTECTED"


def test_department_and_user_read_scopes() -> None:
    eng_id = uuid.uuid4()
    fin_id = uuid.uuid4()
    emp = _actor(Role.EMPLOYEE, dept_id=eng_id)
    mgr = _actor(Role.DEPARTMENT_MANAGER, dept_id=eng_id)

    assert_can_read_department(emp, eng_id)
    with pytest.raises(ForbiddenError):
        assert_can_read_department(emp, fin_id)

    assert_can_read_user(emp, target_user_id=emp.id, target_department_id=eng_id)
    with pytest.raises(ForbiddenError):
        assert_can_read_user(emp, target_user_id=uuid.uuid4(), target_department_id=eng_id)

    assert_can_read_user(mgr, target_user_id=uuid.uuid4(), target_department_id=eng_id)
    with pytest.raises(ForbiddenError):
        assert_can_read_user(mgr, target_user_id=uuid.uuid4(), target_department_id=fin_id)
