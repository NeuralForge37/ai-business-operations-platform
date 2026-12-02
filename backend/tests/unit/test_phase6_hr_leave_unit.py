"""Unit tests for Phase 6 Step 2A: hr_officer isolation, leave calculator, and PG DDL."""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import pytest
from app.core.authorization import (
    CurrentUser,
    assert_can_cancel_approved_request,
    assert_can_create_purchase_request,
    assert_can_edit_purchase_request,
    assert_can_list_pending_approvals,
    assert_can_manage_budgets_and_fx,
    assert_can_manage_vendors,
    assert_can_read_budgets,
    assert_can_verify_audit_chain,
    authorize_approval_decision,
    can_read_purchase_request,
    resolve_ai_review_queue_scope,
    resolve_audit_categories_for_actor,
    resolve_department_list_scope,
    resolve_purchase_request_list_scope,
    resolve_user_list_scope,
)
from app.core.exceptions import ForbiddenError, ValidationDomainError
from app.models.approval import Notification
from app.models.hr import (
    AccrualMode,
    EmployeeProfile,
    LeaveApprovalEvent,
    LeaveBalance,
    LeaveBalanceLedger,
    LeavePolicy,
    LeaveRequest,
    LeaveRequestSequence,
    LeaveType,
    PublicHoliday,
    WorkCalendarConfig,
)
from app.models.phase6_hr_ddl import (
    PHASE6_HR_APPEND_ONLY_TABLES,
    postgresql_phase6_hr_immutability_downgrade_statements,
    postgresql_phase6_hr_immutability_upgrade_statements,
    sqlite_phase6_hr_immutability_downgrade_statements,
    sqlite_phase6_hr_immutability_upgrade_statements,
)
from app.models.task import OperationalTask
from app.models.user import Role, User
from app.services.leave_calculator import (
    HolidaySpec,
    LeavePolicyRuleSpec,
    WorkCalendarSpec,
    calculate_carryover,
    calculate_completed_tenure_months,
    calculate_leave_entitlement,
    calculate_working_days,
    compute_available_leave_days,
    parse_weekend_days_json,
)
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable


def _hr_actor(dept_id: uuid.UUID | None = None) -> CurrentUser:
    return CurrentUser(
        id=uuid.uuid4(),
        email="hr@corp.local",
        full_name="HR Officer",
        role=Role.HR_OFFICER,
        department_id=dept_id or uuid.uuid4(),
        token_version=1,
        is_active=True,
    )


def test_hr_officer_role_isolated_from_procurement_finance_budgets_and_global_reads() -> None:
    assert Role.HR_OFFICER.value == "hr_officer"
    assert len(tuple(Role)) == 6

    dept_hr = uuid.uuid4()
    dept_eng = uuid.uuid4()
    other_user = uuid.uuid4()
    hr = _hr_actor(dept_hr)

    # hr_officer must NOT gain procurement, finance, vendor, budget, approval, or audit powers
    for fn in (
        lambda: assert_can_create_purchase_request(hr),
        lambda: assert_can_edit_purchase_request(hr, requester_id=hr.id),
        lambda: assert_can_manage_vendors(hr),
        lambda: assert_can_manage_budgets_and_fx(hr),
        lambda: assert_can_read_budgets(hr, None),
        lambda: assert_can_read_budgets(hr, dept_hr),
        lambda: assert_can_list_pending_approvals(hr),
        lambda: assert_can_cancel_approved_request(hr),
        lambda: resolve_audit_categories_for_actor(hr),
        lambda: assert_can_verify_audit_chain(hr),
        lambda: resolve_department_list_scope(hr, None),
        lambda: resolve_user_list_scope(hr, None),
        lambda: authorize_approval_decision(
            hr,
            requester_id=other_user,
            target_department_id=dept_hr,
            required_role=Role.DEPARTMENT_MANAGER,
        ),
    ):
        with pytest.raises(ForbiddenError):
            fn()

    # hr_officer cannot read another user's purchase request or query another department
    assert (
        can_read_purchase_request(hr, requester_id=other_user, department_id=dept_eng)
        is False
    )
    assert resolve_purchase_request_list_scope(hr, None) == (hr.id, dept_hr)
    assert resolve_ai_review_queue_scope(hr, None) == (hr.id, dept_hr)
    with pytest.raises(ForbiddenError):
        resolve_purchase_request_list_scope(hr, dept_eng)


