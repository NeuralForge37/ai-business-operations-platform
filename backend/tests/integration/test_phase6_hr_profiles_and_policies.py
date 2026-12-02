"""Integration & security tests for Phase 6 Step 2B: HR profiles, RBAC, policies, and balances."""

from __future__ import annotations

import json
import uuid
from datetime import date
from decimal import Decimal

import pytest
from app.core.authorization import (
    CurrentUser,
    assert_can_read_ai_result,
    assert_can_trigger_ai_job,
    assert_can_verify_audit_chain,
    resolve_audit_categories_for_actor,
)
from app.core.database import run_locked_write_transaction
from app.core.exceptions import ConflictError, ForbiddenError, ValidationDomainError
from app.models.audit import AuditLog
from app.models.department import Department
from app.models.hr import AccrualMode, EmploymentStatus, LeaveBalanceLedgerEntryType
from app.models.procurement import CurrencyCode, VendorStatus
from app.models.user import Role, User
from app.schemas.hr import (
    EmployeeProfileCreateRequest,
    EmployeeProfileUpdateRequest,
    LeaveAccrualRunRequest,
    LeaveBalanceAdjustRequest,
    LeavePolicyCreateRequest,
    LeavePolicyNewVersionRequest,
    LeaveTypeCreateRequest,
    LeaveTypeUpdateRequest,
    PublicHolidayCreateRequest,
    PublicHolidayUpdateRequest,
    WorkCalendarCreateRequest,
    WorkCalendarUpdateRequest,
    WorkingDayPreviewRequest,
)
from app.schemas.procurement import (
    BudgetCreateRequest,
    PurchaseRequestCreateRequest,
    PurchaseRequestItemInput,
    VendorCreateRequest,
)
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


def _create_hr_users(
    app: FastAPI, world: SeededTestWorld
) -> tuple[Department, User, User, User]:
    """Create HR department, active hr_officer, extra FIN employee, and an inactive user."""
    container = app.state.container
    pw_hash = container.password_service.hash_password(world.password)

    def _seed(tx_db: Session) -> tuple[Department, User, User, User]:
        dept_hr = Department(code="HR", name="Human Resources", cost_center="CC-400")
        tx_db.add(dept_hr)
        tx_db.flush()

        hr_user = User(
            id=uuid.uuid4(),
            email="hr.officer@corp-test.example",
            full_name="HR Officer",
            password_hash=pw_hash,
            role=Role.HR_OFFICER.value,
            department_id=dept_hr.id,
            is_active=True,
            token_version=1,
        )
        emp_fin_other = User(
            id=uuid.uuid4(),
            email="emp.fin2@corp-test.example",
            full_name="Emp Fin Two",
            password_hash=pw_hash,
            role=Role.EMPLOYEE.value,
            department_id=world.dept_fin.id,
            is_active=True,
            token_version=1,
        )
        inactive_mgr = User(
            id=uuid.uuid4(),
            email="inactive.mgr@corp-test.example",
            full_name="Inactive Mgr",
            password_hash=pw_hash,
            role=Role.DEPARTMENT_MANAGER.value,
            department_id=world.dept_eng.id,
            is_active=False,
            token_version=1,
        )
        tx_db.add_all([hr_user, emp_fin_other, inactive_mgr])
        tx_db.flush()
        return dept_hr, hr_user, emp_fin_other, inactive_mgr

    return run_locked_write_transaction(container.engine, _seed)


def _seed_default_calendar(app: FastAPI, hr: CurrentUser) -> None:
    app.state.container.leave_policy_service.create_work_calendar(
        actor=hr,
        payload=WorkCalendarCreateRequest(
            code="TR_STD",
            name="Standard Mon-Fri",
            weekend_days=[5, 6],
            is_default=True,
        ),
        client_ip="127.0.0.1",
    )


