"""HR profiles, work calendars, leave policies, balances, and leave workflow REST API (Phase 6 2D).

Thin HTTP layer: all RBAC, scope, SoD, optimistic locking, idempotency, balance ledger,
task projection, notification, and SHA-256 audit logic is enforced in the service layer.
"""

from __future__ import annotations

import uuid
from datetime import date

from fastapi import APIRouter, Depends, Header, Query, Response, status
from sqlalchemy.orm import Session

from app.api.deps import (
    assert_trusted_origin_and_json,
    get_client_ip_dep,
    get_container,
    get_current_user,
    get_db,
)
from app.core.authorization import CurrentUser
from app.core.container import AppContainer
from app.models.hr import EmploymentStatus, LeaveRequestStatus
from app.schemas.hr import (
    EmployeeProfileCreateRequest,
    EmployeeProfileRead,
    EmployeeProfileUpdateRequest,
    LeaveAccrualRunRequest,
    LeaveApprovalEventRead,
    LeaveBalanceAdjustRequest,
    LeaveBalanceLedgerRead,
    LeaveBalanceRead,
    LeaveCancelResultRead,
    LeaveEntitlementPreviewRead,
    LeaveEntitlementPreviewRequest,
    LeavePolicyCreateRequest,
    LeavePolicyDeactivateRequest,
    LeavePolicyNewVersionRequest,
    LeavePolicyRead,
    LeaveRequestCancelRequest,
    LeaveRequestCreateRequest,
    LeaveRequestDecisionRequest,
    LeaveRequestRead,
    LeaveRequestSubmitRequest,
    LeaveRequestUpdateRequest,
    LeaveTypeCreateRequest,
    LeaveTypeRead,
    LeaveTypeUpdateRequest,
    PublicHolidayCreateRequest,
    PublicHolidayRead,
    PublicHolidayUpdateRequest,
    WorkCalendarCreateRequest,
    WorkCalendarRead,
    WorkCalendarUpdateRequest,
    WorkingDayPreviewRead,
    WorkingDayPreviewRequest,
)

router = APIRouter(prefix="/hr", tags=["hr"])

_NO_STORE_HEADER = "private, no-store"


# ---------------------------------------------------------------------------
# Employee HR Profiles
# ---------------------------------------------------------------------------


@router.get("/employees", response_model=list[EmployeeProfileRead])
def list_employee_profiles(
    response: Response,
    department_id: uuid.UUID | None = Query(default=None),
    employment_status: EmploymentStatus | None = Query(default=None),
    manager_user_id: uuid.UUID | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[EmployeeProfileRead]:
    """List employee HR profiles strictly within the caller's server-enforced HR scope."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.hr_profile_service.list_employee_profiles(
        db,
        actor=actor,
        department_id=department_id,
        employment_status=employment_status,
        manager_user_id=manager_user_id,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/employees",
    response_model=EmployeeProfileRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def create_employee_profile(
    payload: EmployeeProfileCreateRequest,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> EmployeeProfileRead:
    """Create a 1:1 HR profile extension for an existing user (hr_officer only)."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.hr_profile_service.create_employee_profile(
        actor=actor,
        payload=payload,
        client_ip=client_ip,
    )


@router.get("/employees/me", response_model=EmployeeProfileRead)
def get_my_employee_profile(
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> EmployeeProfileRead:
    """Read the authenticated user's own HR profile."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.hr_profile_service.get_employee_profile(
        db,
        actor=actor,
        user_id=actor.id,
    )


@router.get("/employees/{user_id}", response_model=EmployeeProfileRead)
def get_employee_profile(
    user_id: uuid.UUID,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> EmployeeProfileRead:
    """Read an employee HR profile under fail-closed RBAC, anti-IDOR, and field redaction."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.hr_profile_service.get_employee_profile(
        db,
        actor=actor,
        user_id=user_id,
    )