def test_working_day_calculator_weekends_custom_calendar_holidays_half_days_and_snapshot() -> None:
    # Standard Mon-Fri workweek (weekend = Sat 5, Sun 6)
    std_cal = WorkCalendarSpec(
        code="TR_STD",
        weekend_days=parse_weekend_days_json("[5,6]"),
        holidays=(
            HolidaySpec(date(2026, 4, 23), "National Sovereignty Day", Decimal("1.00")),
            HolidaySpec(date(2026, 5, 26), "Holiday Eve", Decimal("0.50")),
        ),
    )

    # Mon Apr 20 .. Fri Apr 24, 2026 (Thu Apr 23 is full holiday) -> 4.00 working days
    res_full_hol = calculate_working_days(
        start_date=date(2026, 4, 20),
        end_date=date(2026, 4, 24),
        calendar_spec=std_cal,
    )
    assert res_full_hol.requested_days == Decimal("4.00")
    assert res_full_hol.full_holiday_dates == (date(2026, 4, 23),)
    assert res_full_hol.weekend_dates == ()
    assert res_full_hol.snapshot_dict["computed_working_days"] == "4.00"
    assert res_full_hol.snapshot_dict["holidays_applied"] == [
        {
            "date": "2026-04-23",
            "name": "National Sovereignty Day",
            "day_fraction": "1.00",
        }
    ]
    assert '"computed_working_days":"4.00"' in res_full_hol.snapshot_json

    # Mon May 25 .. Wed May 27, 2026 (Tue May 26 is 0.50 holiday) -> 1 + 0.5 + 1 = 2.50
    res_half_hol = calculate_working_days(
        start_date=date(2026, 5, 25),
        end_date=date(2026, 5, 27),
        calendar_spec=std_cal,
    )
    assert res_half_hol.requested_days == Decimal("2.50")
    assert res_half_hol.half_holiday_dates == (date(2026, 5, 26),)

    # Multi-day with start_half_day and end_half_day across a weekend:
    # Fri May 8 (0.5) + Sat/Sun (0) + Mon May 11 (0.5) = 1.00
    res_half_ends = calculate_working_days(
        start_date=date(2026, 5, 8),
        end_date=date(2026, 5, 11),
        calendar_spec=std_cal,
        start_half_day=True,
        end_half_day=True,
    )
    assert res_half_ends.requested_days == Decimal("1.00")
    assert res_half_ends.weekend_dates == (date(2026, 5, 9), date(2026, 5, 10))

    # Single-day half-day leave
    res_single_half = calculate_working_days(
        start_date=date(2026, 5, 12),
        end_date=date(2026, 5, 12),
        calendar_spec=std_cal,
        start_half_day=True,
    )
    assert res_single_half.requested_days == Decimal("0.50")

    # Custom 6-day calendar (Sunday-only weekend = [6]): Sat May 9 IS a working day
    custom_cal = WorkCalendarSpec(
        code="SHIFT_6DAY",
        weekend_days=parse_weekend_days_json("[6]"),
    )
    res_custom = calculate_working_days(
        start_date=date(2026, 5, 8),
        end_date=date(2026, 5, 11),
        calendar_spec=custom_cal,
    )
    assert res_custom.requested_days == Decimal("3.00")
    assert res_custom.weekend_dates == (date(2026, 5, 10),)


def test_working_day_calculator_rejects_zero_days_cross_year_and_invalid_inputs() -> None:
    std_cal = WorkCalendarSpec(
        code="TR_STD",
        weekend_days=frozenset({5, 6}),
        holidays=(HolidaySpec(date(2026, 4, 23), "Holiday", Decimal("1.00")),),
    )

    # Zero working days (weekend-only and full-holiday-only) rejected
    with pytest.raises(ValidationDomainError) as exc_wknd:
        calculate_working_days(
            start_date=date(2026, 5, 9),
            end_date=date(2026, 5, 10),
            calendar_spec=std_cal,
        )
    assert exc_wknd.value.error_code == "ZERO_WORKING_DAYS"

    with pytest.raises(ValidationDomainError) as exc_hol:
        calculate_working_days(
            start_date=date(2026, 4, 23),
            end_date=date(2026, 4, 23),
            calendar_spec=std_cal,
        )
    assert exc_hol.value.error_code == "ZERO_WORKING_DAYS"

    # Cross-year leave strictly rejected (Decision #5)
    with pytest.raises(ValidationDomainError) as exc_cross:
        calculate_working_days(
            start_date=date(2026, 12, 28),
            end_date=date(2027, 1, 4),
            calendar_spec=std_cal,
        )
    assert exc_cross.value.error_code == "CROSS_YEAR_LEAVE_NOT_ALLOWED"

    # End before start, half-day disallowed, both half-days on single day
    with pytest.raises(ValidationDomainError) as exc_rev:
        calculate_working_days(
            start_date=date(2026, 5, 15),
            end_date=date(2026, 5, 14),
            calendar_spec=std_cal,
        )
    assert exc_rev.value.error_code == "INVALID_DATE_RANGE"

    with pytest.raises(ValidationDomainError) as exc_hd:
        calculate_working_days(
            start_date=date(2026, 5, 12),
            end_date=date(2026, 5, 12),
            calendar_spec=std_cal,
            allow_half_day=False,
            start_half_day=True,
        )
    assert exc_hd.value.error_code == "HALF_DAY_NOT_ALLOWED"

    with pytest.raises(ValidationDomainError) as exc_both:
        calculate_working_days(
            start_date=date(2026, 5, 12),
            end_date=date(2026, 5, 12),
            calendar_spec=std_cal,
            start_half_day=True,
            end_half_day=True,
        )
    assert exc_both.value.error_code == "INVALID_HALF_DAY_COMBINATION"

    # Float holiday fraction rejected
    with pytest.raises(ValidationDomainError) as exc_flt:
        HolidaySpec(date(2026, 5, 1), "Float Bad", 0.5)  # type: ignore[arg-type]
    assert exc_flt.value.error_code == "INVALID_DECIMAL_INPUT"