def test_hr_profile_rbac_scope_idor_and_sensitive_field_redaction(
    test_app: FastAPI, seeded_world: SeededTestWorld
) -> None:
    container = test_app.state.container
    _dept_hr, hr_user, emp_fin_other, _inactive_mgr = _create_hr_users(
        test_app, seeded_world
    )
    hr = _actor(hr_user)
    emp_eng = _actor(seeded_world.employee_eng)
    emp_fin = _actor(seeded_world.employee_fin)
    mgr_eng = _actor(seeded_world.manager_eng)
    mgr_fin = _actor(seeded_world.manager_fin)
    proc = _actor(seeded_world.procurement)
    fin = _actor(seeded_world.finance)
    admin = _actor(seeded_world.admin)

    _seed_default_calendar(test_app, hr)
    hr_svc = container.hr_profile_service

    # Create profiles: emp_eng -> mgr_eng (same dept), emp_fin -> mgr_eng (cross-dept report),
    # emp_fin_other -> mgr_fin (unrelated FIN employee), mgr_eng, proc, fin
    hr_svc.create_employee_profile(
        actor=hr,
        payload=EmployeeProfileCreateRequest(
            user_id=mgr_eng.id,
            employee_number="EMP-0001",
            calendar_code="TR_STD",
            job_title="Engineering Manager",
            hire_date=date(2020, 1, 10),
        ),
        client_ip="127.0.0.1",
    )
    hr_svc.create_employee_profile(
        actor=hr,
        payload=EmployeeProfileCreateRequest(
            user_id=emp_eng.id,
            employee_number="EMP-0002",
            manager_user_id=mgr_eng.id,
            calendar_code="TR_STD",
            job_title="Software Engineer",
            hire_date=date(2023, 5, 1),
        ),
        client_ip="127.0.0.1",
    )
    hr_svc.create_employee_profile(
        actor=hr,
        payload=EmployeeProfileCreateRequest(
            user_id=emp_fin.id,
            employee_number="EMP-0003",
            manager_user_id=mgr_eng.id,
            calendar_code="TR_STD",
            job_title="Financial Systems Analyst",
            hire_date=date(2022, 3, 15),
        ),
        client_ip="127.0.0.1",
    )
    hr_svc.create_employee_profile(
        actor=hr,
        payload=EmployeeProfileCreateRequest(
            user_id=emp_fin_other.id,
            employee_number="EMP-0004",
            manager_user_id=mgr_fin.id,
            calendar_code="TR_STD",
            job_title="Accountant",
            hire_date=date(2021, 7, 20),
        ),
        client_ip="127.0.0.1",
    )
    hr_svc.create_employee_profile(
        actor=hr,
        payload=EmployeeProfileCreateRequest(
            user_id=proc.id,
            employee_number="EMP-0005",
            calendar_code="TR_STD",
            job_title="Procurement Specialist",
            hire_date=date(2022, 8, 1),
        ),
        client_ip="127.0.0.1",
    )
    hr_svc.create_employee_profile(
        actor=hr,
        payload=EmployeeProfileCreateRequest(
            user_id=fin.id,
            employee_number="EMP-0006",
            calendar_code="TR_STD",
            job_title="Finance Officer",
            hire_date=date(2021, 9, 1),
        ),
        client_ip="127.0.0.1",
    )

    # Cannot create operational HR profile for system_admin
    with pytest.raises(ValidationDomainError) as exc_admin_prof:
        hr_svc.create_employee_profile(
            actor=hr,
            payload=EmployeeProfileCreateRequest(
                user_id=admin.id,
                employee_number="EMP-9999",
                calendar_code="TR_STD",
                job_title="Admin",
                hire_date=date(2020, 1, 1),
            ),
            client_ip="127.0.0.1",
        )
    assert exc_admin_prof.value.error_code == "ADMIN_HR_PROFILE_PROHIBITED"

    with container.session_factory() as db:
        # 1. Employee reads own profile (sees own hire_date), denied on colleagues & unknown UUID
        own = hr_svc.get_employee_profile(db, actor=emp_eng, user_id=emp_eng.id)
        assert own.employee_number == "EMP-0002"
        assert own.hire_date == date(2023, 5, 1)
        assert own.is_restricted_view is False

        emp_list = hr_svc.list_employee_profiles(db, actor=emp_eng)
        assert [p.user_id for p in emp_list] == [emp_eng.id]

        for forbidden_uid in (mgr_eng.id, emp_fin_other.id, uuid.uuid4()):
            with pytest.raises(ForbiddenError) as exc_idor:
                hr_svc.get_employee_profile(db, actor=emp_eng, user_id=forbidden_uid)
            assert exc_idor.value.error_code == "SCOPE_FORBIDDEN"

        with pytest.raises(ForbiddenError):
            hr_svc.list_employee_profiles(
                db, actor=emp_eng, department_id=seeded_world.dept_fin.id
            )
        with pytest.raises(ForbiddenError):
            hr_svc.list_employee_profiles(
                db, actor=emp_eng, manager_user_id=mgr_eng.id
            )

        # 2. Department manager: sees own unredacted, same-dept + direct reports REDACTED,
        # denied on unrelated other-department employee & cross-department/manager filters
        mgr_self = hr_svc.get_employee_profile(db, actor=mgr_eng, user_id=mgr_eng.id)
        assert mgr_self.hire_date == date(2020, 1, 10)
        assert mgr_self.is_restricted_view is False

        sub_same_dept = hr_svc.get_employee_profile(db, actor=mgr_eng, user_id=emp_eng.id)
        assert sub_same_dept.employee_number == "EMP-0002"
        assert sub_same_dept.hire_date is None
        assert sub_same_dept.termination_date is None
        assert sub_same_dept.is_restricted_view is True

        sub_cross_report = hr_svc.get_employee_profile(
            db, actor=mgr_eng, user_id=emp_fin.id
        )
        assert sub_cross_report.employee_number == "EMP-0003"
        assert sub_cross_report.hire_date is None
        assert sub_cross_report.is_restricted_view is True

        for out_of_scope_uid in (emp_fin_other.id, proc.id, uuid.uuid4()):
            with pytest.raises(ForbiddenError) as exc_mgr:
                hr_svc.get_employee_profile(db, actor=mgr_eng, user_id=out_of_scope_uid)
            assert exc_mgr.value.error_code == "SCOPE_FORBIDDEN"

        mgr_list = hr_svc.list_employee_profiles(db, actor=mgr_eng)
        assert {p.user_id for p in mgr_list} == {mgr_eng.id, emp_eng.id, emp_fin.id}

        with pytest.raises(ForbiddenError):
            hr_svc.list_employee_profiles(
                db, actor=mgr_eng, department_id=seeded_world.dept_fin.id
            )
        with pytest.raises(ForbiddenError):
            hr_svc.list_employee_profiles(
                db, actor=mgr_eng, manager_user_id=mgr_fin.id
            )

        # 3. Procurement & Finance officers: strictly self-service only
        assert hr_svc.get_employee_profile(db, actor=proc, user_id=proc.id).hire_date == date(
            2022, 8, 1
        )
        assert hr_svc.get_employee_profile(db, actor=fin, user_id=fin.id).hire_date == date(
            2021, 9, 1
        )
        with pytest.raises(ForbiddenError):
            hr_svc.get_employee_profile(db, actor=proc, user_id=emp_eng.id)
        with pytest.raises(ForbiddenError):
            hr_svc.get_employee_profile(db, actor=fin, user_id=emp_fin_other.id)

        # 4. hr_officer: sees all profiles unredacted across departments
        hr_all = hr_svc.list_employee_profiles(db, actor=hr)
        assert len(hr_all) == 6
        assert all(p.is_restricted_view is False and p.hire_date is not None for p in hr_all)

        # 5. system_admin: strictly barred from ALL HR profile reads & writes (Paket 0)
        for admin_op in (
            lambda: hr_svc.get_employee_profile(db, actor=admin, user_id=emp_eng.id),
            lambda: hr_svc.list_employee_profiles(db, actor=admin),
        ):
            with pytest.raises(ForbiddenError) as exc_adm:
                admin_op()
            assert exc_adm.value.error_code == "ADMIN_HR_ACCESS_PROHIBITED"

    # 6. Non-hr_officer roles cannot create or modify any profile (including own profile!)
    for non_hr in (emp_eng, mgr_eng, proc, fin, admin):
        with pytest.raises(ForbiddenError):
            hr_svc.update_employee_profile(
                actor=non_hr,
                user_id=emp_eng.id,
                payload=EmployeeProfileUpdateRequest(
                    expected_version=1,
                    job_title="Unauthorized Self Promotion",
                    reason="Trying to edit unauthorized profile field",
                ),
                client_ip="127.0.0.1",
            )


