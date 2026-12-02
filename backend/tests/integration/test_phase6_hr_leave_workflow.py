"""Integration, concurrency, and security tests for Phase 6 Step 2C Leave Workflow."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal

import pytest
from app.core.authorization import CurrentUser
from app.core.database import run_locked_write_transaction
from app.core.exceptions import ConflictError, ForbiddenError, ValidationDomainError
from app.models.approval import Notification, NotificationSourceDomain
from app.models.audit import AuditLog
from app.models.department import Department
from app.models.hr import (
    AccrualMode,
    LeaveApprovalEventType,
    LeaveBalance,
    LeaveBalanceLedgerEntryType,
    LeaveRequestStatus,
)
from app.models.task import OperationalTask, TaskResolutionCode, TaskStatus, TaskType
from app.models.user import Role, User
from app.schemas.hr import (
    EmployeeProfileCreateRequest,
    LeaveAccrualRunRequest,
    LeaveDecisionAction,
    LeavePolicyCreateRequest,
    LeaveRequestCancelRequest,
    LeaveRequestCreateRequest,
    LeaveRequestDecisionRequest,
    LeaveRequestSubmitRequest,
    LeaveRequestUpdateRequest,
    LeaveTypeCreateRequest,
    PublicHolidayCreateRequest,
    WorkCalendarCreateRequest,
)
from app.schemas.task import OperationalTaskStatusUpdateRequest
from app.services.audit_service import AuditService
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import DatabaseError
from sqlalchemy.orm import Session

from tests.conftest import SeededTestWorld


def _actor(user: User) -> CurrentUser:
    return CurrentUser(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        role=Role(user.role),
        department_id=user.department_id,
        token_version=user.token_version,
        is_active=user.is_active,
    )


def _setup_hr_world(
    app: FastAPI, world: SeededTestWorld
) -> dict[str, CurrentUser | uuid.UUID]:
    """Seed HR dept, two HR officers, an upper manager, calendar, leave types, and balances."""
    container = app.state.container
    pw_hash = container.password_service.hash_password(world.password)

    def _seed_users(tx_db: Session) -> tuple[User, User, User, User]:
        dept_hr = Department(code="HR", name="Human Resources", cost_center="CC-400")
        tx_db.add(dept_hr)
        tx_db.flush()

        hr_1 = User(
            id=uuid.uuid4(),
            email="hr1@corp-test.example",
            full_name="HR One",
            password_hash=pw_hash,
            role=Role.HR_OFFICER.value,
            department_id=dept_hr.id,
            is_active=True,
            token_version=1,
        )
        hr_2 = User(
            id=uuid.uuid4(),
            email="hr2@corp-test.example",
            full_name="HR Two",
            password_hash=pw_hash,
            role=Role.HR_OFFICER.value,
            department_id=dept_hr.id,
            is_active=True,
            token_version=1,
        )
        upper_mgr = User(
            id=uuid.uuid4(),
            email="vp.eng@corp-test.example",
            full_name="VP Engineering",
            password_hash=pw_hash,
            role=Role.DEPARTMENT_MANAGER.value,
            department_id=world.dept_eng.id,
            is_active=True,
            token_version=1,
        )
        mgr_eng_2 = User(
            id=uuid.uuid4(),
            email="mgr2.eng@corp-test.example",
            full_name="Mgr Eng Two",
            password_hash=pw_hash,
            role=Role.DEPARTMENT_MANAGER.value,
            department_id=world.dept_eng.id,
            is_active=True,
            token_version=1,
        )
        tx_db.add_all([hr_1, hr_2, upper_mgr, mgr_eng_2])
        tx_db.flush()
        return hr_1, hr_2, upper_mgr, mgr_eng_2

    hr1_u, hr2_u, upper_u, mgr2_u = run_locked_write_transaction(
        container.engine, _seed_users
    )
    hr1 = _actor(hr1_u)
    hr2 = _actor(hr2_u)
    upper = _actor(upper_u)
    mgr2 = _actor(mgr2_u)
    emp_eng = _actor(world.employee_eng)
    emp_fin = _actor(world.employee_fin)
    mgr_eng = _actor(world.manager_eng)
    mgr_fin = _actor(world.manager_fin)

    pol_svc = container.leave_policy_service
    prof_svc = container.hr_profile_service

    pol_svc.create_work_calendar(
        actor=hr1,
        payload=WorkCalendarCreateRequest(
            code="TR_STD", name="Standard Mon-Fri", weekend_days=[5, 6], is_default=True
        ),
        client_ip="127.0.0.1",
    )
    pol_svc.create_public_holiday(
        actor=hr1,
        payload=PublicHolidayCreateRequest(
            calendar_code="TR_STD",
            holiday_date=date(2026, 4, 23),
            name="National Day",
            day_fraction=Decimal("1.00"),
        ),
        client_ip="127.0.0.1",
    )

    lt_one_step = pol_svc.create_leave_type(
        actor=hr1,
        payload=LeaveTypeCreateRequest(
            code="ANNUAL_1STEP",
            name_tr="Yıllık İzin (Tek Onay)",
            name_en="Annual Leave Single Step",
            deducts_from_balance=True,
            requires_second_approval=False,
            allow_half_day=True,
        ),
        client_ip="127.0.0.1",
    )
    lt_two_step = pol_svc.create_leave_type(
        actor=hr1,
        payload=LeaveTypeCreateRequest(
            code="ANNUAL_2STEP",
            name_tr="Yıllık İzin (İki Onay)",
            name_en="Annual Leave Two Step",
            deducts_from_balance=True,
            requires_second_approval=True,
            second_approval_role=Role.HR_OFFICER,
            allow_half_day=True,
        ),
        client_ip="127.0.0.1",
    )
    for lt in (lt_one_step, lt_two_step):
        pol_svc.create_leave_policy(
            actor=hr1,
            payload=LeavePolicyCreateRequest(
                policy_code=f"POL_{lt.code}",
                leave_type_id=lt.id,
                min_tenure_months=0,
                max_tenure_months=None,
                annual_entitlement_days=Decimal("10.00"),
                carryover_cap_days=Decimal("0.00"),
                accrual_mode=AccrualMode.ANNUAL_GRANT,
                effective_from=date(2025, 1, 1),
                reason="Test accrual policy",
            ),
            client_ip="127.0.0.1",
        )

    # Profiles: emp_eng -> mgr_eng -> upper; emp_fin -> None (dept pool); mgr_fin -> None (HR pool)
    prof_svc.create_employee_profile(
        actor=hr1,
        payload=EmployeeProfileCreateRequest(
            user_id=upper.id,
            employee_number="EMP-VP1",
            calendar_code="TR_STD",
            job_title="VP Engineering",
            hire_date=date(2020, 1, 1),
        ),
        client_ip="127.0.0.1",
    )
    prof_svc.create_employee_profile(
        actor=hr1,
        payload=EmployeeProfileCreateRequest(
            user_id=mgr_eng.id,
            employee_number="EMP-MGR1",
            manager_user_id=upper.id,
            calendar_code="TR_STD",
            job_title="Eng Manager",
            hire_date=date(2021, 1, 1),
        ),
        client_ip="127.0.0.1",
    )
    prof_svc.create_employee_profile(
        actor=hr1,
        payload=EmployeeProfileCreateRequest(
            user_id=mgr2.id,
            employee_number="EMP-MGR2",
            calendar_code="TR_STD",
            job_title="Eng Manager 2",
            hire_date=date(2021, 6, 1),
        ),
        client_ip="127.0.0.1",
    )
    prof_svc.create_employee_profile(
        actor=hr1,
        payload=EmployeeProfileCreateRequest(
            user_id=emp_eng.id,
            employee_number="EMP-ENG1",
            manager_user_id=mgr_eng.id,
            calendar_code="TR_STD",
            job_title="Engineer",
            hire_date=date(2023, 1, 1),
        ),
        client_ip="127.0.0.1",
    )
    prof_svc.create_employee_profile(
        actor=hr1,
        payload=EmployeeProfileCreateRequest(
            user_id=mgr_fin.id,
            employee_number="EMP-MGRF",
            calendar_code="TR_STD",
            job_title="Fin Manager",
            hire_date=date(2021, 1, 1),
        ),
        client_ip="127.0.0.1",
    )
    prof_svc.create_employee_profile(
        actor=hr1,
        payload=EmployeeProfileCreateRequest(
            user_id=emp_fin.id,
            employee_number="EMP-FIN1",
            calendar_code="TR_STD",
            job_title="Fin Analyst",
            hire_date=date(2023, 1, 1),
        ),
        client_ip="127.0.0.1",
    )

    # Grant 10.00 days balance for 2026
    for uid in (emp_eng.id, emp_fin.id, mgr_eng.id, mgr_fin.id):
        for lt in (lt_one_step, lt_two_step):
            pol_svc.run_leave_accrual(
                actor=hr1,
                payload=LeaveAccrualRunRequest(
                    employee_user_id=uid,
                    leave_type_id=lt.id,
                    accrual_year=2026,
                    as_of_date=date(2026, 1, 15),
                    reason="2026 annual grant",
                ),
                client_ip="127.0.0.1",
            )

    return {
        "hr1": hr1,
        "hr2": hr2,
        "upper": upper,
        "mgr2": mgr2,
        "emp_eng": emp_eng,
        "emp_fin": emp_fin,
        "mgr_eng": mgr_eng,
        "mgr_fin": mgr_fin,
        "lt_one_step_id": lt_one_step.id,
        "lt_two_step_id": lt_two_step.id,
    }


def _get_balance(
    app: FastAPI, *, employee_id: uuid.UUID, leave_type_id: uuid.UUID, year: int = 2026
) -> LeaveBalance:
    with app.state.container.session_factory() as db:
        return db.execute(
            select(LeaveBalance).where(
                LeaveBalance.employee_user_id == employee_id,
                LeaveBalance.leave_type_id == leave_type_id,
                LeaveBalance.accrual_year == year,
            )
        ).scalar_one()


def test_single_step_and_two_step_leave_approval_with_tasks_notifications_and_balance_commit(
    test_app: FastAPI, seeded_world: SeededTestWorld
) -> None:
    ctx = _setup_hr_world(test_app, seeded_world)
    container = test_app.state.container
    wf = container.leave_workflow_service
    tasks_svc = container.task_workflow_service
    notif_svc = container.notification_service

    emp_eng = ctx["emp_eng"]
    mgr_eng = ctx["mgr_eng"]
    mgr_fin = ctx["mgr_fin"]
    hr1 = ctx["hr1"]
    lt_one = ctx["lt_one_step_id"]
    lt_two = ctx["lt_two_step_id"]
    assert isinstance(emp_eng, CurrentUser)
    assert isinstance(mgr_eng, CurrentUser)
    assert isinstance(mgr_fin, CurrentUser)
    assert isinstance(hr1, CurrentUser)
    assert isinstance(lt_one, uuid.UUID)
    assert isinstance(lt_two, uuid.UUID)

    # --- 1. Single-step flow (DRAFT -> PENDING_MANAGER -> APPROVED) ---
    draft = wf.create_leave_request(
        actor=emp_eng,
        payload=LeaveRequestCreateRequest(
            leave_type_id=lt_one,
            start_date=date(2026, 4, 20),  # Mon..Fri with Thu Apr 23 holiday = 4.00 days
            end_date=date(2026, 4, 24),
            reason="Private family travel",
        ),
        client_ip="127.0.0.1",
    )
    assert draft.status == LeaveRequestStatus.DRAFT
    assert draft.requested_days == Decimal("4.00")

    # DRAFT must NOT reserve balance or create an operational task
    bal_before = _get_balance(test_app, employee_id=emp_eng.id, leave_type_id=lt_one)
    assert bal_before.pending_days == Decimal("0.00")
    with container.session_factory() as db:
        assert (
            db.execute(
                select(OperationalTask).where(OperationalTask.leave_request_id == draft.id)
            ).scalar_one_or_none()
            is None
        )

    # Submit reserves 4.00 pending_days, creates LEAVE_APPROVAL task, notifies mgr_eng
    submitted = wf.submit_leave_request(
        actor=emp_eng,
        leave_request_id=draft.id,
        payload=LeaveRequestSubmitRequest(expected_version=1),
        client_ip="127.0.0.1",
    )
    assert submitted.status == LeaveRequestStatus.PENDING_MANAGER
    assert submitted.current_approver_user_id == mgr_eng.id
    bal_pending = _get_balance(test_app, employee_id=emp_eng.id, leave_type_id=lt_one)
    assert bal_pending.pending_days == Decimal("4.00")
    assert bal_pending.used_days == Decimal("0.00")

    with container.session_factory() as db:
        mgr_tasks = tasks_svc.list_tasks(
            db, actor=mgr_eng, task_type=TaskType.LEAVE_APPROVAL
        )
        assert len(mgr_tasks) == 1
        leave_task = mgr_tasks[0]
        assert leave_task.leave_request_id == draft.id
        assert leave_task.is_system_managed is True
        assert "Private family travel" not in leave_task.description

        # Other department manager, employee, procurement, finance, HR must NOT see mgr_eng's task
        for other_actor in (
            mgr_fin,
            emp_eng,
            hr1,
            _actor(seeded_world.procurement),
            _actor(seeded_world.finance),
        ):
            assert (
                tasks_svc.list_tasks(
                    db, actor=other_actor, task_type=TaskType.LEAVE_APPROVAL
                )
                == []
            )
            with pytest.raises(ForbiddenError):
                tasks_svc.get_task(db, actor=other_actor, task_id=leave_task.id)

        mgr_notifs = notif_svc.list_notifications(
            db, actor=mgr_eng, source_domain=NotificationSourceDomain.HR_LEAVE
        )
        assert len(mgr_notifs) == 1
        assert mgr_notifs[0].notification_type == "LEAVE_APPROVAL_ASSIGNED"

    # Manual mutation of LEAVE_APPROVAL task via TaskWorkflowService is strictly blocked (409)
    with pytest.raises(ConflictError) as exc_sys:
        tasks_svc.update_task_status(
            actor=mgr_eng,
            task_id=leave_task.id,
            payload=OperationalTaskStatusUpdateRequest(
                status=TaskStatus.COMPLETED, expected_version=1
            ),
            client_ip="127.0.0.1",
        )
    assert exc_sys.value.error_code == "APPROVAL_TASK_SYSTEM_MANAGED"

    # Manager approves -> final APPROVED, commits pending -> used, closes task, notifies employee
    approved = wf.decide_leave_request(
        actor=mgr_eng,
        leave_request_id=draft.id,
        payload=LeaveRequestDecisionRequest(
            decision=LeaveDecisionAction.APPROVE,
            expected_version=submitted.version,
        ),
        client_ip="127.0.0.1",
    )
    assert approved.status == LeaveRequestStatus.APPROVED
    bal_after = _get_balance(test_app, employee_id=emp_eng.id, leave_type_id=lt_one)
    assert bal_after.pending_days == Decimal("0.00")
    assert bal_after.used_days == Decimal("4.00")

    with container.session_factory() as db:
        closed_t = tasks_svc.get_task(db, actor=mgr_eng, task_id=leave_task.id)
        assert closed_t.status == TaskStatus.COMPLETED
        assert closed_t.resolution_code == TaskResolutionCode.APPROVED
        emp_notifs = notif_svc.list_notifications(
            db, actor=emp_eng, source_domain=NotificationSourceDomain.HR_LEAVE
        )
        assert any(n.notification_type == "LEAVE_APPROVED" for n in emp_notifs)

    # --- 2. Two-step flow (DRAFT -> PENDING_MANAGER -> PENDING_HR -> APPROVED) ---
    req2 = wf.create_leave_request(
        actor=emp_eng,
        payload=LeaveRequestCreateRequest(
            leave_type_id=lt_two,
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 3),  # 3.00 working days
            reason="Summer vacation",
        ),
        client_ip="127.0.0.1",
    )
    sub2 = wf.submit_leave_request(
        actor=emp_eng,
        leave_request_id=req2.id,
        payload=LeaveRequestSubmitRequest(expected_version=1),
        client_ip="127.0.0.1",
    )
    step1 = wf.decide_leave_request(
        actor=mgr_eng,
        leave_request_id=req2.id,
        payload=LeaveRequestDecisionRequest(
            decision=LeaveDecisionAction.APPROVE,
            expected_version=sub2.version,
        ),
        client_ip="127.0.0.1",
    )
    assert step1.status == LeaveRequestStatus.PENDING_HR
    assert step1.current_approver_role == Role.HR_OFFICER.value

    # Between Step 1 and Step 2, balance MUST stay in pending_days (not committed yet)
    bal_mid = _get_balance(test_app, employee_id=emp_eng.id, leave_type_id=lt_two)
    assert bal_mid.pending_days == Decimal("3.00")
    assert bal_mid.used_days == Decimal("0.00")

    # HR task visible to hr1, NEVER leaked to mgr_eng or mgr_fin
    with container.session_factory() as db:
        hr_tasks = tasks_svc.list_tasks(
            db, actor=hr1, task_type=TaskType.LEAVE_APPROVAL, status=TaskStatus.OPEN
        )
        assert len(hr_tasks) == 1
        assert hr_tasks[0].leave_request_id == req2.id
        assert (
            tasks_svc.list_tasks(
                db, actor=mgr_eng, task_type=TaskType.LEAVE_APPROVAL, status=TaskStatus.OPEN
            )
            == []
        )
        assert (
            tasks_svc.list_tasks(
                db, actor=mgr_fin, task_type=TaskType.LEAVE_APPROVAL, status=TaskStatus.OPEN
            )
            == []
        )

    step2 = wf.decide_leave_request(
        actor=hr1,
        leave_request_id=req2.id,
        payload=LeaveRequestDecisionRequest(
            decision=LeaveDecisionAction.APPROVE,
            expected_version=step1.version,
        ),
        client_ip="127.0.0.1",
    )
    assert step2.status == LeaveRequestStatus.APPROVED
    bal_final = _get_balance(test_app, employee_id=emp_eng.id, leave_type_id=lt_two)
    assert bal_final.pending_days == Decimal("0.00")
    assert bal_final.used_days == Decimal("3.00")


def test_manager_self_leave_routing_upper_manager_vs_hr_pool_and_sod_enforcement(
    test_app: FastAPI, seeded_world: SeededTestWorld
) -> None:
    ctx = _setup_hr_world(test_app, seeded_world)
    container = test_app.state.container
    wf = container.leave_workflow_service

    mgr_eng = ctx["mgr_eng"]
    mgr_fin = ctx["mgr_fin"]
    mgr2 = ctx["mgr2"]
    upper = ctx["upper"]
    emp_eng = ctx["emp_eng"]
    hr1 = ctx["hr1"]
    lt_one = ctx["lt_one_step_id"]
    lt_two = ctx["lt_two_step_id"]
    assert isinstance(mgr_eng, CurrentUser)
    assert isinstance(mgr_fin, CurrentUser)
    assert isinstance(mgr2, CurrentUser)
    assert isinstance(upper, CurrentUser)
    assert isinstance(emp_eng, CurrentUser)
    assert isinstance(hr1, CurrentUser)
    assert isinstance(lt_one, uuid.UUID)
    assert isinstance(lt_two, uuid.UUID)

    # 1. Manager WITH active upper manager -> routes to upper manager; self-approval blocked
    mgr_req = wf.create_leave_request(
        actor=mgr_eng,
        payload=LeaveRequestCreateRequest(
            leave_type_id=lt_one,
            start_date=date(2026, 7, 6),
            end_date=date(2026, 7, 7),
        ),
        client_ip="127.0.0.1",
    )
    mgr_sub = wf.submit_leave_request(
        actor=mgr_eng,
        leave_request_id=mgr_req.id,
        payload=LeaveRequestSubmitRequest(expected_version=1),
        client_ip="127.0.0.1",
    )
    assert mgr_sub.status == LeaveRequestStatus.PENDING_MANAGER
    assert mgr_sub.current_approver_user_id == upper.id

    # Self-approval -> 403 SOD_VIOLATION
    with pytest.raises(ForbiddenError) as exc_sod:
        wf.decide_leave_request(
            actor=mgr_eng,
            leave_request_id=mgr_req.id,
            payload=LeaveRequestDecisionRequest(
                decision=LeaveDecisionAction.APPROVE,
                expected_version=mgr_sub.version,
            ),
            client_ip="127.0.0.1",
        )
    assert exc_sod.value.error_code == "SOD_VIOLATION"

    # Peer manager in same dept cannot hijack direct-assigned request -> 403 SCOPE_FORBIDDEN
    with pytest.raises(ForbiddenError) as exc_peer:
        wf.decide_leave_request(
            actor=mgr2,
            leave_request_id=mgr_req.id,
            payload=LeaveRequestDecisionRequest(
                decision=LeaveDecisionAction.APPROVE,
                expected_version=mgr_sub.version,
            ),
            client_ip="127.0.0.1",
        )
    assert exc_peer.value.error_code == "SCOPE_FORBIDDEN"

    # Assigned upper manager approves cleanly
    mgr_app = wf.decide_leave_request(
        actor=upper,
        leave_request_id=mgr_req.id,
        payload=LeaveRequestDecisionRequest(
            decision=LeaveDecisionAction.APPROVE,
            expected_version=mgr_sub.version,
        ),
        client_ip="127.0.0.1",
    )
    assert mgr_app.status == LeaveRequestStatus.APPROVED

    # 2. Manager WITHOUT upper manager -> routes directly to HR pool (PENDING_HR)
    fin_mgr_req = wf.create_leave_request(
        actor=mgr_fin,
        payload=LeaveRequestCreateRequest(
            leave_type_id=lt_two,
            start_date=date(2026, 7, 13),
            end_date=date(2026, 7, 14),
        ),
        client_ip="127.0.0.1",
    )
    fin_mgr_sub = wf.submit_leave_request(
        actor=mgr_fin,
        leave_request_id=fin_mgr_req.id,
        payload=LeaveRequestSubmitRequest(expected_version=1),
        client_ip="127.0.0.1",
    )
    assert fin_mgr_sub.status == LeaveRequestStatus.PENDING_HR
    assert fin_mgr_sub.current_approver_role == Role.HR_OFFICER.value

    fin_mgr_app = wf.decide_leave_request(
        actor=hr1,
        leave_request_id=fin_mgr_req.id,
        payload=LeaveRequestDecisionRequest(
            decision=LeaveDecisionAction.APPROVE,
            expected_version=fin_mgr_sub.version,
        ),
        client_ip="127.0.0.1",
    )
    assert fin_mgr_app.status == LeaveRequestStatus.APPROVED

    # 3. Cross-step SoD: step-1 approver promoted to hr_officer CANNOT approve step 2!
    r2 = wf.create_leave_request(
        actor=emp_eng,
        payload=LeaveRequestCreateRequest(
            leave_type_id=lt_two,
            start_date=date(2026, 8, 3),
            end_date=date(2026, 8, 4),
        ),
        client_ip="127.0.0.1",
    )
    s2 = wf.submit_leave_request(
        actor=emp_eng,
        leave_request_id=r2.id,
        payload=LeaveRequestSubmitRequest(expected_version=1),
        client_ip="127.0.0.1",
    )
    mid2 = wf.decide_leave_request(
        actor=mgr_eng,
        leave_request_id=r2.id,
        payload=LeaveRequestDecisionRequest(
            decision=LeaveDecisionAction.APPROVE,
            expected_version=s2.version,
        ),
        client_ip="127.0.0.1",
    )
    assert mid2.status == LeaveRequestStatus.PENDING_HR

    # Simulate mgr_eng acting with HR_OFFICER role on step 2 -> blocked with SOD_DUPLICATE_APPROVER
    mgr_as_hr = CurrentUser(
        id=mgr_eng.id,
        email=mgr_eng.email,
        full_name=mgr_eng.full_name,
        role=Role.HR_OFFICER,
        department_id=hr1.department_id,
        token_version=mgr_eng.token_version + 1,
        is_active=True,
    )
    with pytest.raises(ForbiddenError) as exc_dup_sod:
        wf.decide_leave_request(
            actor=mgr_as_hr,
            leave_request_id=r2.id,
            payload=LeaveRequestDecisionRequest(
                decision=LeaveDecisionAction.APPROVE,
                expected_version=mid2.version,
            ),
            client_ip="127.0.0.1",
        )
    assert exc_dup_sod.value.error_code == "SOD_DUPLICATE_APPROVER"

    with container.session_factory() as db:
        assert wf.list_pending_leave_approvals(db, actor=mgr_as_hr) == []


def test_revision_resubmit_rejection_pending_cancel_and_pre_vs_post_start_approved_cancel(
    test_app: FastAPI, seeded_world: SeededTestWorld
) -> None:
    ctx = _setup_hr_world(test_app, seeded_world)
    container = test_app.state.container
    wf = container.leave_workflow_service

    emp_eng = ctx["emp_eng"]
    mgr_eng = ctx["mgr_eng"]
    hr1 = ctx["hr1"]
    lt_one = ctx["lt_one_step_id"]
    assert isinstance(emp_eng, CurrentUser)
    assert isinstance(mgr_eng, CurrentUser)
    assert isinstance(hr1, CurrentUser)
    assert isinstance(lt_one, uuid.UUID)

    # 1. Revision -> balance released -> edit -> resubmit -> approve
    r1 = wf.create_leave_request(
        actor=emp_eng,
        payload=LeaveRequestCreateRequest(
            leave_type_id=lt_one,
            start_date=date(2026, 5, 4),
            end_date=date(2026, 5, 6),  # 3 days
        ),
        client_ip="127.0.0.1",
    )
    s1 = wf.submit_leave_request(
        actor=emp_eng,
        leave_request_id=r1.id,
        payload=LeaveRequestSubmitRequest(expected_version=1),
        client_ip="127.0.0.1",
    )
    rev1 = wf.decide_leave_request(
        actor=mgr_eng,
        leave_request_id=r1.id,
        payload=LeaveRequestDecisionRequest(
            decision=LeaveDecisionAction.REQUEST_REVISION,
            expected_version=s1.version,
            comment="Please shorten by one day due to release",
        ),
        client_ip="127.0.0.1",
    )
    assert rev1.status == LeaveRequestStatus.NEEDS_REVISION
    assert _get_balance(test_app, employee_id=emp_eng.id, leave_type_id=lt_one).pending_days == (
        Decimal("0.00")
    )

    edited = wf.update_leave_request(
        actor=emp_eng,
        leave_request_id=r1.id,
        payload=LeaveRequestUpdateRequest(
            expected_version=rev1.version,
            end_date=date(2026, 5, 5),  # 2 days
        ),
        client_ip="127.0.0.1",
    )
    assert edited.requested_days == Decimal("2.00")
    resub = wf.submit_leave_request(
        actor=emp_eng,
        leave_request_id=r1.id,
        payload=LeaveRequestSubmitRequest(expected_version=edited.version),
        client_ip="127.0.0.1",
    )
    app1 = wf.decide_leave_request(
        actor=mgr_eng,
        leave_request_id=r1.id,
        payload=LeaveRequestDecisionRequest(
            decision=LeaveDecisionAction.APPROVE,
            expected_version=resub.version,
        ),
        client_ip="127.0.0.1",
    )
    assert app1.status == LeaveRequestStatus.APPROVED
    assert _get_balance(test_app, employee_id=emp_eng.id, leave_type_id=lt_one).used_days == (
        Decimal("2.00")
    )

    # 2. Cancel APPROVED BEFORE start_date -> employee succeeds & balance refunded
    pre_cancel = wf.cancel_leave_request(
        actor=emp_eng,
        leave_request_id=r1.id,
        payload=LeaveRequestCancelRequest(
            expected_version=app1.version, reason="Trip postponed before start"
        ),
        client_ip="127.0.0.1",
        today_override=date(2026, 5, 1),
    )
    assert pre_cancel.leave_request.status == LeaveRequestStatus.CANCELLED
    assert pre_cancel.balance_refunded is True
    assert pre_cancel.balance_refunded_days == Decimal("2.00")
    assert _get_balance(test_app, employee_id=emp_eng.id, leave_type_id=lt_one).used_days == (
        Decimal("0.00")
    )

    # 3. Reject releases pending balance & terminal status rejects further transitions
    r2 = wf.create_leave_request(
        actor=emp_eng,
        payload=LeaveRequestCreateRequest(
            leave_type_id=lt_one,
            start_date=date(2026, 5, 11),
            end_date=date(2026, 5, 12),
        ),
        client_ip="127.0.0.1",
    )
    s2 = wf.submit_leave_request(
        actor=emp_eng,
        leave_request_id=r2.id,
        payload=LeaveRequestSubmitRequest(expected_version=1),
        client_ip="127.0.0.1",
    )
    rej2 = wf.decide_leave_request(
        actor=mgr_eng,
        leave_request_id=r2.id,
        payload=LeaveRequestDecisionRequest(
            decision=LeaveDecisionAction.REJECT,
            expected_version=s2.version,
            comment="Team coverage unavailable",
        ),
        client_ip="127.0.0.1",
    )
    assert rej2.status == LeaveRequestStatus.REJECTED
    assert _get_balance(test_app, employee_id=emp_eng.id, leave_type_id=lt_one).pending_days == (
        Decimal("0.00")
    )
    with pytest.raises(ConflictError) as exc_term:
        wf.cancel_leave_request(
            actor=emp_eng,
            leave_request_id=r2.id,
            payload=LeaveRequestCancelRequest(
                expected_version=rej2.version, reason="Cannot cancel rejected"
            ),
            client_ip="127.0.0.1",
        )
    assert exc_term.value.error_code == "INVALID_LEAVE_TRANSITION"

    # 4. Cancel PENDING releases pending balance and cancels task
    r3 = wf.create_leave_request(
        actor=emp_eng,
        payload=LeaveRequestCreateRequest(
            leave_type_id=lt_one,
            start_date=date(2026, 5, 18),
            end_date=date(2026, 5, 19),
        ),
        client_ip="127.0.0.1",
    )
    s3 = wf.submit_leave_request(
        actor=emp_eng,
        leave_request_id=r3.id,
        payload=LeaveRequestSubmitRequest(expected_version=1),
        client_ip="127.0.0.1",
    )
    pend_cancel = wf.cancel_leave_request(
        actor=emp_eng,
        leave_request_id=r3.id,
        payload=LeaveRequestCancelRequest(
            expected_version=s3.version, reason="Changed schedule"
        ),
        client_ip="127.0.0.1",
    )
    assert pend_cancel.balance_released_days == Decimal("2.00")
    assert _get_balance(test_app, employee_id=emp_eng.id, leave_type_id=lt_one).pending_days == (
        Decimal("0.00")
    )

    # 5. Cancel APPROVED ON/AFTER start_date -> employee 403, hr_officer succeeds (no auto-refund)
    r4 = wf.create_leave_request(
        actor=emp_eng,
        payload=LeaveRequestCreateRequest(
            leave_type_id=lt_one,
            start_date=date(2026, 6, 8),
            end_date=date(2026, 6, 10),  # 3 days
        ),
        client_ip="127.0.0.1",
    )
    s4 = wf.submit_leave_request(
        actor=emp_eng,
        leave_request_id=r4.id,
        payload=LeaveRequestSubmitRequest(expected_version=1),
        client_ip="127.0.0.1",
    )
    app4 = wf.decide_leave_request(
        actor=mgr_eng,
        leave_request_id=r4.id,
        payload=LeaveRequestDecisionRequest(
            decision=LeaveDecisionAction.APPROVE,
            expected_version=s4.version,
        ),
        client_ip="127.0.0.1",
    )
    with pytest.raises(ForbiddenError) as exc_started:
        wf.cancel_leave_request(
            actor=emp_eng,
            leave_request_id=r4.id,
            payload=LeaveRequestCancelRequest(
                expected_version=app4.version, reason="Trying post-start self cancel"
            ),
            client_ip="127.0.0.1",
            today_override=date(2026, 6, 8),
        )
    assert exc_started.value.error_code == "APPROVED_LEAVE_STARTED_HR_ONLY"

    hr_post_cancel = wf.cancel_leave_request(
        actor=hr1,
        leave_request_id=r4.id,
        payload=LeaveRequestCancelRequest(
            expected_version=app4.version,
            reason="Verified HR recall after leave start date",
        ),
        client_ip="127.0.0.1",
        today_override=date(2026, 6, 9),
    )
    assert hr_post_cancel.leave_request.status == LeaveRequestStatus.CANCELLED
    assert hr_post_cancel.balance_refunded is False
    assert hr_post_cancel.balance_refunded_days == Decimal("0.00")
    assert _get_balance(test_app, employee_id=emp_eng.id, leave_type_id=lt_one).used_days == (
        Decimal("3.00")
    )


def test_insufficient_balance_date_overlap_cross_year_zero_days_and_idempotency(
    test_app: FastAPI, seeded_world: SeededTestWorld
) -> None:
    ctx = _setup_hr_world(test_app, seeded_world)
    wf = test_app.state.container.leave_workflow_service

    emp_eng = ctx["emp_eng"]
    mgr_eng = ctx["mgr_eng"]
    lt_one = ctx["lt_one_step_id"]
    assert isinstance(emp_eng, CurrentUser)
    assert isinstance(mgr_eng, CurrentUser)
    assert isinstance(lt_one, uuid.UUID)

    # Cross-year rejected by schema validator
    with pytest.raises(ValidationError):
        LeaveRequestCreateRequest(
            leave_type_id=lt_one,
            start_date=date(2026, 12, 29),
            end_date=date(2027, 1, 4),
        )

    # Zero working days (weekend-only) rejected by calculator
    with pytest.raises(ValidationDomainError) as exc_zero:
        wf.create_leave_request(
            actor=emp_eng,
            payload=LeaveRequestCreateRequest(
                leave_type_id=lt_one,
                start_date=date(2026, 5, 9),
                end_date=date(2026, 5, 10),
            ),
            client_ip="127.0.0.1",
        )
    assert exc_zero.value.error_code == "ZERO_WORKING_DAYS"

    # Insufficient balance (10.00 available, requesting 12.00 working days) rejected on submit
    big = wf.create_leave_request(
        actor=emp_eng,
        payload=LeaveRequestCreateRequest(
            leave_type_id=lt_one,
            start_date=date(2026, 8, 3),
            end_date=date(2026, 8, 18),  # 12 working days
        ),
        client_ip="127.0.0.1",
    )
    assert big.requested_days == Decimal("12.00")
    with pytest.raises(ValidationDomainError) as exc_insuff:
        wf.submit_leave_request(
            actor=emp_eng,
            leave_request_id=big.id,
            payload=LeaveRequestSubmitRequest(expected_version=1),
            client_ip="127.0.0.1",
        )
    assert exc_insuff.value.error_code == "INSUFFICIENT_LEAVE_BALANCE"
    assert _get_balance(test_app, employee_id=emp_eng.id, leave_type_id=lt_one).pending_days == (
        Decimal("0.00")
    )

    # Idempotency on create, submit, and decide
    c1 = wf.create_leave_request(
        actor=emp_eng,
        payload=LeaveRequestCreateRequest(
            leave_type_id=lt_one,
            start_date=date(2026, 9, 7),
            end_date=date(2026, 9, 9),
        ),
        client_ip="127.0.0.1",
        idempotency_key="create-leave-idem-01",
    )
    c1_replay = wf.create_leave_request(
        actor=emp_eng,
        payload=LeaveRequestCreateRequest(
            leave_type_id=lt_one,
            start_date=date(2026, 9, 7),
            end_date=date(2026, 9, 9),
        ),
        client_ip="127.0.0.1",
        idempotency_key="create-leave-idem-01",
    )
    assert c1_replay.id == c1.id

    with pytest.raises(ConflictError) as exc_idem:
        wf.create_leave_request(
            actor=emp_eng,
            payload=LeaveRequestCreateRequest(
                leave_type_id=lt_one,
                start_date=date(2026, 9, 7),
                end_date=date(2026, 9, 10),
            ),
            client_ip="127.0.0.1",
            idempotency_key="create-leave-idem-01",
        )
    assert exc_idem.value.error_code == "IDEMPOTENCY_CONFLICT"

    s1 = wf.submit_leave_request(
        actor=emp_eng,
        leave_request_id=c1.id,
        payload=LeaveRequestSubmitRequest(expected_version=1),
        client_ip="127.0.0.1",
        idempotency_key="submit-leave-idem-01",
    )
    s1_replay = wf.submit_leave_request(
        actor=emp_eng,
        leave_request_id=c1.id,
        payload=LeaveRequestSubmitRequest(expected_version=1),
        client_ip="127.0.0.1",
        idempotency_key="submit-leave-idem-01",
    )
    assert s1_replay.status == LeaveRequestStatus.PENDING_MANAGER
    assert _get_balance(test_app, employee_id=emp_eng.id, leave_type_id=lt_one).pending_days == (
        Decimal("3.00")
    )

    # Overlapping date request against PENDING_MANAGER rejected
    with pytest.raises(ConflictError) as exc_ov:
        wf.create_leave_request(
            actor=emp_eng,
            payload=LeaveRequestCreateRequest(
                leave_type_id=lt_one,
                start_date=date(2026, 9, 9),
                end_date=date(2026, 9, 11),
            ),
            client_ip="127.0.0.1",
        )
    assert exc_ov.value.error_code == "LEAVE_DATE_OVERLAP"

    # Decide idempotency replay
    d1 = wf.decide_leave_request(
        actor=mgr_eng,
        leave_request_id=c1.id,
        payload=LeaveRequestDecisionRequest(
            decision=LeaveDecisionAction.APPROVE, expected_version=s1.version
        ),
        client_ip="127.0.0.1",
        idempotency_key="decide-leave-idem-01",
    )
    d1_replay = wf.decide_leave_request(
        actor=mgr_eng,
        leave_request_id=c1.id,
        payload=LeaveRequestDecisionRequest(
            decision=LeaveDecisionAction.APPROVE, expected_version=s1.version
        ),
        client_ip="127.0.0.1",
        idempotency_key="decide-leave-idem-01",
    )
    assert d1_replay.status == LeaveRequestStatus.APPROVED
    assert d1_replay.version == d1.version


def test_concurrent_leave_submission_balance_overlap_and_concurrent_decision_race(
    test_app: FastAPI, seeded_world: SeededTestWorld
) -> None:
    ctx = _setup_hr_world(test_app, seeded_world)
    wf = test_app.state.container.leave_workflow_service

    emp_eng = ctx["emp_eng"]
    emp_fin = ctx["emp_fin"]
    mgr_eng = ctx["mgr_eng"]
    mgr_fin = ctx["mgr_fin"]
    lt_one = ctx["lt_one_step_id"]
    lt_two = ctx["lt_two_step_id"]
    assert isinstance(emp_eng, CurrentUser)
    assert isinstance(emp_fin, CurrentUser)
    assert isinstance(mgr_eng, CurrentUser)
    assert isinstance(mgr_fin, CurrentUser)
    assert isinstance(lt_one, uuid.UUID)
    assert isinstance(lt_two, uuid.UUID)

    # Race A: Two simultaneous 7.00-day submissions against 10.00 balance -> exactly 1 wins
    d_a1 = wf.create_leave_request(
        actor=emp_eng,
        payload=LeaveRequestCreateRequest(
            leave_type_id=lt_one,
            start_date=date(2026, 7, 6),
            end_date=date(2026, 7, 14),  # 7 working days
        ),
        client_ip="127.0.0.1",
    )
    d_a2 = wf.create_leave_request(
        actor=emp_eng,
        payload=LeaveRequestCreateRequest(
            leave_type_id=lt_one,
            start_date=date(2026, 8, 3),
            end_date=date(2026, 8, 11),  # 7 working days
        ),
        client_ip="127.0.0.1",
    )

    def _submit_one(req_id: uuid.UUID) -> str:
        try:
            wf.submit_leave_request(
                actor=emp_eng,
                leave_request_id=req_id,
                payload=LeaveRequestSubmitRequest(expected_version=1),
                client_ip="127.0.0.1",
            )
            return "OK"
        except ValidationDomainError as exc:
            return exc.error_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes_a = list(pool.map(_submit_one, [d_a1.id, d_a2.id]))
    assert sorted(outcomes_a) == ["INSUFFICIENT_LEAVE_BALANCE", "OK"]
    bal_a = _get_balance(test_app, employee_id=emp_eng.id, leave_type_id=lt_one)
    assert bal_a.pending_days == Decimal("7.00")

    # Race B: Two simultaneous overlapping submissions (sufficient balance: 2+2 <= 10) -> 1 wins
    d_b1 = wf.create_leave_request(
        actor=emp_fin,
        payload=LeaveRequestCreateRequest(
            leave_type_id=lt_one,
            start_date=date(2026, 10, 5),
            end_date=date(2026, 10, 6),
        ),
        client_ip="127.0.0.1",
    )
    d_b2 = wf.create_leave_request(
        actor=emp_fin,
        payload=LeaveRequestCreateRequest(
            leave_type_id=lt_one,
            start_date=date(2026, 10, 6),
            end_date=date(2026, 10, 7),
        ),
        client_ip="127.0.0.1",
    )

    def _submit_fin(req_id: uuid.UUID) -> str:
        try:
            wf.submit_leave_request(
                actor=emp_fin,
                leave_request_id=req_id,
                payload=LeaveRequestSubmitRequest(expected_version=1),
                client_ip="127.0.0.1",
            )
            return "OK"
        except ConflictError as exc:
            return exc.error_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes_b = list(pool.map(_submit_fin, [d_b1.id, d_b2.id]))
    assert sorted(outcomes_b) == ["LEAVE_DATE_OVERLAP", "OK"]

    # Race C: Simultaneous APPROVE vs REJECT on the same pending request -> strictly 1 wins
    d_c = wf.create_leave_request(
        actor=emp_eng,
        payload=LeaveRequestCreateRequest(
            leave_type_id=lt_two,
            start_date=date(2026, 11, 2),
            end_date=date(2026, 11, 3),
        ),
        client_ip="127.0.0.1",
    )
    s_c = wf.submit_leave_request(
        actor=emp_eng,
        leave_request_id=d_c.id,
        payload=LeaveRequestSubmitRequest(expected_version=1),
        client_ip="127.0.0.1",
    )

    def _decide(action: LeaveDecisionAction) -> str:
        try:
            wf.decide_leave_request(
                actor=mgr_eng,
                leave_request_id=d_c.id,
                payload=LeaveRequestDecisionRequest(
                    decision=action,
                    expected_version=s_c.version,
                    comment="Concurrent decision test",
                ),
                client_ip="127.0.0.1",
            )
            return "OK"
        except (ConflictError, ForbiddenError) as exc:
            return exc.error_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes_c = list(
            pool.map(_decide, [LeaveDecisionAction.APPROVE, LeaveDecisionAction.REJECT])
        )
    assert outcomes_c.count("OK") == 1
    assert len(outcomes_c) == 2


def test_atomic_rollback_on_task_projection_failure_ledger_immutability_idor_and_audit_chain(
    test_app: FastAPI, seeded_world: SeededTestWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _setup_hr_world(test_app, seeded_world)
    container = test_app.state.container
    wf = container.leave_workflow_service

    emp_eng = ctx["emp_eng"]
    emp_fin = ctx["emp_fin"]
    mgr_eng = ctx["mgr_eng"]
    mgr_fin = ctx["mgr_fin"]
    hr1 = ctx["hr1"]
    admin = _actor(seeded_world.admin)
    lt_one = ctx["lt_one_step_id"]
    assert isinstance(emp_eng, CurrentUser)
    assert isinstance(emp_fin, CurrentUser)
    assert isinstance(mgr_eng, CurrentUser)
    assert isinstance(mgr_fin, CurrentUser)
    assert isinstance(hr1, CurrentUser)
    assert isinstance(lt_one, uuid.UUID)

    secret_note = "Confidential personal travel reason not for logs"
    req = wf.create_leave_request(
        actor=emp_eng,
        payload=LeaveRequestCreateRequest(
            leave_type_id=lt_one,
            start_date=date(2026, 10, 12),
            end_date=date(2026, 10, 14),
            reason=secret_note,
        ),
        client_ip="127.0.0.1",
    )

    # 1. Forced failure during TaskWorkflowService projection -> FULL atomic rollback
    def _boom(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("Simulated task projection failure")

    monkeypatch.setattr(
        container.task_workflow_service,
        "prepare_leave_approval_task_open_in_tx",
        _boom,
    )
    with pytest.raises(RuntimeError, match="Simulated task projection failure"):
        wf.submit_leave_request(
            actor=emp_eng,
            leave_request_id=req.id,
            payload=LeaveRequestSubmitRequest(expected_version=1),
            client_ip="127.0.0.1",
        )
    monkeypatch.undo()

    # Verify ZERO partial state survived rollback
    bal_after_rb = _get_balance(test_app, employee_id=emp_eng.id, leave_type_id=lt_one)
    assert bal_after_rb.pending_days == Decimal("0.00")
    with container.session_factory() as db:
        reloaded = wf.get_leave_request(db, actor=emp_eng, leave_request_id=req.id)
        assert reloaded.status == LeaveRequestStatus.DRAFT
        assert reloaded.version == 1
        events = wf.list_leave_approval_events(db, actor=emp_eng, leave_request_id=req.id)
        assert [e.event_type for e in events] == [LeaveApprovalEventType.CREATED]

    # Submit cleanly now
    sub = wf.submit_leave_request(
        actor=emp_eng,
        leave_request_id=req.id,
        payload=LeaveRequestSubmitRequest(expected_version=1),
        client_ip="127.0.0.1",
    )

    # 2. IDOR, cross-department, unauthorized role, and system_admin 403 checks
    with container.session_factory() as db:
        for forbidden_actor in (
            emp_fin,
            mgr_fin,
            _actor(seeded_world.procurement),
            _actor(seeded_world.finance),
            admin,
        ):
            with pytest.raises(ForbiddenError):
                wf.get_leave_request(db, actor=forbidden_actor, leave_request_id=req.id)
            with pytest.raises(ForbiddenError):
                wf.list_leave_approval_events(
                    db, actor=forbidden_actor, leave_request_id=req.id
                )

        # Anti-enumeration on non-existent leave_request_id
        with pytest.raises(ForbiddenError) as exc_enum:
            wf.get_leave_request(db, actor=emp_fin, leave_request_id=uuid.uuid4())
        assert exc_enum.value.error_code == "SCOPE_FORBIDDEN"

        # system_admin blocked from ALL leave endpoints
        with pytest.raises(ForbiddenError) as exc_adm:
            wf.list_leave_requests(db, actor=admin)
        assert exc_adm.value.error_code == "ADMIN_HR_ACCESS_PROHIBITED"

        # Authorized readers: owner, assigned manager, hr_officer
        assert wf.get_leave_request(db, actor=emp_eng, leave_request_id=req.id).id == req.id
        assert wf.get_leave_request(db, actor=mgr_eng, leave_request_id=req.id).id == req.id
        assert wf.get_leave_request(db, actor=hr1, leave_request_id=req.id).id == req.id

        # 3. Verify append-only immutability trigger on leave_approval_events
        ev_rows = wf.list_leave_approval_events(db, actor=hr1, leave_request_id=req.id)
        assert len(ev_rows) == 2
        with pytest.raises(DatabaseError):
            db.execute(
                text(
                    "UPDATE leave_approval_events SET comment_safe = 'tampered' "
                    "WHERE id = :eid"
                ),
                {"eid": ev_rows[0].id.hex},
            )
        db.rollback()
        with pytest.raises(DatabaseError):
            db.execute(
                text("DELETE FROM leave_approval_events WHERE id = :eid"),
                {"eid": ev_rows[0].id.hex},
            )
        db.rollback()

        # 4. Audit chain integrity + zero private reason leakage in audits/tasks/notifications
        verify = AuditService.verify_chain(db)
        assert verify.valid is True, verify.reason

        for audit_row in db.execute(select(AuditLog)).scalars().all():
            assert secret_note not in audit_row.payload_json
            assert seeded_world.employee_eng.email not in audit_row.payload_json

        for task_row in db.execute(select(OperationalTask)).scalars().all():
            assert secret_note not in task_row.description
            assert secret_note not in task_row.title

        for notif_row in db.execute(select(Notification)).scalars().all():
            assert secret_note not in notif_row.body_safe
            assert notif_row.task_id is not None and notif_row.task_event_id is not None

        assert sub.status == LeaveRequestStatus.PENDING_MANAGER
        assert any(
            e.entry_type == LeaveBalanceLedgerEntryType.RESERVE_PENDING
            for e in container.leave_policy_service.list_leave_balance_ledger(
                db,
                actor=hr1,
                balance_id=_get_balance(
                    test_app, employee_id=emp_eng.id, leave_type_id=lt_one
                ).id,
            )
        )