def test_tenure_boundary_dates_versioned_policies_prorata_carryover_and_decimal_safety() -> None:
    # Exact anniversary and leap-year boundary checks
    assert (
        calculate_completed_tenure_months(
            hire_date=date(2025, 3, 15), as_of_date=date(2026, 3, 14)
        )
        == 11
    )
    assert (
        calculate_completed_tenure_months(
            hire_date=date(2025, 3, 15), as_of_date=date(2026, 3, 15)
        )
        == 12
    )
    assert (
        calculate_completed_tenure_months(
            hire_date=date(2024, 2, 29), as_of_date=date(2025, 2, 28)
        )
        == 12
    )
    assert (
        calculate_completed_tenure_months(
            hire_date=date(2024, 1, 31), as_of_date=date(2024, 2, 29)
        )
        == 1
    )
    assert (
        calculate_completed_tenure_months(
            hire_date=date(2024, 1, 31), as_of_date=date(2024, 2, 28)
        )
        == 0
    )

    with pytest.raises(ValidationDomainError) as exc_before:
        calculate_completed_tenure_months(
            hire_date=date(2026, 6, 1), as_of_date=date(2026, 5, 31)
        )
    assert exc_before.value.error_code == "AS_OF_BEFORE_HIRE_DATE"

    # Configurable versioned policies (no hardcoded legislation)
    policies = (
        LeavePolicyRuleSpec(
            policy_code="ANNUAL_TIER_1",
            version=1,
            min_tenure_months=12,
            max_tenure_months=60,
            annual_entitlement_days=Decimal("14.00"),
            carryover_cap_days=Decimal("5.00"),
            accrual_mode=AccrualMode.ANNUAL_GRANT,
            effective_from=date(2025, 1, 1),
        ),
        LeavePolicyRuleSpec(
            policy_code="ANNUAL_TIER_1",
            version=2,
            min_tenure_months=12,
            max_tenure_months=60,
            annual_entitlement_days=Decimal("15.00"),
            carryover_cap_days=Decimal("7.00"),
            accrual_mode=AccrualMode.ANNUAL_GRANT,
            effective_from=date(2026, 1, 1),
        ),
        LeavePolicyRuleSpec(
            policy_code="ANNUAL_PRORATA_NEW",
            version=1,
            min_tenure_months=0,
            max_tenure_months=12,
            annual_entitlement_days=Decimal("14.00"),
            carryover_cap_days=Decimal("3.00"),
            accrual_mode=AccrualMode.MONTHLY_PRORATA,
            effective_from=date(2025, 1, 1),
        ),
    )

    # ANNUAL_GRANT selects highest active version (v2 -> 15.00) and applies carryover cap (7.00)
    res_annual = calculate_leave_entitlement(
        hire_date=date(2024, 1, 15),
        as_of_date=date(2026, 1, 15),
        policies=policies,
        prior_unused_days=Decimal("10.50"),
    )
    assert res_annual.completed_tenure_months == 24
    assert res_annual.matched_policy_code == "ANNUAL_TIER_1"
    assert res_annual.matched_policy_version == 2
    assert res_annual.entitled_days == Decimal("15.00")
    assert res_annual.carryover_applied_days == Decimal("7.00")
    assert res_annual.carryover_forfeited_days == Decimal("3.50")

    # MONTHLY_PRORATA: hired 2026-06-01, as_of 2026-12-31 -> 7 months -> 14 * 7 / 12 = 8.17
    res_pro = calculate_leave_entitlement(
        hire_date=date(2026, 6, 1),
        as_of_date=date(2026, 12, 31),
        policies=policies,
        prior_unused_days=Decimal("2.00"),
    )
    assert res_pro.matched_policy_code == "ANNUAL_PRORATA_NEW"
    assert res_pro.accrual_mode == AccrualMode.MONTHLY_PRORATA
    assert res_pro.entitled_days == Decimal("8.17")
    assert res_pro.carryover_applied_days == Decimal("2.00")
    assert res_pro.carryover_forfeited_days == Decimal("0.00")

    # Unlimited carryover (cap=None) & zero/negative unused
    assert calculate_carryover(prior_unused_days=Decimal("12.50"), carryover_cap_days=None) == (
        Decimal("12.50"),
        Decimal("0.00"),
    )
    assert calculate_carryover(
        prior_unused_days=Decimal("0.00"), carryover_cap_days=Decimal("5")
    ) == (
        Decimal("0.00"),
        Decimal("0.00"),
    )

    # Exact Decimal available balance & float rejection
    assert (
        compute_available_leave_days(
            entitled_days=Decimal("15.00"),
            carryover_days=Decimal("7.00"),
            adjustment_days=Decimal("-1.50"),
            pending_days=Decimal("2.50"),
            used_days=Decimal("4.00"),
        )
        == Decimal("14.00")
    )
    with pytest.raises(ValidationDomainError) as exc_bal_flt:
        compute_available_leave_days(
            entitled_days=15.0,  # type: ignore[arg-type]
            carryover_days=Decimal("0.00"),
            adjustment_days=Decimal("0.00"),
            pending_days=Decimal("0.00"),
            used_days=Decimal("0.00"),
        )
    assert exc_bal_flt.value.error_code == "INVALID_DECIMAL_INPUT"