def test_hr_officer_strict_cross_module_isolation_from_procurement_finance_ai_and_admin(
    test_app: FastAPI, seeded_world: SeededTestWorld
) -> None:
    container = test_app.state.container
    _dept_hr, hr_user, _emp_fin_other, _inactive_mgr = _create_hr_users(
        test_app, seeded_world
    )
    hr = _actor(hr_user)
    emp_eng = _actor(seeded_world.employee_eng)
    fin = _actor(seeded_world.finance)

    # Create a real purchase request as employee_eng and a budget as finance_officer
    pr = container.request_service.create_request(
        actor=emp_eng,
        payload=PurchaseRequestCreateRequest(
            title="Engineering Servers",
            description="Production compute cluster upgrade",
            category="IT_HARDWARE",
            currency=CurrencyCode.TRY,
            declared_amount=Decimal("50000.00"),
            fiscal_year=2026,
            fiscal_quarter=1,
            items=[
                PurchaseRequestItemInput(
                    description="Rack Server",
                    quantity=Decimal("1"),
                    unit_price=Decimal("50000.00"),
                )
            ],
        ),
        client_ip="127.0.0.1",
    )
    budget = container.reference_service.create_budget(
        actor=fin,
        payload=BudgetCreateRequest(
            department_id=seeded_world.dept_eng.id,
            fiscal_year=2026,
            fiscal_quarter=1,
            category="IT_HARDWARE",
            currency=CurrencyCode.TRY,
            allocated_amount=Decimal("250000.00"),
        ),
        client_ip="127.0.0.1",
    )

    # hr_officer must be denied across procurement, vendors, budgets, approvals, AI, audit, admin
    with pytest.raises(ForbiddenError):
        container.request_service.create_request(
            actor=hr,
            payload=PurchaseRequestCreateRequest(
                title="Blocked HR Procurement",
                description="HR officer must not create procurement requests",
                category="OFFICE",
                currency=CurrencyCode.TRY,
                declared_amount=Decimal("1000.00"),
                fiscal_year=2026,
                fiscal_quarter=1,
                items=[
                    PurchaseRequestItemInput(
                        description="Desk",
                        quantity=Decimal("1"),
                        unit_price=Decimal("1000.00"),
                    )
                ],
            ),
            client_ip="127.0.0.1",
        )

    with pytest.raises(ForbiddenError):
        container.reference_service.create_vendor(
            actor=hr,
            payload=VendorCreateRequest(
                name="Blocked Vendor",
                tax_id="9998887776",
                status=VendorStatus.APPROVED,
                default_currency=CurrencyCode.TRY,
            ),
            client_ip="127.0.0.1",
        )

    with container.session_factory() as db:
        with pytest.raises(ForbiddenError):
            container.request_service.get_request(db, actor=hr, request_id=pr.id)
        with pytest.raises(ForbiddenError):
            container.reference_service.list_budgets(db, actor=hr)
        with pytest.raises(ForbiddenError):
            container.reference_service.get_budget(db, actor=hr, budget_id=budget.id)
        with pytest.raises(ForbiddenError):
            container.approval_service.list_pending_steps(db, actor=hr)
        with pytest.raises(ForbiddenError):
            container.user_service.list_users(db, actor=hr)
        with pytest.raises(ForbiddenError):
            container.user_service.list_departments(db, actor=hr)
        with pytest.raises(ForbiddenError):
            resolve_audit_categories_for_actor(hr)
        with pytest.raises(ForbiddenError):
            assert_can_verify_audit_chain(hr)
        with pytest.raises(ForbiddenError):
            assert_can_trigger_ai_job(
                hr, requester_id=emp_eng.id, department_id=seeded_world.dept_eng.id
            )
        with pytest.raises(ForbiddenError):
            assert_can_read_ai_result(
                hr, requester_id=emp_eng.id, department_id=seeded_world.dept_eng.id
            )