@router.patch(
    "/employees/{user_id}",
    response_model=EmployeeProfileRead,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def update_employee_profile(
    user_id: uuid.UUID,
    payload: EmployeeProfileUpdateRequest,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> EmployeeProfileRead:
    """Update an employee HR profile with optimistic locking and cycle validation (hr_officer)."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.hr_profile_service.update_employee_profile(
        actor=actor,
        user_id=user_id,
        payload=payload,
        client_ip=client_ip,
    )


# ---------------------------------------------------------------------------
# Work Calendars & Public Holidays
# ---------------------------------------------------------------------------


@router.get("/work-calendars", response_model=list[WorkCalendarRead])
def list_work_calendars(
    response: Response,
    include_inactive: bool = Query(default=False),
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[WorkCalendarRead]:
    """List configurable work calendars (inactive calendars restricted to hr_officer)."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.list_work_calendars(
        db,
        actor=actor,
        include_inactive=include_inactive,
    )


@router.post(
    "/work-calendars",
    response_model=WorkCalendarRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def create_work_calendar(
    payload: WorkCalendarCreateRequest,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> WorkCalendarRead:
    """Create a configurable work calendar (hr_officer only)."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.create_work_calendar(
        actor=actor,
        payload=payload,
        client_ip=client_ip,
    )


@router.get("/work-calendars/{code}", response_model=WorkCalendarRead)
def get_work_calendar(
    code: str,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> WorkCalendarRead:
    """Read a single work calendar by code."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.get_work_calendar(
        db,
        actor=actor,
        code=code,
    )


@router.patch(
    "/work-calendars/{code}",
    response_model=WorkCalendarRead,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def update_work_calendar(
    code: str,
    payload: WorkCalendarUpdateRequest,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> WorkCalendarRead:
    """Update or soft-deactivate a work calendar (hr_officer only)."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.update_work_calendar(
        actor=actor,
        code=code,
        payload=payload,
        client_ip=client_ip,
    )


@router.get("/holidays", response_model=list[PublicHolidayRead])
def list_public_holidays(
    response: Response,
    calendar_code: str = Query(min_length=2, max_length=32),
    year: int | None = Query(default=None, ge=2000, le=2200),
    include_inactive: bool = Query(default=False),
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[PublicHolidayRead]:
    """List public holidays for a calendar (inactive holidays restricted to hr_officer)."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.list_public_holidays(
        db,
        actor=actor,
        calendar_code=calendar_code,
        year=year,
        include_inactive=include_inactive,
    )


@router.post(
    "/holidays",
    response_model=PublicHolidayRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def create_public_holiday(
    payload: PublicHolidayCreateRequest,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> PublicHolidayRead:
    """Create a full-day (1.00) or half-day (0.50) public holiday (hr_officer only)."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.create_public_holiday(
        actor=actor,
        payload=payload,
        client_ip=client_ip,
    )


@router.patch(
    "/holidays/{holiday_id}",
    response_model=PublicHolidayRead,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def update_public_holiday(
    holiday_id: uuid.UUID,
    payload: PublicHolidayUpdateRequest,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> PublicHolidayRead:
    """Update or soft-deactivate a public holiday (hr_officer only)."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.update_public_holiday(
        actor=actor,
        holiday_id=holiday_id,
        payload=payload,
        client_ip=client_ip,
    )


# ---------------------------------------------------------------------------
# Leave Types, Versioned Leave Policies & Deterministic Previews
# ---------------------------------------------------------------------------


@router.get("/leave-types", response_model=list[LeaveTypeRead])
def list_leave_types(
    response: Response,
    include_inactive: bool = Query(default=False),
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[LeaveTypeRead]:
    """List configurable leave types (inactive types restricted to hr_officer)."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.list_leave_types(
        db,
        actor=actor,
        include_inactive=include_inactive,
    )


@router.post(
    "/leave-types",
    response_model=LeaveTypeRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def create_leave_type(
    payload: LeaveTypeCreateRequest,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> LeaveTypeRead:
    """Create a configurable leave type (hr_officer only)."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.create_leave_type(
        actor=actor,
        payload=payload,
        client_ip=client_ip,
    )


@router.get("/leave-types/{leave_type_id}", response_model=LeaveTypeRead)
def get_leave_type(
    leave_type_id: uuid.UUID,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> LeaveTypeRead:
    """Read a single leave type by ID."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.get_leave_type(
        db,
        actor=actor,
        leave_type_id=leave_type_id,
    )


@router.patch(
    "/leave-types/{leave_type_id}",
    response_model=LeaveTypeRead,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def update_leave_type(
    leave_type_id: uuid.UUID,
    payload: LeaveTypeUpdateRequest,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> LeaveTypeRead:
    """Update a leave type with optimistic locking (hr_officer only)."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.update_leave_type(
        actor=actor,
        leave_type_id=leave_type_id,
        payload=payload,
        client_ip=client_ip,
    )


@router.get("/leave-policies", response_model=list[LeavePolicyRead])
def list_leave_policies(
    response: Response,
    leave_type_id: uuid.UUID | None = Query(default=None),
    policy_code: str | None = Query(default=None, min_length=2, max_length=64),
    include_inactive: bool = Query(default=False),
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[LeavePolicyRead]:
    """List versioned leave policies (inactive versions restricted to hr_officer)."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.list_leave_policies(
        db,
        actor=actor,
        leave_type_id=leave_type_id,
        policy_code=policy_code,
        include_inactive=include_inactive,
    )


@router.post(
    "/leave-policies",
    response_model=LeavePolicyRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def create_leave_policy(
    payload: LeavePolicyCreateRequest,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> LeavePolicyRead:
    """Create version 1 of a configurable leave policy (hr_officer only)."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.create_leave_policy(
        actor=actor,
        payload=payload,
        client_ip=client_ip,
    )


@router.post(
    "/leave-policies/{policy_code}/versions",
    response_model=LeavePolicyRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def create_leave_policy_version(
    policy_code: str,
    payload: LeavePolicyNewVersionRequest,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> LeavePolicyRead:
    """Publish an immutable new version (max+1) of an existing policy (hr_officer only)."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.create_leave_policy_version(
        actor=actor,
        policy_code=policy_code,
        payload=payload,
        client_ip=client_ip,
    )


@router.post(
    "/leave-policies/{policy_id}/deactivate",
    response_model=LeavePolicyRead,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def deactivate_leave_policy(
    policy_id: uuid.UUID,
    payload: LeavePolicyDeactivateRequest,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> LeavePolicyRead:
    """Soft-deactivate a leave policy version without deleting history (hr_officer only)."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.deactivate_leave_policy(
        actor=actor,
        policy_id=policy_id,
        reason=payload.reason,
        client_ip=client_ip,
    )


@router.post(
    "/previews/working-days",
    response_model=WorkingDayPreviewRead,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def preview_working_days(
    payload: WorkingDayPreviewRequest,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> WorkingDayPreviewRead:
    """Deterministically preview working days and frozen calendar snapshot."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.preview_working_days(
        db,
        actor=actor,
        payload=payload,
    )


@router.post(
    "/previews/entitlement",
    response_model=LeaveEntitlementPreviewRead,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def preview_leave_entitlement(
    payload: LeaveEntitlementPreviewRequest,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> LeaveEntitlementPreviewRead:
    """Deterministically preview tenure & versioned-policy entitlement within caller scope."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.preview_leave_entitlement(
        db,
        actor=actor,
        employee_user_id=payload.employee_user_id,
        leave_type_id=payload.leave_type_id,
        as_of_date=payload.as_of_date,
        prior_unused_days=payload.prior_unused_days,
        active_months_in_year=payload.active_months_in_year,
    )


# ---------------------------------------------------------------------------
# Leave Balances & Immutable Balance Ledger
# ---------------------------------------------------------------------------


@router.get("/balances", response_model=list[LeaveBalanceRead])
def list_leave_balances(
    response: Response,
    employee_user_id: uuid.UUID | None = Query(default=None),
    department_id: uuid.UUID | None = Query(default=None),
    accrual_year: int | None = Query(default=None, ge=2000, le=2200),
    leave_type_id: uuid.UUID | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[LeaveBalanceRead]:
    """List leave balances strictly bounded by caller's server-enforced HR scope."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.list_leave_balances(
        db,
        actor=actor,
        employee_user_id=employee_user_id,
        department_id=department_id,
        accrual_year=accrual_year,
        leave_type_id=leave_type_id,
        limit=limit,
        offset=offset,
    )


@router.get("/balances/me", response_model=list[LeaveBalanceRead])
def list_my_leave_balances(
    response: Response,
    accrual_year: int | None = Query(default=None, ge=2000, le=2200),
    leave_type_id: uuid.UUID | None = Query(default=None),
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[LeaveBalanceRead]:
    """List the authenticated user's own leave balances."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.list_leave_balances(
        db,
        actor=actor,
        employee_user_id=actor.id,
        accrual_year=accrual_year,
        leave_type_id=leave_type_id,
    )


@router.post(
    "/balances/accrue",
    response_model=LeaveBalanceRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def run_leave_accrual(
    payload: LeaveAccrualRunRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> LeaveBalanceRead:
    """Grant idempotent policy-calculated leave accrual (hr_officer only)."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.run_leave_accrual(
        actor=actor,
        payload=payload,
        client_ip=client_ip,
        idempotency_key=idempotency_key,
    )


@router.get("/balances/{balance_id}", response_model=LeaveBalanceRead)
def get_leave_balance(
    balance_id: uuid.UUID,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> LeaveBalanceRead:
    """Read a single leave balance under fail-closed HR scope and anti-IDOR protection."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.get_leave_balance(
        db,
        actor=actor,
        balance_id=balance_id,
    )


@router.get("/balances/{balance_id}/ledger", response_model=list[LeaveBalanceLedgerRead])
def list_leave_balance_ledger(
    balance_id: uuid.UUID,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[LeaveBalanceLedgerRead]:
    """Read immutable ledger entries for a leave balance (strictly hr_officer or owner)."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.list_leave_balance_ledger(
        db,
        actor=actor,
        balance_id=balance_id,
    )


@router.post(
    "/balances/{balance_id}/adjust",
    response_model=LeaveBalanceRead,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def adjust_leave_balance(
    balance_id: uuid.UUID,
    payload: LeaveBalanceAdjustRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> LeaveBalanceRead:
    """Apply an audited, optimistic-locked HR manual balance adjustment (hr_officer only)."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_policy_service.adjust_leave_balance(
        actor=actor,
        balance_id=balance_id,
        payload=payload,
        client_ip=client_ip,
        idempotency_key=idempotency_key,
    )


# ---------------------------------------------------------------------------
# Leave Requests & Approval Workflow
# ---------------------------------------------------------------------------


@router.get("/leave-requests", response_model=list[LeaveRequestRead])
def list_leave_requests(
    response: Response,
    mine_only: bool = Query(default=False),
    employee_user_id: uuid.UUID | None = Query(default=None),
    department_id: uuid.UUID | None = Query(default=None),
    status_filter: LeaveRequestStatus | None = Query(default=None, alias="status"),
    leave_type_id: uuid.UUID | None = Query(default=None),
    from_date: date | None = Query(default=None),
    to_date: date | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[LeaveRequestRead]:
    """List leave requests strictly within the caller's server-enforced HR scope."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_workflow_service.list_leave_requests(
        db,
        actor=actor,
        mine_only=mine_only,
        employee_user_id=employee_user_id,
        department_id=department_id,
        status=status_filter,
        leave_type_id=leave_type_id,
        from_date=from_date,
        to_date=to_date,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/leave-requests",
    response_model=LeaveRequestRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def create_leave_request(
    payload: LeaveRequestCreateRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> LeaveRequestRead:
    """Create a DRAFT leave request with frozen working-day snapshot and idempotency."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_workflow_service.create_leave_request(
        actor=actor,
        payload=payload,
        client_ip=client_ip,
        idempotency_key=idempotency_key,
    )


@router.get("/leave-requests/pending-approvals", response_model=list[LeaveRequestRead])
def list_pending_leave_approvals(
    response: Response,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[LeaveRequestRead]:
    """List SoD-filtered pending leave requests awaiting manager or hr_officer approval."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_workflow_service.list_pending_leave_approvals(
        db,
        actor=actor,
        limit=limit,
        offset=offset,
    )


@router.get("/leave-requests/{leave_request_id}", response_model=LeaveRequestRead)
def get_leave_request(
    leave_request_id: uuid.UUID,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> LeaveRequestRead:
    """Read a single leave request after strict RBAC and anti-enumeration checks."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_workflow_service.get_leave_request(
        db,
        actor=actor,
        leave_request_id=leave_request_id,
    )


@router.patch(
    "/leave-requests/{leave_request_id}",
    response_model=LeaveRequestRead,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def update_leave_request(
    leave_request_id: uuid.UUID,
    payload: LeaveRequestUpdateRequest,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> LeaveRequestRead:
    """Edit a DRAFT or NEEDS_REVISION leave request (owner only, optimistic locked)."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_workflow_service.update_leave_request(
        actor=actor,
        leave_request_id=leave_request_id,
        payload=payload,
        client_ip=client_ip,
    )


@router.post(
    "/leave-requests/{leave_request_id}/submit",
    response_model=LeaveRequestRead,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def submit_leave_request(
    leave_request_id: uuid.UUID,
    payload: LeaveRequestSubmitRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> LeaveRequestRead:
    """Atomically reserve pending balance, open approval task, and submit leave request."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_workflow_service.submit_leave_request(
        actor=actor,
        leave_request_id=leave_request_id,
        payload=payload,
        client_ip=client_ip,
        idempotency_key=idempotency_key,
    )


@router.post(
    "/leave-requests/{leave_request_id}/decide",
    response_model=LeaveRequestRead,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def decide_leave_request(
    leave_request_id: uuid.UUID,
    payload: LeaveRequestDecisionRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> LeaveRequestRead:
    """Approve, reject, or request revision on a pending leave request with SoD checks."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_workflow_service.decide_leave_request(
        actor=actor,
        leave_request_id=leave_request_id,
        payload=payload,
        client_ip=client_ip,
        idempotency_key=idempotency_key,
    )


@router.post(
    "/leave-requests/{leave_request_id}/cancel",
    response_model=LeaveCancelResultRead,
    dependencies=[Depends(assert_trusted_origin_and_json)],
)
def cancel_leave_request(
    leave_request_id: uuid.UUID,
    payload: LeaveRequestCancelRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: CurrentUser = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
    client_ip: str = Depends(get_client_ip_dep),
) -> LeaveCancelResultRead:
    """Cancel a draft, pending, or approved leave request with balance release/refund."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_workflow_service.cancel_leave_request(
        actor=actor,
        leave_request_id=leave_request_id,
        payload=payload,
        client_ip=client_ip,
        idempotency_key=idempotency_key,
    )


@router.get(
    "/leave-requests/{leave_request_id}/events",
    response_model=list[LeaveApprovalEventRead],
)
def list_leave_approval_events(
    leave_request_id: uuid.UUID,
    response: Response,
    actor: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    container: AppContainer = Depends(get_container),
) -> list[LeaveApprovalEventRead]:
    """Read the immutable audit-linked approval history of an authorized leave request."""
    response.headers["Cache-Control"] = _NO_STORE_HEADER
    return container.leave_workflow_service.list_leave_approval_events(
        db,
        actor=actor,
        leave_request_id=leave_request_id,
    )