def test_hr_tables_exclude_sensitive_pii_and_compile_cleanly_for_postgresql() -> None:
    assert PHASE6_HR_APPEND_ONLY_TABLES == (
        "leave_balance_ledger",
        "leave_approval_events",
    )

    # Verify NO salary, IBAN, TCKN, or medical diagnosis columns exist on any HR table
    forbidden_fragments = (
        "salary",
        "compensation",
        "iban",
        "tckn",
        "national_id",
        "diagnosis",
        "medical",
    )
    hr_tables = (
        WorkCalendarConfig.__table__,
        PublicHoliday.__table__,
        EmployeeProfile.__table__,
        LeaveType.__table__,
        LeavePolicy.__table__,
        LeaveBalance.__table__,
        LeaveRequestSequence.__table__,
        LeaveRequest.__table__,
        LeaveBalanceLedger.__table__,
        LeaveApprovalEvent.__table__,
    )
    for tbl in hr_tables:
        for col in tbl.columns:
            low = col.name.lower()
            assert not any(frag in low for frag in forbidden_fragments), (
                f"Forbidden sensitive column {col.name} found on {tbl.name}"
            )

    # SQLite & PostgreSQL trigger DDL symmetry
    sq_up = sqlite_phase6_hr_immutability_upgrade_statements()
    sq_down = sqlite_phase6_hr_immutability_downgrade_statements()
    pg_up = postgresql_phase6_hr_immutability_upgrade_statements()
    pg_down = postgresql_phase6_hr_immutability_downgrade_statements()
    assert len(sq_up) == 4
    assert len(sq_down) == 4
    assert any("trg_leave_balance_ledger_prevent_update" in s for s in sq_up)
    assert any("trg_leave_approval_events_prevent_delete" in s for s in sq_up)
    assert any("fn_phase6_hr_append_only_immutable" in s for s in pg_up)
    assert any("DROP FUNCTION IF EXISTS fn_phase6_hr_append_only_immutable" in s for s in pg_down)

    # PostgreSQL DDL & FOR UPDATE compilation for all new + updated tables
    pg_dialect = postgresql.dialect()
    for tbl in (*hr_tables, User.__table__, OperationalTask.__table__, Notification.__table__):
        ddl = str(CreateTable(tbl).compile(dialect=pg_dialect))
        assert f"CREATE TABLE {tbl.name}" in ddl
        for idx in tbl.indexes:
            idx_sql = str(CreateIndex(idx).compile(dialect=pg_dialect))
            assert idx.name is not None and idx.name in idx_sql

    for model_cls in (EmployeeProfile, LeaveRequest, LeaveBalance):
        lock_sql = str(
            select(model_cls).with_for_update().compile(dialect=pg_dialect)
        )
        assert "FOR UPDATE" in lock_sql