def test_hr_profile_hierarchy_cycles_optimistic_locking_and_schema_hardening(
    test_app: FastAPI, seeded_world: SeededTestWorld
) -> None:
    container = test_app.state.container
    _dept_hr, hr_user, emp_fin_other, inactive_mgr = _create_hr_users(
        test_app, seeded_world
    )
    hr = _actor(hr_user)
    _seed_default_calendar(test_app, hr)
    hr_svc = container.hr_profile_service

    # Schema hardening: forbid extra / sensitive PII / privilege escalation fields and floats
    for extra_field in ("salary", "iban", "tckn", "medical_diagnosis", "role", "version"):
        with pytest.raises(ValidationError):
            EmployeeProfileCreateRequest.model_validate(
                {
                    "user_id": str(seeded_world.employee_eng.id),
                    "employee_number": "EMP-BAD",
                    "calendar_code": "TR_STD",
                    "job_title": "Engineer",
                    "hire_date": "2024-01-01",
                    extra_field: "injected",
                }
            )

    with pytest.raises(ValidationError):
        PublicHolidayCreateRequest.model_validate(
            {
                "calendar_code": "TR_STD",
                "holiday_date": "2026-05-01",
                "name": "Float Rejected",
                "day_fraction": 0.5,
            }
        )

    # Create 3-node chain: emp_fin_other -> emp_eng -> mgr_eng
    p_mgr = hr_svc.create_employee_profile(
        actor=hr,
        payload=EmployeeProfileCreateRequest(
            user_id=seeded_world.manager_eng.id,
            employee_number="EMP-C1",
            calendar_code="TR_STD",
            job_title="Director",
            hire_date=date(2020, 1, 1),
        ),
        client_ip="127.0.0.1",
    )
    p_eng = hr_svc.create_employee_profile(
        actor=hr,
        payload=EmployeeProfileCreateRequest(
            user_id=seeded_world.employee_eng.id,
            employee_number="EMP-C2",
            manager_user_id=seeded_world.manager_eng.id,
            calendar_code="TR_STD",
            job_title="Lead",
            hire_date=date(2021, 1, 1),
        ),
        client_ip="127.0.0.1",
    )
    hr_svc.create_employee_profile(
        actor=hr,
        payload=EmployeeProfileCreateRequest(
            user_id=emp_fin_other.id,
            employee_number="EMP-C3",
            manager_user_id=seeded_world.employee_eng.id,
            calendar_code="TR_STD",
            job_title="Specialist",
            hire_date=date(2022, 1, 1),
        ),
        client_ip="127.0.0.1",
    )

    # 2-node cycle: mgr_eng -> emp_eng (while emp_eng -> mgr_eng) rejected
    with pytest.raises(ValidationDomainError) as exc_c2:
        hr_svc.update_employee_profile(
            actor=hr,
            user_id=seeded_world.manager_eng.id,
            payload=EmployeeProfileUpdateRequest(
                expected_version=p_mgr.version,
                manager_user_id=seeded_world.employee_eng.id,
                reason="Attempting 2-node cycle",
            ),
            client_ip="127.0.0.1",
        )
    assert exc_c2.value.error_code == "MANAGER_HIERARCHY_CYCLE"

    # 3-node cycle: mgr_eng -> emp_fin_other -> emp_eng -> mgr_eng rejected
    with pytest.raises(ValidationDomainError) as exc_c3:
        hr_svc.update_employee_profile(
            actor=hr,
            user_id=seeded_world.manager_eng.id,
            payload=EmployeeProfileUpdateRequest(
                expected_version=p_mgr.version,
                manager_user_id=emp_fin_other.id,
                reason="Attempting 3-node cycle",
            ),
            client_ip="127.0.0.1",
        )
    assert exc_c3.value.error_code == "MANAGER_HIERARCHY_CYCLE"

    # Inactive manager & system_admin manager rejected
    for bad_mgr_id in (inactive_mgr.id, seeded_world.admin.id):
        with pytest.raises(ValidationDomainError) as exc_bad_mgr:
            hr_svc.update_employee_profile(
                actor=hr,
                user_id=seeded_world.employee_eng.id,
                payload=EmployeeProfileUpdateRequest(
                    expected_version=p_eng.version,
                    manager_user_id=bad_mgr_id,
                    reason="Attempting invalid manager assignment",
                ),
                client_ip="127.0.0.1",
            )
        assert exc_bad_mgr.value.error_code == "INVALID_MANAGER"

    # Valid optimistic-locked update increments version; stale version rejected with 409
    updated = hr_svc.update_employee_profile(
        actor=hr,
        user_id=seeded_world.employee_eng.id,
        payload=EmployeeProfileUpdateRequest(
            expected_version=1,
            job_title="Staff Engineer",
            reason="Annual promotion update",
        ),
        client_ip="127.0.0.1",
    )
    assert updated.version == 2
    assert updated.job_title == "Staff Engineer"

    with pytest.raises(ConflictError) as exc_ver:
        hr_svc.update_employee_profile(
            actor=hr,
            user_id=seeded_world.employee_eng.id,
            payload=EmployeeProfileUpdateRequest(
                expected_version=1,
                job_title="Stale Update",
                reason="Using outdated version",
            ),
            client_ip="127.0.0.1",
        )
    assert exc_ver.value.error_code == "VERSION_CONFLICT"

    # Terminated status requires termination_date >= hire_date
    with pytest.raises(ValidationDomainError) as exc_term_req:
        hr_svc.update_employee_profile(
            actor=hr,
            user_id=seeded_world.employee_eng.id,
            payload=EmployeeProfileUpdateRequest(
                expected_version=2,
                employment_status=EmploymentStatus.TERMINATED,
                reason="Missing termination date",
            ),
            client_ip="127.0.0.1",
        )
    assert exc_term_req.value.error_code == "TERMINATION_DATE_REQUIRED"


