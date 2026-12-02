"""Unit tests for Phase 6 Step 1A task state machine, overdue logic, RBAC/SoD, and PG DDL."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.core.authorization import (
    CurrentUser,
    assert_can_access_operational_tasks,
    assert_can_assign_or_handoff_operational_task,
    assert_can_create_operational_task,
    assert_can_update_operational_task_status,
    assert_can_view_operational_task,
)
from app.core.exceptions import ConflictError, ForbiddenError, UnauthorizedError
from app.models.approval import Notification
from app.models.phase6_ddl import (
    PHASE6_APPEND_ONLY_TABLES,
    postgresql_phase6_immutability_downgrade_statements,
    postgresql_phase6_immutability_upgrade_statements,
    sqlite_phase6_immutability_downgrade_statements,
    sqlite_phase6_immutability_upgrade_statements,
)
from app.models.task import (
    OperationalTask,
    OperationalTaskEvent,
    TaskStatus,
    TaskType,
)
from app.models.user import Role
from app.schemas.task import (
    OperationalTaskAssignRequest,
    OperationalTaskCreateRequest,
    OperationalTaskHandoffRequest,
    OperationalTaskStatusUpdateRequest,
)
from app.services.task_workflow_service import (
    ALLOWED_TASK_TRANSITIONS,
    compute_is_overdue,
)
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable


def _actor(
    role: Role,
    *,
    dept_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    is_active: bool = True,
) -> CurrentUser:
    return CurrentUser(
        id=user_id or uuid.uuid4(),
        email=f"{role.value}@test.local",
        full_name=f"User {role.value}",
        role=role,
        department_id=dept_id or uuid.uuid4(),
        token_version=1,
        is_active=is_active,
    )


def test_task_state_machine_and_dynamic_overdue_calculation() -> None:
    assert ALLOWED_TASK_TRANSITIONS[TaskStatus.COMPLETED] == frozenset()
    assert ALLOWED_TASK_TRANSITIONS[TaskStatus.CANCELLED] == frozenset()
    assert TaskStatus.IN_PROGRESS in ALLOWED_TASK_TRANSITIONS[TaskStatus.OPEN]
    assert TaskStatus.BLOCKED in ALLOWED_TASK_TRANSITIONS[TaskStatus.IN_PROGRESS]
    assert TaskStatus.COMPLETED in ALLOWED_TASK_TRANSITIONS[TaskStatus.BLOCKED]

    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    past = now - timedelta(hours=1)
    future = now + timedelta(hours=1)

    for active_status in (
        TaskStatus.OPEN.value,
        TaskStatus.IN_PROGRESS.value,
        TaskStatus.BLOCKED.value,
    ):
        assert compute_is_overdue(status=active_status, due_at=past, now=now) is True
        assert compute_is_overdue(status=active_status, due_at=future, now=now) is False
        assert compute_is_overdue(status=active_status, due_at=None, now=now) is False

    for terminal_status in (TaskStatus.COMPLETED.value, TaskStatus.CANCELLED.value):
        assert compute_is_overdue(status=terminal_status, due_at=past, now=now) is False


def test_task_schemas_reject_extra_fields_admin_role_and_naive_due_at() -> None:
    dept_id = uuid.uuid4()

    with pytest.raises(ValidationError):
        OperationalTaskCreateRequest(
            title="Valid task",
            assigned_department_id=dept_id,
            unexpected_field="nope",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        OperationalTaskCreateRequest(
            title="Assign to admin",
            assigned_department_id=dept_id,
            assigned_role=Role.SYSTEM_ADMIN,
        )

    with pytest.raises(ValidationError):
        OperationalTaskCreateRequest(
            title="Naive due date",
            assigned_department_id=dept_id,
            due_at=datetime(2026, 6, 1, 12, 0),  # naive datetime rejected
        )

    with pytest.raises(ValidationError):
        OperationalTaskAssignRequest(
            assigned_role=Role.SYSTEM_ADMIN,
            expected_version=1,
        )

    with pytest.raises(ValidationError):
        OperationalTaskHandoffRequest(
            target_department_id=dept_id,
            assigned_role=Role.SYSTEM_ADMIN,
            expected_version=1,
            reason="Cross department review",
        )

    with pytest.raises(ValidationError):
        OperationalTaskStatusUpdateRequest(
            status=TaskStatus.COMPLETED,
            expected_version=0,
        )


def test_authorization_matrix_for_system_admin_rbac_department_scope_and_sod() -> None:
    dept_a = uuid.uuid4()
    dept_b = uuid.uuid4()
    admin = _actor(Role.SYSTEM_ADMIN, dept_id=dept_a)
    inactive = _actor(Role.EMPLOYEE, dept_id=dept_a, is_active=False)
    emp_a = _actor(Role.EMPLOYEE, dept_id=dept_a)
    mgr_a = _actor(Role.DEPARTMENT_MANAGER, dept_id=dept_a)
    mgr_b = _actor(Role.DEPARTMENT_MANAGER, dept_id=dept_b)
    fin = _actor(Role.FINANCE_OFFICER, dept_id=dept_b)

    # Inactive user rejected
    with pytest.raises(UnauthorizedError) as exc_inact:
        assert_can_access_operational_tasks(inactive)
    assert exc_inact.value.error_code == "INACTIVE_ACCOUNT"

    # system_admin strictly barred from all task contents & actions (403)
    with pytest.raises(ForbiddenError) as exc_adm:
        assert_can_access_operational_tasks(admin)
    assert exc_adm.value.error_code == "ADMIN_TASK_ACCESS_PROHIBITED"

    with pytest.raises(ForbiddenError) as exc_adm_create:
        assert_can_create_operational_task(
            admin, target_department_id=dept_a, assigned_user_id=None, assigned_role=None
        )
    assert exc_adm_create.value.error_code == "ADMIN_TASK_ACCESS_PROHIBITED"

    # Employee creation boundaries
    assert_can_create_operational_task(
        emp_a, target_department_id=dept_a, assigned_user_id=emp_a.id, assigned_role=None
    )
    with pytest.raises(ForbiddenError):
        assert_can_create_operational_task(
            emp_a, target_department_id=dept_b, assigned_user_id=None, assigned_role=None
        )
    with pytest.raises(ForbiddenError):
        assert_can_create_operational_task(
            emp_a, target_department_id=dept_a, assigned_user_id=mgr_a.id, assigned_role=None
        )

    # Manager cross-department creation/handoff: queue OK, specific user in other dept forbidden
    assert_can_create_operational_task(
        mgr_a,
        target_department_id=dept_b,
        assigned_user_id=None,
        assigned_role=Role.FINANCE_OFFICER,
    )
    with pytest.raises(ForbiddenError):
        assert_can_create_operational_task(
            mgr_a, target_department_id=dept_b, assigned_user_id=fin.id, assigned_role=None
        )

    # PROCUREMENT_APPROVAL cannot be manually updated or reassigned
    with pytest.raises(ConflictError) as exc_sys:
        assert_can_update_operational_task_status(
            mgr_a,
            task_type=TaskType.PROCUREMENT_APPROVAL.value,
            created_by_user_id=emp_a.id,
            assigned_department_id=dept_a,
            assigned_user_id=None,
            assigned_role=Role.DEPARTMENT_MANAGER.value,
            target_status=TaskStatus.COMPLETED.value,
        )
    assert exc_sys.value.error_code == "APPROVAL_TASK_SYSTEM_MANAGED"

    with pytest.raises(ConflictError) as exc_sys_handoff:
        assert_can_assign_or_handoff_operational_task(
            mgr_a,
            task_type=TaskType.PROCUREMENT_APPROVAL.value,
            current_assigned_department_id=dept_a,
            current_assigned_role=Role.DEPARTMENT_MANAGER.value,
            target_department_id=dept_b,
            target_user_id=None,
            target_role=None,
        )
    assert exc_sys_handoff.value.error_code == "APPROVAL_TASK_SYSTEM_MANAGED"

    # PROCUREMENT_APPROVAL read scope + SoD enforcement
    assert_can_view_operational_task(
        mgr_a,
        task_type=TaskType.PROCUREMENT_APPROVAL.value,
        task_status=TaskStatus.OPEN.value,
        created_by_user_id=emp_a.id,
        completed_by_user_id=None,
        origin_department_id=dept_a,
        assigned_department_id=dept_a,
        assigned_user_id=None,
        assigned_role=Role.DEPARTMENT_MANAGER.value,
        procurement_requester_id=emp_a.id,
        actor_already_decided_workflow=False,
    )
    with pytest.raises(ForbiddenError) as exc_dept:
        assert_can_view_operational_task(
            mgr_b,
            task_type=TaskType.PROCUREMENT_APPROVAL.value,
            task_status=TaskStatus.OPEN.value,
            created_by_user_id=emp_a.id,
            completed_by_user_id=None,
            origin_department_id=dept_a,
            assigned_department_id=dept_a,
            assigned_user_id=None,
            assigned_role=Role.DEPARTMENT_MANAGER.value,
            procurement_requester_id=emp_a.id,
            actor_already_decided_workflow=False,
        )
    assert exc_dept.value.error_code == "SCOPE_FORBIDDEN"

    with pytest.raises(ForbiddenError) as exc_sod_self:
        assert_can_view_operational_task(
            mgr_a,
            task_type=TaskType.PROCUREMENT_APPROVAL.value,
            task_status=TaskStatus.OPEN.value,
            created_by_user_id=mgr_a.id,
            completed_by_user_id=None,
            origin_department_id=dept_a,
            assigned_department_id=dept_a,
            assigned_user_id=None,
            assigned_role=Role.DEPARTMENT_MANAGER.value,
            procurement_requester_id=mgr_a.id,
            actor_already_decided_workflow=False,
        )
    assert exc_sod_self.value.error_code == "SOD_VIOLATION"

    with pytest.raises(ForbiddenError) as exc_sod_acted:
        assert_can_view_operational_task(
            fin,
            task_type=TaskType.PROCUREMENT_APPROVAL.value,
            task_status=TaskStatus.OPEN.value,
            created_by_user_id=emp_a.id,
            completed_by_user_id=None,
            origin_department_id=dept_a,
            assigned_department_id=dept_a,
            assigned_user_id=None,
            assigned_role=Role.FINANCE_OFFICER.value,
            procurement_requester_id=emp_a.id,
            actor_already_decided_workflow=True,
        )
    assert exc_sod_acted.value.error_code == "SOD_VIOLATION"

    # Actor who completed a closed step may still read that closed step task
    assert_can_view_operational_task(
        fin,
        task_type=TaskType.PROCUREMENT_APPROVAL.value,
        task_status=TaskStatus.COMPLETED.value,
        created_by_user_id=emp_a.id,
        completed_by_user_id=fin.id,
        origin_department_id=dept_a,
        assigned_department_id=dept_a,
        assigned_user_id=None,
        assigned_role=Role.FINANCE_OFFICER.value,
        procurement_requester_id=emp_a.id,
        actor_already_decided_workflow=True,
    )


def test_phase6_ddl_sqlite_and_postgresql_symmetry_and_pg_compilation() -> None:
    assert PHASE6_APPEND_ONLY_TABLES == ("operational_task_events",)

    sq_up = sqlite_phase6_immutability_upgrade_statements()
    sq_down = sqlite_phase6_immutability_downgrade_statements()
    pg_up = postgresql_phase6_immutability_upgrade_statements()
    pg_down = postgresql_phase6_immutability_downgrade_statements()

    assert len(sq_up) == 2
    assert len(sq_down) == 2
    assert any("trg_operational_task_events_prevent_update" in s for s in sq_up)
    assert any("trg_operational_task_events_prevent_delete" in s for s in sq_up)
    assert any("fn_phase6_append_only_immutable" in s for s in pg_up)
    assert any("trg_operational_task_events_prevent_modify" in s for s in pg_up)
    assert any("DROP FUNCTION IF EXISTS fn_phase6_append_only_immutable" in s for s in pg_down)

    pg_dialect = postgresql.dialect()
    for table in (
        OperationalTask.__table__,
        OperationalTaskEvent.__table__,
        Notification.__table__,
    ):
        ddl = str(CreateTable(table).compile(dialect=pg_dialect))
        assert f"CREATE TABLE {table.name}" in ddl
        for idx in table.indexes:
            idx_sql = str(CreateIndex(idx).compile(dialect=pg_dialect))
            assert idx.name is not None and idx.name in idx_sql

    ev_ddl = str(CreateTable(OperationalTaskEvent.__table__).compile(dialect=pg_dialect))
    assert "audit_log_id UUID NOT NULL" in ev_ddl

    lock_task_sql = str(
        select(OperationalTask)
        .where(OperationalTask.id == uuid.uuid4())
        .with_for_update()
        .compile(dialect=pg_dialect)
    )
    assert "FOR UPDATE" in lock_task_sql

    lock_notif_sql = str(
        select(Notification)
        .where(Notification.id == uuid.uuid4())
        .with_for_update()
        .compile(dialect=pg_dialect)
    )
    assert "FOR UPDATE" in lock_notif_sql