def test_work_calendar_holidays_leave_types_versioned_policies_and_calculator_integration(
    test_app: FastAPI, seeded_world: SeededTestWorld
) -> None:
    container = test_app.state.container
    _dept_hr, hr_user, _emp_fin_other, _inactive_mgr = _create_hr_users(
        test_app, seeded_world
    )
    hr = _actor(hr_user)
    emp_eng = _actor(seeded_world.employee_eng)
    mgr_eng = _actor(seeded_world.manager_eng)
    admin = _actor(seeded_world.admin)
    policy_svc = container.leave_policy_service

    # Unauthorized roles cannot create/modify calendars, holidays, leave types, or policies
    for unauth in (emp_eng, mgr_eng, admin):
        with pytest.raises(ForbiddenError):
            policy_svc.create_work_calendar(
                actor=unauth,
                payload=WorkCalendarCreateRequest(
                    code="UNAUTH_CAL", name="Blocked", weekend_days=[5, 6]
                ),
                client_ip="127.0.0.1",
            )

    # hr_officer creates calendars & holidays and switches default cleanly
    cal_std = policy_svc.create_work_calendar(
        actor=hr,
        payload=WorkCalendarCreateRequest(
            code="TR_STD", name="Standard Mon-Fri", weekend_days=[5, 6], is_default=True
        ),
        client_ip="127.0.0.1",
    )
    assert cal_std.is_default is True

    cal_shift = policy_svc.create_work_calendar(
        actor=hr,
        payload=WorkCalendarCreateRequest(
            code="SHIFT_6DAY",
            name="Six-Day Operations",
            weekend_days=[6],
            is_default=True,
        ),
        client_ip="127.0.0.1",
    )
    assert cal_shift.is_default is True

    # Cannot deactivate default calendar
    with pytest.raises(ValidationDomainError) as exc_def:
        policy_svc.update_work_calendar(
            actor=hr,
            code="SHIFT_6DAY",
            payload=WorkCalendarUpdateRequest(
                is_active=False, reason="Try deactivating active default"
            ),
            client_ip="127.0.0.1",
        )
    assert exc_def.value.error_code == "CANNOT_DEACTIVATE_DEFAULT_CALENDAR"

    hol_full = policy_svc.create_public_holiday(
        actor=hr,
        payload=PublicHolidayCreateRequest(
            calendar_code="TR_STD",
            holiday_date=date(2026, 4, 23),
            name="National Sovereignty Day",
            day_fraction=Decimal("1.00"),
        ),
        client_ip="127.0.0.1",
    )
    policy_svc.create_public_holiday(
        actor=hr,
        payload=PublicHolidayCreateRequest(
            calendar_code="TR_STD",
            holiday_date=date(2026, 5, 26),
            name="Holiday Eve",
            day_fraction=Decimal("0.50"),
        ),
        client_ip="127.0.0.1",
    )

    # Leave type with configurable second approval + optimistic locking
    lt_annual = policy_svc.create_leave_type(
        actor=hr,
        payload=LeaveTypeCreateRequest(
            code="ANNUAL",
            name_tr="Yıllık İzin",
            name_en="Annual Leave",
            is_paid=True,
            deducts_from_balance=True,
            requires_second_approval=True,
            second_approval_role=Role.HR_OFFICER,
            allow_half_day=True,
        ),
        client_ip="127.0.0.1",
    )
    lt_no_half = policy_svc.create_leave_type(
        actor=hr,
        payload=LeaveTypeCreateRequest(
            code="MARRIAGE",
            name_tr="Evlilik İzni",
            name_en="Marriage Leave",
            is_paid=True,
            deducts_from_balance=False,
            requires_second_approval=False,
            allow_half_day=False,
        ),
        client_ip="127.0.0.1",
    )
    lt_updated = policy_svc.update_leave_type(
        actor=hr,
        leave_type_id=lt_annual.id,
        payload=LeaveTypeUpdateRequest(
            expected_version=1,
            min_notice_days=3,
            reason="Require 3-day advance notice for annual leave",
        ),
        client_ip="127.0.0.1",
    )
    assert lt_updated.version == 2 and lt_updated.min_notice_days == 3

    # Service-layer working-day preview uses leave_calculator deterministically
    with container.session_factory() as db:
        preview_full = policy_svc.preview_working_days(
            db,
            actor=emp_eng,
            payload=WorkingDayPreviewRequest(
                calendar_code="TR_STD",
                start_date=date(2026, 4, 20),
                end_date=date(2026, 4, 24),
                leave_type_id=lt_annual.id,
            ),
        )
        assert preview_full.requested_days == Decimal("4.00")
        assert preview_full.full_holiday_dates == [date(2026, 4, 23)]
        assert '"computed_working_days":"4.00"' in preview_full.snapshot_json

        preview_half = policy_svc.preview_working_days(
            db,
            actor=emp_eng,
            payload=WorkingDayPreviewRequest(
                calendar_code="TR_STD",
                start_date=date(2026, 5, 25),
                end_date=date(2026, 5, 27),
                leave_type_id=lt_annual.id,
            ),
        )
        assert preview_half.requested_days == Decimal("2.50")
        assert preview_half.half_holiday_dates == [date(2026, 5, 26)]

        # Disallowed half-day and cross-year rejected via calculator
        with pytest.raises(ValidationDomainError) as exc_hd:
            policy_svc.preview_working_days(
                db,
                actor=emp_eng,
                payload=WorkingDayPreviewRequest(
                    calendar_code="TR_STD",
                    start_date=date(2026, 5, 12),
                    end_date=date(2026, 5, 12),
                    leave_type_id=lt_no_half.id,
                    start_half_day=True,
                ),
            )
        assert exc_hd.value.error_code == "HALF_DAY_NOT_ALLOWED"

        with pytest.raises(ValidationDomainError) as exc_cy:
            policy_svc.preview_working_days(
                db,
                actor=emp_eng,
                payload=WorkingDayPreviewRequest(
                    calendar_code="TR_STD",
                    start_date=date(2026, 12, 29),
                    end_date=date(2027, 1, 4),
                ),
            )
        assert exc_cy.value.error_code == "CROSS_YEAR_LEAVE_NOT_ALLOWED"

        # system_admin denied catalog & preview reads; non-HR denied inactive catalog reads
        with pytest.raises(ForbiddenError) as exc_adm_cat:
            policy_svc.list_leave_types(db, actor=admin)
        assert exc_adm_cat.value.error_code == "ADMIN_HR_ACCESS_PROHIBITED"

        with pytest.raises(ForbiddenError):
            policy_svc.list_leave_types(db, actor=emp_eng, include_inactive=True)

    # Soft-deactivate holiday without deleting row
    deact_hol = policy_svc.update_public_holiday(
        actor=hr,
        holiday_id=hol_full.id,
        payload=PublicHolidayUpdateRequest(
            is_active=False, reason="Holiday schedule revised"
        ),
        client_ip="127.0.0.1",
    )
    assert deact_hol.is_active is False

    # Versioned leave policies: v1 (14 days from 2025-01-01) -> v2 (16 days from 2026-01-01)
    p_v1 = policy_svc.create_leave_policy(
        actor=hr,
        payload=LeavePolicyCreateRequest(
            policy_code="ANNUAL_STD",
            leave_type_id=lt_annual.id,
            min_tenure_months=12,
            max_tenure_months=60,
            annual_entitlement_days=Decimal("14.00"),
            carryover_cap_days=Decimal("5.00"),
            accrual_mode=AccrualMode.ANNUAL_GRANT,
            effective_from=date(2025, 1, 1),
            reason="Initial 2025 standard annual leave policy",
        ),
        client_ip="127.0.0.1",
    )
    assert p_v1.version == 1

    p_v2 = policy_svc.create_leave_policy_version(
        actor=hr,
        policy_code="ANNUAL_STD",
        payload=LeavePolicyNewVersionRequest(
            min_tenure_months=12,
            max_tenure_months=60,
            annual_entitlement_days=Decimal("16.00"),
            carryover_cap_days=Decimal("7.00"),
            accrual_mode=AccrualMode.ANNUAL_GRANT,
            effective_from=date(2026, 1, 1),
            reason="2026 policy enhancement to 16 days",
        ),
        client_ip="127.0.0.1",
    )
    assert p_v2.version == 2

    # Overlapping distinct policy_code for same leave_type & tenure/date window rejected
    with pytest.raises(ConflictError) as exc_ov:
        policy_svc.create_leave_policy(
            actor=hr,
            payload=LeavePolicyCreateRequest(
                policy_code="ANNUAL_CONFLICT",
                leave_type_id=lt_annual.id,
                min_tenure_months=24,
                max_tenure_months=72,
                annual_entitlement_days=Decimal("18.00"),
                accrual_mode=AccrualMode.ANNUAL_GRANT,
                effective_from=date(2026, 6, 1),
                reason="Overlapping band should fail",
            ),
            client_ip="127.0.0.1",
        )
    assert exc_ov.value.error_code == "LEAVE_POLICY_OVERLAP"

    # Historical vs current entitlement preview consistency
    container.hr_profile_service.create_employee_profile(
        actor=hr,
        payload=EmployeeProfileCreateRequest(
            user_id=emp_eng.id,
            employee_number="EMP-POL1",
            calendar_code="TR_STD",
            job_title="Engineer",
            hire_date=date(2023, 1, 10),
        ),
        client_ip="127.0.0.1",
    )
    with container.session_factory() as db:
        prev_2025 = policy_svc.preview_leave_entitlement(
            db,
            actor=hr,
            employee_user_id=emp_eng.id,
            leave_type_id=lt_annual.id,
            as_of_date=date(2025, 6, 1),
            prior_unused_days=Decimal("8.00"),
        )
        assert prev_2025.matched_policy_version == 1
        assert prev_2025.entitled_days == Decimal("14.00")
        assert prev_2025.carryover_applied_days == Decimal("5.00")
        assert prev_2025.carryover_forfeited_days == Decimal("3.00")

        prev_2026 = policy_svc.preview_leave_entitlement(
            db,
            actor=emp_eng,
            employee_user_id=emp_eng.id,
            leave_type_id=lt_annual.id,
            as_of_date=date(2026, 6, 1),
            prior_unused_days=Decimal("8.00"),
        )
        assert prev_2026.matched_policy_version == 2
        assert prev_2026.entitled_days == Decimal("16.00")
        assert prev_2026.carryover_applied_days == Decimal("7.00")
        assert prev_2026.carryover_forfeited_days == Decimal("1.00")


def test_leave_accrual_balance_adjustment_ledger_immutability_audit_chain_and_pii_safety(
    test_app: FastAPI, seeded_world: SeededTestWorld
) -> None:
    container = test_app.state.container
    _dept_hr, hr_user, emp_fin_other, _inactive_mgr = _create_hr_users(
        test_app, seeded_world
    )
    hr = _actor(hr_user)
    emp_eng = _actor(seeded_world.employee_eng)
    mgr_eng = _actor(seeded_world.manager_eng)
    mgr_fin = _actor(seeded_world.manager_fin)
    admin = _actor(seeded_world.admin)

    _seed_default_calendar(test_app, hr)
    hr_svc = container.hr_profile_service
    policy_svc = container.leave_policy_service

    hr_svc.create_employee_profile(
        actor=hr,
        payload=EmployeeProfileCreateRequest(
            user_id=emp_eng.id,
            employee_number="EMP-BAL1",
            manager_user_id=mgr_eng.id,
            calendar_code="TR_STD",
            job_title="Engineer",
            hire_date=date(2023, 2, 1),
        ),
        client_ip="127.0.0.1",
    )
    lt_annual = policy_svc.create_leave_type(
        actor=hr,
        payload=LeaveTypeCreateRequest(
            code="ANNUAL",
            name_tr="Yıllık İzin",
            name_en="Annual Leave",
            deducts_from_balance=True,
        ),
        client_ip="127.0.0.1",
    )
    policy_svc.create_leave_policy(
        actor=hr,
        payload=LeavePolicyCreateRequest(
            policy_code="ANNUAL_STD",
            leave_type_id=lt_annual.id,
            min_tenure_months=12,
            max_tenure_months=60,
            annual_entitlement_days=Decimal("15.00"),
            carryover_cap_days=Decimal("4.00"),
            accrual_mode=AccrualMode.ANNUAL_GRANT,
            effective_from=date(2025, 1, 1),
            reason="Standard annual accrual policy",
        ),
        client_ip="127.0.0.1",
    )

    accrual_req = LeaveAccrualRunRequest(
        employee_user_id=emp_eng.id,
        leave_type_id=lt_annual.id,
        accrual_year=2026,
        as_of_date=date(2026, 2, 1),
        prior_unused_days=Decimal("6.50"),
        reason="2026 annual entitlement grant",
    )

    # Non-hr_officer cannot run accrual
    for unauth in (emp_eng, mgr_eng, admin):
        with pytest.raises(ForbiddenError):
            policy_svc.run_leave_accrual(
                actor=unauth,
                payload=accrual_req,
                client_ip="127.0.0.1",
                idempotency_key="accrual-2026-unauth",
            )

    # Run accrual with idempotency key -> grants 15.00 entitled + 4.00 capped carryover = 19.00
    bal = policy_svc.run_leave_accrual(
        actor=hr,
        payload=accrual_req,
        client_ip="127.0.0.1",
        idempotency_key="accrual-2026-emp1",
    )
    assert bal.entitled_days == Decimal("15.00")
    assert bal.carryover_days == Decimal("4.00")
    assert bal.available_days == Decimal("19.00")
    assert bal.version == 1

    # Idempotent replay returns identical state without double grant
    bal_replay = policy_svc.run_leave_accrual(
        actor=hr,
        payload=accrual_req,
        client_ip="127.0.0.1",
        idempotency_key="accrual-2026-emp1",
    )
    assert bal_replay.id == bal.id
    assert bal_replay.available_days == Decimal("19.00")

    # Idempotency conflict with altered payload
    with pytest.raises(ConflictError) as exc_idem:
        policy_svc.run_leave_accrual(
            actor=hr,
            payload=LeaveAccrualRunRequest(
                employee_user_id=emp_eng.id,
                leave_type_id=lt_annual.id,
                accrual_year=2026,
                as_of_date=date(2026, 2, 1),
                prior_unused_days=Decimal("1.00"),
                reason="Altered payload with same key",
            ),
            client_ip="127.0.0.1",
            idempotency_key="accrual-2026-emp1",
        )
    assert exc_idem.value.error_code == "IDEMPOTENCY_CONFLICT"

    # Duplicate annual grant with new key rejected
    with pytest.raises(ConflictError) as exc_dup:
        policy_svc.run_leave_accrual(
            actor=hr,
            payload=accrual_req,
            client_ip="127.0.0.1",
            idempotency_key="accrual-2026-second",
        )
    assert exc_dup.value.error_code == "ACCRUAL_ALREADY_GRANTED"

    # Audited HR balance adjustment + optimistic lock + negative balance guard
    secret_reason = "Private HR adjustment note for employee verification"
    adj = policy_svc.adjust_leave_balance(
        actor=hr,
        balance_id=bal.id,
        payload=LeaveBalanceAdjustRequest(
            expected_version=1,
            delta_days=Decimal("2.50"),
            reason=secret_reason,
        ),
        client_ip="127.0.0.1",
        idempotency_key="adjust-2026-0001",
    )
    assert adj.adjustment_days == Decimal("2.50")
    assert adj.available_days == Decimal("21.50")
    assert adj.version == 2

    with pytest.raises(ConflictError) as exc_adj_ver:
        policy_svc.adjust_leave_balance(
            actor=hr,
            balance_id=bal.id,
            payload=LeaveBalanceAdjustRequest(
                expected_version=1,
                delta_days=Decimal("1.00"),
                reason="Stale version adjustment",
            ),
            client_ip="127.0.0.1",
        )
    assert exc_adj_ver.value.error_code == "VERSION_CONFLICT"

    with pytest.raises(ValidationDomainError) as exc_neg:
        policy_svc.adjust_leave_balance(
            actor=hr,
            balance_id=bal.id,
            payload=LeaveBalanceAdjustRequest(
                expected_version=2,
                delta_days=Decimal("-25.00"),
                reason="Attempt negative available balance",
            ),
            client_ip="127.0.0.1",
        )
    assert exc_neg.value.error_code == "INSUFFICIENT_LEAVE_BALANCE"

    # Balance & Ledger RBAC isolation
    with container.session_factory() as db:
        assert policy_svc.get_leave_balance(db, actor=emp_eng, balance_id=bal.id).id == bal.id
        assert policy_svc.get_leave_balance(db, actor=mgr_eng, balance_id=bal.id).id == bal.id
        with pytest.raises(ForbiddenError):
            policy_svc.get_leave_balance(db, actor=mgr_fin, balance_id=bal.id)
        with pytest.raises(ForbiddenError):
            policy_svc.list_leave_balances(
                db, actor=mgr_fin, employee_user_id=emp_eng.id
            )
        with pytest.raises(ForbiddenError) as exc_adm_bal:
            policy_svc.get_leave_balance(db, actor=admin, balance_id=bal.id)
        assert exc_adm_bal.value.error_code == "ADMIN_HR_ACCESS_PROHIBITED"

        # Ledger visible to hr_officer and balance owner ONLY; department_manager denied
        ledger_hr = policy_svc.list_leave_balance_ledger(db, actor=hr, balance_id=bal.id)
        ledger_own = policy_svc.list_leave_balance_ledger(
            db, actor=emp_eng, balance_id=bal.id
        )
        assert [e.entry_type for e in ledger_hr] == [
            LeaveBalanceLedgerEntryType.ACCRUAL_GRANT,
            LeaveBalanceLedgerEntryType.CARRYOVER_IN,
            LeaveBalanceLedgerEntryType.HR_ADJUSTMENT,
        ]
        assert len(ledger_own) == 3

        with pytest.raises(ForbiddenError):
            policy_svc.list_leave_balance_ledger(db, actor=mgr_eng, balance_id=bal.id)
        with pytest.raises(ForbiddenError):
            policy_svc.list_leave_balance_ledger(db, actor=admin, balance_id=bal.id)

        # Verify SQLite immutability trigger prevents UPDATE/DELETE on leave_balance_ledger
        with pytest.raises(DatabaseError):
            db.execute(
                text(
                    "UPDATE leave_balance_ledger SET reason_safe = 'tampered' "
                    "WHERE id = :lid"
                ),
                {"lid": ledger_hr[0].id.hex},
            )
        db.rollback()
        with pytest.raises(DatabaseError):
            db.execute(
                text("DELETE FROM leave_balance_ledger WHERE id = :lid"),
                {"lid": ledger_hr[0].id.hex},
            )
        db.rollback()

        # Verify cryptographic SHA-256 audit chain integrity AND zero PII/free-text in audit logs
        verify = AuditService.verify_chain(db)
        assert verify.valid is True, verify.reason

        hr_audits = (
            db.execute(
                select(AuditLog).where(AuditLog.event_type.like("HR_%"))
            )
            .scalars()
            .all()
        )
        assert len(hr_audits) >= 6
        for entry in hr_audits:
            raw_payload = entry.payload_json
            assert seeded_world.employee_eng.email not in raw_payload
            assert seeded_world.employee_eng.full_name not in raw_payload
            assert secret_reason not in raw_payload
            parsed = json.loads(raw_payload)
            assert isinstance(parsed, dict)
