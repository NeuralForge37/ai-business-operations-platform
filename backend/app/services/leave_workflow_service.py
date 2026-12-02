"""Leave request & approval workflow service with atomic balance ledger, tasks, and audit.

Canonical lock order aligned with global platform lock hierarchy (zero deadlock):
    employee_profiles (HR-1) -> leave_request_sequences (HR-1b, create only)
    -> leave_requests (HR-2) -> leave_balances (HR-3)
    -> operational_tasks (10) -> audit_chain_state (11)
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import CursorResult, Engine, and_, or_, select, update
from sqlalchemy.orm import Session

from app.core.authorization import (
    CurrentUser,
    assert_can_access_hr_domain,
    assert_can_cancel_leave_request,
    assert_can_create_leave_request,
    assert_can_edit_leave_request,
    assert_can_list_pending_leave_approvals,
    assert_can_read_leave_request,
    authorize_leave_decision,
    resolve_employee_profile_list_scope,
)
from app.core.config import Settings
from app.core.database import run_locked_write_transaction, with_row_lock
from app.core.exceptions import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationDomainError,
)
from app.core.types import quantize_decimal, utc_now
from app.models.audit import AuditActorType, AuditEventCategory
from app.models.hr import (
    ACTIVE_LEAVE_OVERLAP_STATUSES,
    EmployeeProfile,
    EmploymentStatus,
    LeaveApprovalEvent,
    LeaveApprovalEventType,
    LeaveBalance,
    LeaveBalanceLedger,
    LeaveBalanceLedgerEntryType,
    LeaveRequest,
    LeaveRequestSequence,
    LeaveRequestStatus,
    LeaveType,
    PublicHoliday,
    WorkCalendarConfig,
)
from app.models.task import (
    OperationalTask,
    OperationalTaskEvent,
    TaskResolutionCode,
    TaskStatus,
    TaskType,
)
from app.models.user import Role, User
from app.schemas.hr import (
    LeaveApprovalEventRead,
    LeaveCancelResultRead,
    LeaveDecisionAction,
    LeaveRequestCancelRequest,
    LeaveRequestCreateRequest,
    LeaveRequestDecisionRequest,
    LeaveRequestRead,
    LeaveRequestSubmitRequest,
    LeaveRequestUpdateRequest,
)
from app.services.audit_service import (
    AuditService,
    canonical_json,
    hash_idempotency_payload,
    validate_idempotency_key,
)
from app.services.leave_calculator import (
    HolidaySpec,
    WorkCalendarSpec,
    WorkingDayBreakdown,
    calculate_working_days,
    compute_available_leave_days,
    parse_weekend_days_json,
)
from app.services.notification_service import NotificationService
from app.services.task_workflow_service import TaskWorkflowService

_ZERO = Decimal("0.00")
_MAX_LIST_LIMIT = 200

EDITABLE_LEAVE_STATUSES: frozenset[str] = frozenset(
    {
        LeaveRequestStatus.DRAFT.value,
        LeaveRequestStatus.NEEDS_REVISION.value,
    }
)

PENDING_LEAVE_STATUSES: frozenset[str] = frozenset(
    {
        LeaveRequestStatus.PENDING_MANAGER.value,
        LeaveRequestStatus.PENDING_HR.value,
    }
)

ALLOWED_LEAVE_TRANSITIONS: dict[LeaveRequestStatus, frozenset[LeaveRequestStatus]] = {
    LeaveRequestStatus.DRAFT: frozenset(
        {
            LeaveRequestStatus.PENDING_MANAGER,
            LeaveRequestStatus.PENDING_HR,
            LeaveRequestStatus.CANCELLED,
        }
    ),
    LeaveRequestStatus.NEEDS_REVISION: frozenset(
        {
            LeaveRequestStatus.PENDING_MANAGER,
            LeaveRequestStatus.PENDING_HR,
            LeaveRequestStatus.CANCELLED,
        }
    ),
    LeaveRequestStatus.PENDING_MANAGER: frozenset(
        {
            LeaveRequestStatus.PENDING_HR,
            LeaveRequestStatus.APPROVED,
            LeaveRequestStatus.NEEDS_REVISION,
            LeaveRequestStatus.REJECTED,
            LeaveRequestStatus.CANCELLED,
        }
    ),
    LeaveRequestStatus.PENDING_HR: frozenset(
        {
            LeaveRequestStatus.APPROVED,
            LeaveRequestStatus.NEEDS_REVISION,
            LeaveRequestStatus.REJECTED,
            LeaveRequestStatus.CANCELLED,
        }
    ),
    LeaveRequestStatus.APPROVED: frozenset({LeaveRequestStatus.CANCELLED}),
    LeaveRequestStatus.REJECTED: frozenset(),
    LeaveRequestStatus.CANCELLED: frozenset(),
}

_DECISION_EVENT_TYPES: tuple[str, ...] = (
    LeaveApprovalEventType.MANAGER_APPROVED.value,
    LeaveApprovalEventType.HR_APPROVED.value,
    LeaveApprovalEventType.REJECTED.value,
    LeaveApprovalEventType.REVISION_REQUESTED.value,
)


def _assert_leave_transition(
    from_status: LeaveRequestStatus,
    to_status: LeaveRequestStatus,
) -> None:
    if to_status not in ALLOWED_LEAVE_TRANSITIONS[from_status]:
        raise ConflictError(
            f"Cannot transition leave request from {from_status.value} to {to_status.value}.",
            error_code="INVALID_LEAVE_TRANSITION",
        )


def _to_leave_read(req: LeaveRequest) -> LeaveRequestRead:
    return LeaveRequestRead(
        id=req.id,
        request_number=req.request_number,
        employee_user_id=req.employee_user_id,
        department_id=req.department_id,
        leave_type_id=req.leave_type_id,
        accrual_year=req.accrual_year,
        start_date=req.start_date,
        end_date=req.end_date,
        start_half_day=req.start_half_day,
        end_half_day=req.end_half_day,
        requested_days=req.requested_days,
        calendar_snapshot=cast(dict[str, Any], json.loads(req.calendar_snapshot_json)),
        status=LeaveRequestStatus(req.status),
        current_approver_role=req.current_approver_role,
        current_approver_user_id=req.current_approver_user_id,
        reason_safe=req.reason_safe,
        version=req.version,
        submitted_at=req.submitted_at,
        finalized_at=req.finalized_at,
        created_at=req.created_at,
        updated_at=req.updated_at,
    )


def _to_leave_event_read(evt: LeaveApprovalEvent) -> LeaveApprovalEventRead:
    return LeaveApprovalEventRead(
        id=evt.id,
        leave_request_id=evt.leave_request_id,
        event_type=LeaveApprovalEventType(evt.event_type),
        from_status=(
            LeaveRequestStatus(evt.from_status) if evt.from_status is not None else None
        ),
        to_status=LeaveRequestStatus(evt.to_status),
        actor_id=evt.actor_id,
        actor_role=evt.actor_role,
        audit_log_id=evt.audit_log_id,
        comment_safe=evt.comment_safe,
        metadata=cast(dict[str, Any], json.loads(evt.metadata_json)),
        created_at=evt.created_at,
    )


class LeaveWorkflowService:
    """Orchestrates leave request lifecycle, Decimal balance reservation, and HR tasks."""

    def __init__(
        self,
        *,
        settings: Settings,
        engine: Engine,
        notification_service: NotificationService,
        task_workflow_service: TaskWorkflowService,
    ) -> None:
        self._settings = settings
        self._engine = engine
        self._notifications = notification_service
        self._tasks = task_workflow_service

    # ------------------------------------------------------------------
    # Internal Transaction Helpers (Always Called Inside Locked Tx)
    # ------------------------------------------------------------------

    @staticmethod
    def _next_request_number_in_tx(
        tx_db: Session, *, fiscal_year: int, now: datetime
    ) -> str:
        seq = tx_db.execute(
            with_row_lock(
                select(LeaveRequestSequence).where(
                    LeaveRequestSequence.fiscal_year == fiscal_year
                ),
                tx_db,
            )
        ).scalar_one_or_none()
        if seq is None:
            seq = LeaveRequestSequence(
                fiscal_year=fiscal_year, last_number=1, updated_at=now
            )
            tx_db.add(seq)
            tx_db.flush()
            return f"LR-{fiscal_year}-{1:06d}"

        next_num = seq.last_number + 1
        seq.last_number = next_num
        seq.updated_at = now
        tx_db.flush()
        return f"LR-{fiscal_year}-{next_num:06d}"

    @staticmethod
    def _compute_breakdown_in_tx(
        tx_db: Session,
        *,
        profile: EmployeeProfile,
        leave_type: LeaveType,
        start_date: date,
        end_date: date,
        start_half_day: bool,
        end_half_day: bool,
    ) -> WorkingDayBreakdown:
        cal = tx_db.execute(
            select(WorkCalendarConfig).where(
                WorkCalendarConfig.code == profile.calendar_code,
                WorkCalendarConfig.is_active.is_(True),
            )
        ).scalar_one_or_none()
        if cal is None:
            raise ValidationDomainError(
                "Employee work calendar does not exist or is inactive.",
                error_code="INVALID_WORK_CALENDAR",
            )

        holidays = (
            tx_db.execute(
                select(PublicHoliday)
                .where(
                    PublicHoliday.calendar_code == cal.code,
                    PublicHoliday.is_active.is_(True),
                    PublicHoliday.holiday_date >= start_date,
                    PublicHoliday.holiday_date <= end_date,
                )
                .order_by(PublicHoliday.holiday_date.asc())
            )
            .scalars()
            .all()
        )
        spec = WorkCalendarSpec(
            code=cal.code,
            weekend_days=parse_weekend_days_json(cal.weekend_days_json),
            holidays=tuple(
                HolidaySpec(
                    holiday_date=h.holiday_date,
                    name=h.name,
                    day_fraction=h.day_fraction,
                )
                for h in holidays
            ),
        )
        breakdown = calculate_working_days(
            start_date=start_date,
            end_date=end_date,
            calendar_spec=spec,
            allow_half_day=leave_type.allow_half_day,
            start_half_day=start_half_day,
            end_half_day=end_half_day,
        )
        if (
            leave_type.max_consecutive_days is not None
            and breakdown.requested_days > Decimal(leave_type.max_consecutive_days)
        ):
            raise ValidationDomainError(
                f"Requested working days ({breakdown.requested_days}) exceed the "
                f"maximum allowed ({leave_type.max_consecutive_days}) for this leave type.",
                error_code="MAX_CONSECUTIVE_DAYS_EXCEEDED",
            )
        return breakdown

    @staticmethod
    def _assert_no_overlap_in_tx(
        tx_db: Session,
        *,
        employee_user_id: uuid.UUID,
        start_date: date,
        end_date: date,
        exclude_request_id: uuid.UUID | None = None,
    ) -> None:
        stmt = select(LeaveRequest.id).where(
            LeaveRequest.employee_user_id == employee_user_id,
            LeaveRequest.status.in_(tuple(ACTIVE_LEAVE_OVERLAP_STATUSES)),
            LeaveRequest.start_date <= end_date,
            LeaveRequest.end_date >= start_date,
        )
        if exclude_request_id is not None:
            stmt = stmt.where(LeaveRequest.id != exclude_request_id)
        overlapping_id = tx_db.execute(stmt.limit(1)).scalar_one_or_none()
        if overlapping_id is not None:
            raise ConflictError(
                "Selected leave dates overlap an existing pending or approved leave request.",
                error_code="LEAVE_DATE_OVERLAP",
            )

    @staticmethod
    def _resolve_hr_pool_department_in_tx(
        tx_db: Session,
        *,
        excluded_user_ids: set[uuid.UUID],
    ) -> uuid.UUID:
        """Verify at least one SoD-eligible active hr_officer exists and return HR dept ID."""
        stmt = select(User).where(
            User.role == Role.HR_OFFICER.value,
            User.is_active.is_(True),
        )
        if excluded_user_ids:
            stmt = stmt.where(User.id.notin_(excluded_user_ids))
        hr_user = tx_db.execute(
            stmt.order_by(User.created_at.asc()).limit(1)
        ).scalar_one_or_none()
        if hr_user is None:
            raise ConflictError(
                "No eligible active hr_officer approver is available for this leave request.",
                error_code="NO_ELIGIBLE_APPROVER",
            )
        return hr_user.department_id

    @classmethod
    def _resolve_first_approver_in_tx(
        cls,
        tx_db: Session,
        *,
        profile: EmployeeProfile,
        employee_user: User,
    ) -> tuple[LeaveRequestStatus, Role, uuid.UUID | None, uuid.UUID]:
        """Determine (target_status, approver_role, approver_user_id, task_department_id).

        Binding rules (Decision #4 + SoD):
        - Never route to the employee themselves, an inactive user, or an unauthorized role.
        - If profile.manager_user_id points to an active department_manager -> PENDING_MANAGER
          assigned directly to that manager.
        - If profile.manager_user_id points to an active hr_officer -> PENDING_HR pool.
        - If employee is a department_manager or hr_officer with no active authorized upper
          manager -> PENDING_HR pool (excluding self for SoD).
        - Otherwise, if employee's department has an active department_manager -> PENDING_MANAGER
          department pool; else fallback to PENDING_HR pool.
        """
        if profile.manager_user_id is not None and profile.manager_user_id != employee_user.id:
            mgr = tx_db.execute(
                select(User).where(User.id == profile.manager_user_id)
            ).scalar_one_or_none()
            if mgr is not None and mgr.is_active:
                if mgr.role == Role.DEPARTMENT_MANAGER.value:
                    return (
                        LeaveRequestStatus.PENDING_MANAGER,
                        Role.DEPARTMENT_MANAGER,
                        mgr.id,
                        mgr.department_id,
                    )
                if mgr.role == Role.HR_OFFICER.value:
                    hr_dept_id = cls._resolve_hr_pool_department_in_tx(
                        tx_db, excluded_user_ids={employee_user.id}
                    )
                    return (
                        LeaveRequestStatus.PENDING_HR,
                        Role.HR_OFFICER,
                        None,
                        hr_dept_id,
                    )

        if employee_user.role in {Role.DEPARTMENT_MANAGER.value, Role.HR_OFFICER.value}:
            hr_dept_id = cls._resolve_hr_pool_department_in_tx(
                tx_db, excluded_user_ids={employee_user.id}
            )
            return (
                LeaveRequestStatus.PENDING_HR,
                Role.HR_OFFICER,
                None,
                hr_dept_id,
            )

        dept_mgr = tx_db.execute(
            select(User.id)
            .where(
                User.department_id == employee_user.department_id,
                User.role == Role.DEPARTMENT_MANAGER.value,
                User.is_active.is_(True),
                User.id != employee_user.id,
            )
            .limit(1)
        ).scalar_one_or_none()
        if dept_mgr is not None:
            return (
                LeaveRequestStatus.PENDING_MANAGER,
                Role.DEPARTMENT_MANAGER,
                None,
                employee_user.department_id,
            )

        hr_dept_id = cls._resolve_hr_pool_department_in_tx(
            tx_db, excluded_user_ids={employee_user.id}
        )
        return (
            LeaveRequestStatus.PENDING_HR,
            Role.HR_OFFICER,
            None,
            hr_dept_id,
        )

    @staticmethod
    def _lock_and_update_balance_in_tx(
        tx_db: Session,
        *,
        employee_user_id: uuid.UUID,
        leave_type_id: uuid.UUID,
        accrual_year: int,
        delta_pending: Decimal,
        delta_used: Decimal,
        require_available: Decimal | None,
        now: datetime,
    ) -> LeaveBalance:
        """Atomically lock LeaveBalance (Step HR-3), verify Decimal invariants, and update."""
        balance = tx_db.execute(
            with_row_lock(
                select(LeaveBalance).where(
                    LeaveBalance.employee_user_id == employee_user_id,
                    LeaveBalance.leave_type_id == leave_type_id,
                    LeaveBalance.accrual_year == accrual_year,
                ),
                tx_db,
            )
        ).scalar_one_or_none()
        if balance is None:
            raise ValidationDomainError(
                "No leave balance exists for this employee, leave type, and year.",
                error_code="INSUFFICIENT_LEAVE_BALANCE",
            )

        if require_available is not None:
            available = compute_available_leave_days(
                entitled_days=balance.entitled_days,
                carryover_days=balance.carryover_days,
                adjustment_days=balance.adjustment_days,
                pending_days=balance.pending_days,
                used_days=balance.used_days,
            )
            if available < require_available:
                raise ValidationDomainError(
                    f"Insufficient available leave balance ({available} days available, "
                    f"{require_available} days required).",
                    error_code="INSUFFICIENT_LEAVE_BALANCE",
                )

        new_pending = quantize_decimal(balance.pending_days + delta_pending, 2)
        new_used = quantize_decimal(balance.used_days + delta_used, 2)
        if new_pending < _ZERO or new_used < _ZERO:
            raise ConflictError(
                "Balance accounting invariant violation: pending or used days cannot be negative.",
                error_code="LEAVE_BALANCE_INVARIANT_ERROR",
            )
        new_available = compute_available_leave_days(
            entitled_days=balance.entitled_days,
            carryover_days=balance.carryover_days,
            adjustment_days=balance.adjustment_days,
            pending_days=new_pending,
            used_days=new_used,
        )
        if new_available < _ZERO:
            raise ValidationDomainError(
                "Operation would result in a negative available leave balance.",
                error_code="INSUFFICIENT_LEAVE_BALANCE",
            )

        res = cast(
            CursorResult[Any],
            tx_db.execute(
                update(LeaveBalance)
                .where(
                    LeaveBalance.id == balance.id,
                    LeaveBalance.version == balance.version,
                )
                .values(
                    pending_days=new_pending,
                    used_days=new_used,
                    version=balance.version + 1,
                    updated_at=now,
                )
            ),
        )
        if res.rowcount != 1:  # pragma: no cover
            raise ConflictError(
                "Leave balance was modified concurrently.",
                error_code="VERSION_CONFLICT",
            )
        tx_db.expire(balance)
        return tx_db.execute(
            select(LeaveBalance).where(LeaveBalance.id == balance.id)
        ).scalar_one()

    # ------------------------------------------------------------------
    # Write Operations (Create, Update Draft, Submit, Decide, Cancel)
    # ------------------------------------------------------------------

    def create_leave_request(
        self,
        *,
        actor: CurrentUser,
        payload: LeaveRequestCreateRequest,
        client_ip: str,
        idempotency_key: str | None = None,
    ) -> LeaveRequestRead:
        """Create a DRAFT leave request with frozen working-day snapshot and idempotency."""
        assert_can_create_leave_request(actor)
        clean_idem = validate_idempotency_key(idempotency_key)
        p_hash = hash_idempotency_payload(
            {
                "action": "CREATE_LEAVE_REQUEST",
                "employee_user_id": str(actor.id),
                "leave_type_id": str(payload.leave_type_id),
                "start_date": payload.start_date.isoformat(),
                "end_date": payload.end_date.isoformat(),
                "start_half_day": payload.start_half_day,
                "end_half_day": payload.end_half_day,
                "reason": payload.reason,
            }
        )

        def _tx(tx_db: Session) -> LeaveRequestRead:
            now = utc_now()
            # Lock Step HR-1: EmployeeProfile
            profile = tx_db.execute(
                with_row_lock(
                    select(EmployeeProfile).where(EmployeeProfile.user_id == actor.id),
                    tx_db,
                )
            ).scalar_one_or_none()
            if profile is None:
                raise NotFoundError(
                    "Employee HR profile is required before creating a leave request.",
                    error_code="EMPLOYEE_PROFILE_NOT_FOUND",
                )
            if profile.employment_status == EmploymentStatus.TERMINATED.value:
                raise ValidationDomainError(
                    "Terminated employees cannot create leave requests.",
                    error_code="EMPLOYEE_TERMINATED",
                )

            if clean_idem is not None:
                existing = tx_db.execute(
                    select(LeaveRequest).where(
                        LeaveRequest.employee_user_id == actor.id,
                        LeaveRequest.create_idempotency_key == clean_idem,
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    if existing.create_payload_hash != p_hash:
                        raise ConflictError(
                            "Idempotency-Key reused with different leave request payload.",
                            error_code="IDEMPOTENCY_CONFLICT",
                        )
                    return _to_leave_read(existing)

            leave_type = tx_db.execute(
                select(LeaveType).where(
                    LeaveType.id == payload.leave_type_id,
                    LeaveType.is_active.is_(True),
                )
            ).scalar_one_or_none()
            if leave_type is None:
                raise NotFoundError(
                    "Active leave type not found.",
                    error_code="LEAVE_TYPE_NOT_FOUND",
                )

            breakdown = self._compute_breakdown_in_tx(
                tx_db,
                profile=profile,
                leave_type=leave_type,
                start_date=payload.start_date,
                end_date=payload.end_date,
                start_half_day=payload.start_half_day,
                end_half_day=payload.end_half_day,
            )
            self._assert_no_overlap_in_tx(
                tx_db,
                employee_user_id=actor.id,
                start_date=payload.start_date,
                end_date=payload.end_date,
            )

            accrual_year = payload.start_date.year
            # Lock Step HR-1b: Sequence
            req_number = self._next_request_number_in_tx(
                tx_db, fiscal_year=accrual_year, now=now
            )

            req = LeaveRequest(
                request_number=req_number,
                employee_user_id=actor.id,
                department_id=actor.department_id,
                leave_type_id=leave_type.id,
                accrual_year=accrual_year,
                start_date=payload.start_date,
                end_date=payload.end_date,
                start_half_day=payload.start_half_day,
                end_half_day=payload.end_half_day,
                requested_days=breakdown.requested_days,
                calendar_snapshot_json=breakdown.snapshot_json,
                status=LeaveRequestStatus.DRAFT.value,
                current_approver_role=None,
                current_approver_user_id=None,
                reason_safe=payload.reason,
                version=1,
                create_idempotency_key=clean_idem,
                create_payload_hash=p_hash if clean_idem is not None else None,
                submitted_at=None,
                finalized_at=None,
                created_at=now,
                updated_at=now,
            )
            tx_db.add(req)
            tx_db.flush()

            # Lock Step 11 (LAST): Audit Chain
            audit_entry = AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="HR_LEAVE_REQUEST_CREATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="leave_request",
                entity_id=str(req.id),
                payload={
                    "request_number": req.request_number,
                    "employee_user_id": str(req.employee_user_id),
                    "department_id": str(req.department_id),
                    "leave_type_code": leave_type.code,
                    "start_date": req.start_date.isoformat(),
                    "end_date": req.end_date.isoformat(),
                    "requested_days": str(req.requested_days),
                    "status": req.status,
                },
                ip_address=client_ip,
                created_at=now,
            )

            tx_db.add(
                LeaveApprovalEvent(
                    leave_request_id=req.id,
                    event_type=LeaveApprovalEventType.CREATED.value,
                    from_status=None,
                    to_status=LeaveRequestStatus.DRAFT.value,
                    actor_id=actor.id,
                    actor_role=actor.role.value,
                    audit_log_id=audit_entry.id,
                    idempotency_key=clean_idem,
                    payload_hash=p_hash if clean_idem is not None else None,
                    comment_safe=None,
                    metadata_json=canonical_json(
                        {
                            "leave_type_code": leave_type.code,
                            "requested_days": str(req.requested_days),
                        }
                    ),
                    created_at=now,
                )
            )
            tx_db.flush()
            return _to_leave_read(req)

        return run_locked_write_transaction(
            self._engine,
            _tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def update_leave_request(
        self,
        *,
        actor: CurrentUser,
        leave_request_id: uuid.UUID,
        payload: LeaveRequestUpdateRequest,
        client_ip: str,
    ) -> LeaveRequestRead:
        """Edit a DRAFT or NEEDS_REVISION leave request (owner only, optimistic locked)."""
        assert_can_access_hr_domain(actor)

        def _tx(tx_db: Session) -> LeaveRequestRead:
            now = utc_now()
            owner_id = tx_db.execute(
                select(LeaveRequest.employee_user_id).where(
                    LeaveRequest.id == leave_request_id
                )
            ).scalar_one_or_none()
            if owner_id is None:
                if actor.role != Role.HR_OFFICER:
                    raise ForbiddenError(
                        "You do not have access to this leave request.",
                        error_code="SCOPE_FORBIDDEN",
                    )
                raise NotFoundError(
                    "Leave request not found.", error_code="LEAVE_REQUEST_NOT_FOUND"
                )
            assert_can_edit_leave_request(actor, employee_user_id=owner_id)

            # Canonical Lock Step HR-1 -> HR-2
            profile = tx_db.execute(
                with_row_lock(
                    select(EmployeeProfile).where(EmployeeProfile.user_id == owner_id),
                    tx_db,
                )
            ).scalar_one()
            req = tx_db.execute(
                with_row_lock(
                    select(LeaveRequest).where(LeaveRequest.id == leave_request_id),
                    tx_db,
                )
            ).scalar_one()

            if req.status not in EDITABLE_LEAVE_STATUSES:
                raise ConflictError(
                    f"Leave request in status {req.status} cannot be edited.",
                    error_code="INVALID_LEAVE_TRANSITION",
                )
            if req.version != payload.expected_version:
                raise ConflictError(
                    "Leave request version conflict; reload and retry.",
                    error_code="VERSION_CONFLICT",
                )

            new_type_id = (
                payload.leave_type_id
                if payload.leave_type_id is not None
                else req.leave_type_id
            )
            new_start = (
                payload.start_date if payload.start_date is not None else req.start_date
            )
            new_end = payload.end_date if payload.end_date is not None else req.end_date
            new_start_half = (
                payload.start_half_day
                if payload.start_half_day is not None
                else req.start_half_day
            )
            new_end_half = (
                payload.end_half_day
                if payload.end_half_day is not None
                else req.end_half_day
            )
            new_reason = (
                payload.reason if payload.reason is not None else req.reason_safe
            )

            leave_type = tx_db.execute(
                select(LeaveType).where(
                    LeaveType.id == new_type_id,
                    LeaveType.is_active.is_(True),
                )
            ).scalar_one_or_none()
            if leave_type is None:
                raise NotFoundError(
                    "Active leave type not found.",
                    error_code="LEAVE_TYPE_NOT_FOUND",
                )

            breakdown = self._compute_breakdown_in_tx(
                tx_db,
                profile=profile,
                leave_type=leave_type,
                start_date=new_start,
                end_date=new_end,
                start_half_day=new_start_half,
                end_half_day=new_end_half,
            )
            self._assert_no_overlap_in_tx(
                tx_db,
                employee_user_id=owner_id,
                start_date=new_start,
                end_date=new_end,
                exclude_request_id=req.id,
            )

            new_version = payload.expected_version + 1
            res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(LeaveRequest)
                    .where(
                        LeaveRequest.id == req.id,
                        LeaveRequest.version == payload.expected_version,
                    )
                    .values(
                        leave_type_id=leave_type.id,
                        accrual_year=new_start.year,
                        start_date=new_start,
                        end_date=new_end,
                        start_half_day=new_start_half,
                        end_half_day=new_end_half,
                        requested_days=breakdown.requested_days,
                        calendar_snapshot_json=breakdown.snapshot_json,
                        reason_safe=new_reason,
                        version=new_version,
                        updated_at=now,
                    )
                ),
            )
            if res.rowcount != 1:  # pragma: no cover
                raise ConflictError(
                    "Leave request was modified concurrently.",
                    error_code="VERSION_CONFLICT",
                )
            tx_db.expire(req)
            updated = tx_db.execute(
                select(LeaveRequest).where(LeaveRequest.id == req.id)
            ).scalar_one()

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="HR_LEAVE_REQUEST_UPDATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="leave_request",
                entity_id=str(updated.id),
                payload={
                    "request_number": updated.request_number,
                    "leave_type_code": leave_type.code,
                    "start_date": updated.start_date.isoformat(),
                    "end_date": updated.end_date.isoformat(),
                    "requested_days": str(updated.requested_days),
                    "old_version": payload.expected_version,
                    "new_version": updated.version,
                },
                ip_address=client_ip,
                created_at=now,
            )
            return _to_leave_read(updated)

        return run_locked_write_transaction(
            self._engine,
            _tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def submit_leave_request(
        self,
        *,
        actor: CurrentUser,
        leave_request_id: uuid.UUID,
        payload: LeaveRequestSubmitRequest,
        client_ip: str,
        idempotency_key: str | None = None,
        today_override: date | None = None,
    ) -> LeaveRequestRead:
        """Atomically validate overlap, reserve balance, open approval task, and notify."""
        assert_can_access_hr_domain(actor)
        clean_idem = validate_idempotency_key(idempotency_key)
        p_hash = hash_idempotency_payload(
            {
                "action": "SUBMIT_LEAVE_REQUEST",
                "leave_request_id": str(leave_request_id),
                "expected_version": payload.expected_version,
            }
        )

        def _tx(tx_db: Session) -> LeaveRequestRead:
            now = utc_now()
            owner_id = tx_db.execute(
                select(LeaveRequest.employee_user_id).where(
                    LeaveRequest.id == leave_request_id
                )
            ).scalar_one_or_none()
            if owner_id is None:
                if actor.role != Role.HR_OFFICER:
                    raise ForbiddenError(
                        "You do not have access to this leave request.",
                        error_code="SCOPE_FORBIDDEN",
                    )
                raise NotFoundError(
                    "Leave request not found.", error_code="LEAVE_REQUEST_NOT_FOUND"
                )
            assert_can_edit_leave_request(actor, employee_user_id=owner_id)

            # Canonical Lock Order: HR-1 (EmployeeProfile) -> HR-2 (LeaveRequest)
            profile = tx_db.execute(
                with_row_lock(
                    select(EmployeeProfile).where(EmployeeProfile.user_id == owner_id),
                    tx_db,
                )
            ).scalar_one()
            req = tx_db.execute(
                with_row_lock(
                    select(LeaveRequest).where(LeaveRequest.id == leave_request_id),
                    tx_db,
                )
            ).scalar_one()

            # Check idempotency BEFORE version check so safe retries succeed
            if clean_idem is not None:
                prior_evt = tx_db.execute(
                    select(LeaveApprovalEvent).where(
                        LeaveApprovalEvent.leave_request_id == req.id,
                        LeaveApprovalEvent.event_type
                        == LeaveApprovalEventType.SUBMITTED.value,
                        LeaveApprovalEvent.idempotency_key == clean_idem,
                    )
                ).scalar_one_or_none()
                if prior_evt is not None:
                    if prior_evt.actor_id != actor.id:
                        raise ForbiddenError(
                            "Idempotency key belongs to another user.",
                            error_code="SCOPE_FORBIDDEN",
                        )
                    if prior_evt.payload_hash != p_hash:
                        raise ConflictError(
                            "Idempotency-Key reused with different submit payload.",
                            error_code="IDEMPOTENCY_CONFLICT",
                        )
                    return _to_leave_read(req)

            if profile.employment_status == EmploymentStatus.TERMINATED.value:
                raise ValidationDomainError(
                    "Terminated employees cannot submit leave requests.",
                    error_code="EMPLOYEE_TERMINATED",
                )

            current_status = LeaveRequestStatus(req.status)
            if req.status not in EDITABLE_LEAVE_STATUSES:
                raise ConflictError(
                    f"Cannot submit leave request from status {req.status}.",
                    error_code="INVALID_LEAVE_TRANSITION",
                )
            if req.version != payload.expected_version:
                raise ConflictError(
                    "Leave request version conflict; reload and retry.",
                    error_code="VERSION_CONFLICT",
                )

            leave_type = tx_db.execute(
                select(LeaveType).where(
                    LeaveType.id == req.leave_type_id,
                    LeaveType.is_active.is_(True),
                )
            ).scalar_one_or_none()
            if leave_type is None:
                raise ValidationDomainError(
                    "Leave type is inactive or unavailable.",
                    error_code="INACTIVE_LEAVE_TYPE",
                )

            ref_today = today_override if today_override is not None else now.date()
            if (
                leave_type.min_notice_days > 0
                and (req.start_date - ref_today).days < leave_type.min_notice_days
            ):
                raise ValidationDomainError(
                    f"This leave type requires at least {leave_type.min_notice_days} "
                    "days advance notice.",
                    error_code="MIN_NOTICE_DAYS_NOT_MET",
                )

            # Re-verify working days & atomic date overlap under HR-1 lock
            breakdown = self._compute_breakdown_in_tx(
                tx_db,
                profile=profile,
                leave_type=leave_type,
                start_date=req.start_date,
                end_date=req.end_date,
                start_half_day=req.start_half_day,
                end_half_day=req.end_half_day,
            )
            self._assert_no_overlap_in_tx(
                tx_db,
                employee_user_id=owner_id,
                start_date=req.start_date,
                end_date=req.end_date,
                exclude_request_id=req.id,
            )

            employee_user = tx_db.execute(
                select(User).where(User.id == owner_id)
            ).scalar_one()
            target_status, approver_role, approver_user_id, task_dept_id = (
                self._resolve_first_approver_in_tx(
                    tx_db, profile=profile, employee_user=employee_user
                )
            )
            _assert_leave_transition(current_status, target_status)

            # Lock Step HR-3: Reserve pending_days atomically if leave type deducts balance
            reserved_balance: LeaveBalance | None = None
            if leave_type.deducts_from_balance:
                reserved_balance = self._lock_and_update_balance_in_tx(
                    tx_db,
                    employee_user_id=owner_id,
                    leave_type_id=leave_type.id,
                    accrual_year=req.accrual_year,
                    delta_pending=breakdown.requested_days,
                    delta_used=_ZERO,
                    require_available=breakdown.requested_days,
                    now=now,
                )

            new_version = payload.expected_version + 1
            res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(LeaveRequest)
                    .where(
                        LeaveRequest.id == req.id,
                        LeaveRequest.version == payload.expected_version,
                        LeaveRequest.status == current_status.value,
                    )
                    .values(
                        requested_days=breakdown.requested_days,
                        calendar_snapshot_json=breakdown.snapshot_json,
                        status=target_status.value,
                        current_approver_role=approver_role.value,
                        current_approver_user_id=approver_user_id,
                        submitted_at=now,
                        version=new_version,
                        updated_at=now,
                    )
                ),
            )
            if res.rowcount != 1:  # pragma: no cover
                raise ConflictError(
                    "Leave request was modified concurrently.",
                    error_code="VERSION_CONFLICT",
                )
            tx_db.expire(req)
            updated_req = tx_db.execute(
                select(LeaveRequest).where(LeaveRequest.id == req.id)
            ).scalar_one()

            # Lock Step 10: Open projected LEAVE_APPROVAL task BEFORE Audit Chain
            open_task = self._tasks.prepare_leave_approval_task_open_in_tx(
                tx_db,
                leave_request=updated_req,
                leave_type_code=leave_type.code,
                assigned_department_id=task_dept_id,
                assigned_role=approver_role,
                assigned_user_id=approver_user_id,
                now=now,
            )

            # Lock Step 11 (LAST): SHA-256 Audit Chain
            audit_entry = AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="HR_LEAVE_REQUEST_SUBMITTED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="leave_request",
                entity_id=str(updated_req.id),
                payload={
                    "request_number": updated_req.request_number,
                    "employee_user_id": str(updated_req.employee_user_id),
                    "department_id": str(updated_req.department_id),
                    "leave_type_code": leave_type.code,
                    "from_status": current_status.value,
                    "to_status": target_status.value,
                    "requested_days": str(updated_req.requested_days),
                    "approver_role": approver_role.value,
                    "new_version": new_version,
                },
                ip_address=client_ip,
                created_at=now,
            )

            if reserved_balance is not None:
                tx_db.add(
                    LeaveBalanceLedger(
                        balance_id=reserved_balance.id,
                        leave_request_id=updated_req.id,
                        entry_type=LeaveBalanceLedgerEntryType.RESERVE_PENDING.value,
                        delta_entitled=_ZERO,
                        delta_carryover=_ZERO,
                        delta_adjustment=_ZERO,
                        delta_pending=updated_req.requested_days,
                        delta_used=_ZERO,
                        actor_id=actor.id,
                        actor_role=actor.role.value,
                        audit_log_id=audit_entry.id,
                        idempotency_key=clean_idem,
                        payload_hash=p_hash if clean_idem is not None else None,
                        reason_safe=f"Reserved pending days for {updated_req.request_number}.",
                        created_at=now,
                    )
                )

            leave_evt = LeaveApprovalEvent(
                leave_request_id=updated_req.id,
                event_type=LeaveApprovalEventType.SUBMITTED.value,
                from_status=current_status.value,
                to_status=target_status.value,
                actor_id=actor.id,
                actor_role=actor.role.value,
                audit_log_id=audit_entry.id,
                idempotency_key=clean_idem,
                payload_hash=p_hash if clean_idem is not None else None,
                comment_safe=None,
                metadata_json=canonical_json(
                    {
                        "approver_role": approver_role.value,
                        "approver_user_id": (
                            str(approver_user_id) if approver_user_id else None
                        ),
                        "requested_days": str(updated_req.requested_days),
                        "task_id": str(open_task.id),
                    }
                ),
                created_at=now,
            )
            tx_db.add(leave_evt)
            tx_db.flush()

            task_evt = self._tasks.record_leave_task_open_event_in_tx(
                tx_db,
                task=open_task,
                actor=actor,
                audit_log_id=audit_entry.id,
                leave_event_id=leave_evt.id,
                leave_request_id=updated_req.id,
                now=now,
            )
            self._notifications.notify_leave_approvers_in_tx(
                tx_db,
                leave_request=updated_req,
                task=open_task,
                task_event=task_evt,
                leave_event_id=leave_evt.id,
                now=now,
            )
            tx_db.flush()
            return _to_leave_read(updated_req)

        return run_locked_write_transaction(
            self._engine,
            _tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def decide_leave_request(
        self,
        *,
        actor: CurrentUser,
        leave_request_id: uuid.UUID,
        payload: LeaveRequestDecisionRequest,
        client_ip: str,
        idempotency_key: str | None = None,
    ) -> LeaveRequestRead:
        """Apply manager or hr_officer decision with SoD, balance update, and task sync."""
        assert_can_access_hr_domain(actor)
        clean_idem = validate_idempotency_key(idempotency_key)
        p_hash = hash_idempotency_payload(
            {
                "action": "DECIDE_LEAVE_REQUEST",
                "leave_request_id": str(leave_request_id),
                "decision": payload.decision.value,
                "expected_version": payload.expected_version,
                "comment": payload.comment,
            }
        )

        def _tx(tx_db: Session) -> LeaveRequestRead:
            now = utc_now()
            owner_id = tx_db.execute(
                select(LeaveRequest.employee_user_id).where(
                    LeaveRequest.id == leave_request_id
                )
            ).scalar_one_or_none()
            if owner_id is None:
                if actor.role != Role.HR_OFFICER:
                    raise ForbiddenError(
                        "You do not have access to this leave request.",
                        error_code="SCOPE_FORBIDDEN",
                    )
                raise NotFoundError(
                    "Leave request not found.", error_code="LEAVE_REQUEST_NOT_FOUND"
                )

            # Canonical Lock Order: HR-1 (EmployeeProfile) -> HR-2 (LeaveRequest)
            tx_db.execute(
                with_row_lock(
                    select(EmployeeProfile.id).where(EmployeeProfile.user_id == owner_id),
                    tx_db,
                )
            ).scalar_one_or_none()
            req = tx_db.execute(
                with_row_lock(
                    select(LeaveRequest).where(LeaveRequest.id == leave_request_id),
                    tx_db,
                )
            ).scalar_one()

            # Check idempotency BEFORE version/state checks for safe retries
            if clean_idem is not None:
                prior_evt = tx_db.execute(
                    select(LeaveApprovalEvent).where(
                        LeaveApprovalEvent.leave_request_id == req.id,
                        LeaveApprovalEvent.event_type.in_(_DECISION_EVENT_TYPES),
                        LeaveApprovalEvent.idempotency_key == clean_idem,
                    )
                ).scalar_one_or_none()
                if prior_evt is not None:
                    if prior_evt.actor_id != actor.id:
                        raise ForbiddenError(
                            "Idempotency key belongs to another user.",
                            error_code="SCOPE_FORBIDDEN",
                        )
                    if prior_evt.payload_hash != p_hash:
                        raise ConflictError(
                            "Idempotency-Key reused with different decision payload.",
                            error_code="IDEMPOTENCY_CONFLICT",
                        )
                    return _to_leave_read(req)

            prior_approvers = set(
                tx_db.execute(
                    select(LeaveApprovalEvent.actor_id).where(
                        LeaveApprovalEvent.leave_request_id == req.id,
                        LeaveApprovalEvent.event_type
                        == LeaveApprovalEventType.MANAGER_APPROVED.value,
                    )
                )
                .scalars()
                .all()
            )
            authorize_leave_decision(
                actor,
                employee_user_id=req.employee_user_id,
                target_department_id=req.department_id,
                current_approver_role=req.current_approver_role,
                current_approver_user_id=req.current_approver_user_id,
                prior_approver_ids=prior_approvers,
            )

            current_status = LeaveRequestStatus(req.status)
            if req.status not in PENDING_LEAVE_STATUSES:
                raise ConflictError(
                    f"Cannot decide leave request in status {req.status}.",
                    error_code="INVALID_LEAVE_TRANSITION",
                )
            if req.version != payload.expected_version:
                raise ConflictError(
                    "Leave request version conflict; reload and retry.",
                    error_code="VERSION_CONFLICT",
                )

            leave_type = tx_db.execute(
                select(LeaveType).where(LeaveType.id == req.leave_type_id)
            ).scalar_one()

            next_approver_role: Role | None = None
            next_hr_dept_id: uuid.UUID | None = None
            finalized_at: datetime | None = None
            ledger_entry_type: LeaveBalanceLedgerEntryType | None = None
            delta_pending = _ZERO
            delta_used = _ZERO

            if payload.decision == LeaveDecisionAction.APPROVE:
                if (
                    current_status == LeaveRequestStatus.PENDING_MANAGER
                    and leave_type.requires_second_approval
                ):
                    target_status = LeaveRequestStatus.PENDING_HR
                    next_approver_role = Role.HR_OFFICER
                    next_hr_dept_id = self._resolve_hr_pool_department_in_tx(
                        tx_db,
                        excluded_user_ids={req.employee_user_id, actor.id} | prior_approvers,
                    )
                    leave_event_type = LeaveApprovalEventType.MANAGER_APPROVED
                    task_resolution = TaskResolutionCode.APPROVED
                    audit_event_type = "HR_LEAVE_MANAGER_APPROVED"
                    notif_type: str | None = None
                else:
                    target_status = LeaveRequestStatus.APPROVED
                    finalized_at = now
                    leave_event_type = (
                        LeaveApprovalEventType.HR_APPROVED
                        if current_status == LeaveRequestStatus.PENDING_HR
                        else LeaveApprovalEventType.MANAGER_APPROVED
                    )
                    task_resolution = TaskResolutionCode.APPROVED
                    audit_event_type = "HR_LEAVE_REQUEST_APPROVED"
                    notif_type = "LEAVE_APPROVED"
                    if leave_type.deducts_from_balance:
                        ledger_entry_type = LeaveBalanceLedgerEntryType.COMMIT_USED
                        delta_pending = -req.requested_days
                        delta_used = req.requested_days
            elif payload.decision == LeaveDecisionAction.REJECT:
                target_status = LeaveRequestStatus.REJECTED
                finalized_at = now
                leave_event_type = LeaveApprovalEventType.REJECTED
                task_resolution = TaskResolutionCode.REJECTED
                audit_event_type = "HR_LEAVE_REQUEST_REJECTED"
                notif_type = "LEAVE_REJECTED"
                if leave_type.deducts_from_balance:
                    ledger_entry_type = LeaveBalanceLedgerEntryType.RELEASE_PENDING
                    delta_pending = -req.requested_days
            else:
                target_status = LeaveRequestStatus.NEEDS_REVISION
                leave_event_type = LeaveApprovalEventType.REVISION_REQUESTED
                task_resolution = TaskResolutionCode.REVISION_REQUESTED
                audit_event_type = "HR_LEAVE_REVISION_REQUESTED"
                notif_type = "LEAVE_REVISION_REQUESTED"
                if leave_type.deducts_from_balance:
                    ledger_entry_type = LeaveBalanceLedgerEntryType.RELEASE_PENDING
                    delta_pending = -req.requested_days

            _assert_leave_transition(current_status, target_status)

            # Lock Step HR-3: Update LeaveBalance when committing or releasing pending days
            updated_balance: LeaveBalance | None = None
            if ledger_entry_type is not None:
                updated_balance = self._lock_and_update_balance_in_tx(
                    tx_db,
                    employee_user_id=req.employee_user_id,
                    leave_type_id=req.leave_type_id,
                    accrual_year=req.accrual_year,
                    delta_pending=delta_pending,
                    delta_used=delta_used,
                    require_available=None,
                    now=now,
                )

            new_version = payload.expected_version + 1
            res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(LeaveRequest)
                    .where(
                        LeaveRequest.id == req.id,
                        LeaveRequest.version == payload.expected_version,
                        LeaveRequest.status == current_status.value,
                    )
                    .values(
                        status=target_status.value,
                        current_approver_role=(
                            next_approver_role.value
                            if next_approver_role is not None
                            else None
                        ),
                        current_approver_user_id=None,
                        finalized_at=finalized_at,
                        version=new_version,
                        updated_at=now,
                    )
                ),
            )
            if res.rowcount != 1:  # pragma: no cover
                raise ConflictError(
                    "Leave request was modified concurrently.",
                    error_code="VERSION_CONFLICT",
                )
            tx_db.expire(req)
            updated_req = tx_db.execute(
                select(LeaveRequest).where(LeaveRequest.id == req.id)
            ).scalar_one()

            # Lock Step 10: Close current LEAVE_APPROVAL task (+ open HR task if 2-step)
            closed_task, closed_prev_status = (
                self._tasks.prepare_leave_approval_task_close_in_tx(
                    tx_db,
                    leave_request_id=updated_req.id,
                    actor_id=actor.id,
                    target_status=TaskStatus.COMPLETED,
                    resolution_code=task_resolution,
                    now=now,
                )
            )
            next_open_task: OperationalTask | None = None
            if (
                target_status == LeaveRequestStatus.PENDING_HR
                and next_hr_dept_id is not None
            ):
                next_open_task = self._tasks.prepare_leave_approval_task_open_in_tx(
                    tx_db,
                    leave_request=updated_req,
                    leave_type_code=leave_type.code,
                    assigned_department_id=next_hr_dept_id,
                    assigned_role=Role.HR_OFFICER,
                    assigned_user_id=None,
                    now=now,
                )

            # Lock Step 11 (LAST): SHA-256 Audit Chain
            audit_entry = AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type=audit_event_type,
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="leave_request",
                entity_id=str(updated_req.id),
                payload={
                    "request_number": updated_req.request_number,
                    "employee_user_id": str(updated_req.employee_user_id),
                    "department_id": str(updated_req.department_id),
                    "leave_type_code": leave_type.code,
                    "decision": payload.decision.value,
                    "from_status": current_status.value,
                    "to_status": target_status.value,
                    "requested_days": str(updated_req.requested_days),
                    "new_version": new_version,
                },
                ip_address=client_ip,
                created_at=now,
            )

            if updated_balance is not None and ledger_entry_type is not None:
                tx_db.add(
                    LeaveBalanceLedger(
                        balance_id=updated_balance.id,
                        leave_request_id=updated_req.id,
                        entry_type=ledger_entry_type.value,
                        delta_entitled=_ZERO,
                        delta_carryover=_ZERO,
                        delta_adjustment=_ZERO,
                        delta_pending=delta_pending,
                        delta_used=delta_used,
                        actor_id=actor.id,
                        actor_role=actor.role.value,
                        audit_log_id=audit_entry.id,
                        idempotency_key=clean_idem,
                        payload_hash=p_hash if clean_idem is not None else None,
                        reason_safe=(
                            f"Leave {updated_req.request_number}: "
                            f"{ledger_entry_type.value}."
                        ),
                        created_at=now,
                    )
                )

            leave_evt = LeaveApprovalEvent(
                leave_request_id=updated_req.id,
                event_type=leave_event_type.value,
                from_status=current_status.value,
                to_status=target_status.value,
                actor_id=actor.id,
                actor_role=actor.role.value,
                audit_log_id=audit_entry.id,
                idempotency_key=clean_idem,
                payload_hash=p_hash if clean_idem is not None else None,
                comment_safe=payload.comment,
                metadata_json=canonical_json(
                    {
                        "decision": payload.decision.value,
                        "closed_task_id": str(closed_task.id),
                        "next_task_id": (
                            str(next_open_task.id) if next_open_task is not None else None
                        ),
                    }
                ),
                created_at=now,
            )
            tx_db.add(leave_evt)
            tx_db.flush()

            close_task_evt = self._tasks.record_leave_task_close_event_in_tx(
                tx_db,
                task=closed_task,
                from_status=closed_prev_status,
                actor=actor,
                audit_log_id=audit_entry.id,
                leave_event_id=leave_evt.id,
                resolution_code=task_resolution,
                now=now,
            )

            if next_open_task is not None:
                open_task_evt = self._tasks.record_leave_task_open_event_in_tx(
                    tx_db,
                    task=next_open_task,
                    actor=actor,
                    audit_log_id=audit_entry.id,
                    leave_event_id=leave_evt.id,
                    leave_request_id=updated_req.id,
                    now=now,
                )
                self._notifications.notify_leave_approvers_in_tx(
                    tx_db,
                    leave_request=updated_req,
                    task=next_open_task,
                    task_event=open_task_evt,
                    leave_event_id=leave_evt.id,
                    excluded_actor_ids=prior_approvers | {actor.id},
                    now=now,
                )
            elif notif_type is not None:
                self._notifications.notify_leave_participants_in_tx(
                    tx_db,
                    recipient_user_ids=(updated_req.employee_user_id,),
                    task_id=closed_task.id,
                    task_event_id=close_task_evt.id,
                    leave_event_id=leave_evt.id,
                    notification_type=notif_type,
                    title=(
                        f"Leave request {target_status.value.lower()}: "
                        f"{updated_req.request_number}"
                    ),
                    body_safe=(
                        f"Your leave request {updated_req.request_number} "
                        f"({updated_req.start_date.isoformat()} to "
                        f"{updated_req.end_date.isoformat()}) is now {target_status.value}."
                    ),
                    now=now,
                    exclude_actor_id=actor.id,
                )

            tx_db.flush()
            return _to_leave_read(updated_req)

        return run_locked_write_transaction(
            self._engine,
            _tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def cancel_leave_request(
        self,
        *,
        actor: CurrentUser,
        leave_request_id: uuid.UUID,
        payload: LeaveRequestCancelRequest,
        client_ip: str,
        idempotency_key: str | None = None,
        today_override: date | None = None,
    ) -> LeaveCancelResultRead:
        """Cancel DRAFT, pending, or APPROVED leave with balance release/refund and task sync.

        Rules enforced:
        - DRAFT / NEEDS_REVISION: owner or hr_officer; no balance movement, no task.
        - PENDING_MANAGER / PENDING_HR: owner or hr_officer; releases pending_days + cancels task.
        - APPROVED before start_date: owner or hr_officer; refunds used_days (REFUND_USED).
        - APPROVED on/after start_date: hr_officer ONLY with verified reason; NO automatic
          refund (HR performs explicit audited adjustment if partial/full refund applies).
        """
        assert_can_access_hr_domain(actor)
        clean_idem = validate_idempotency_key(idempotency_key)
        p_hash = hash_idempotency_payload(
            {
                "action": "CANCEL_LEAVE_REQUEST",
                "leave_request_id": str(leave_request_id),
                "expected_version": payload.expected_version,
                "reason": payload.reason,
            }
        )

        def _tx(tx_db: Session) -> LeaveCancelResultRead:
            now = utc_now()
            owner_id = tx_db.execute(
                select(LeaveRequest.employee_user_id).where(
                    LeaveRequest.id == leave_request_id
                )
            ).scalar_one_or_none()
            if owner_id is None:
                if actor.role != Role.HR_OFFICER:
                    raise ForbiddenError(
                        "You do not have access to this leave request.",
                        error_code="SCOPE_FORBIDDEN",
                    )
                raise NotFoundError(
                    "Leave request not found.", error_code="LEAVE_REQUEST_NOT_FOUND"
                )

            # Canonical Lock Order: HR-1 (EmployeeProfile) -> HR-2 (LeaveRequest)
            tx_db.execute(
                with_row_lock(
                    select(EmployeeProfile.id).where(EmployeeProfile.user_id == owner_id),
                    tx_db,
                )
            ).scalar_one_or_none()
            req = tx_db.execute(
                with_row_lock(
                    select(LeaveRequest).where(LeaveRequest.id == leave_request_id),
                    tx_db,
                )
            ).scalar_one()

            # Check idempotency BEFORE version/state checks for safe retries
            if clean_idem is not None:
                prior_evt = tx_db.execute(
                    select(LeaveApprovalEvent).where(
                        LeaveApprovalEvent.leave_request_id == req.id,
                        LeaveApprovalEvent.event_type
                        == LeaveApprovalEventType.CANCELLED.value,
                        LeaveApprovalEvent.idempotency_key == clean_idem,
                    )
                ).scalar_one_or_none()
                if prior_evt is not None:
                    if prior_evt.actor_id != actor.id:
                        raise ForbiddenError(
                            "Idempotency key belongs to another user.",
                            error_code="SCOPE_FORBIDDEN",
                        )
                    if prior_evt.payload_hash != p_hash:
                        raise ConflictError(
                            "Idempotency-Key reused with different cancel payload.",
                            error_code="IDEMPOTENCY_CONFLICT",
                        )
                    meta = cast(dict[str, Any], json.loads(prior_evt.metadata_json))
                    return LeaveCancelResultRead(
                        leave_request=_to_leave_read(req),
                        balance_released_days=Decimal(
                            str(meta.get("balance_released_days", "0.00"))
                        ),
                        balance_refunded_days=Decimal(
                            str(meta.get("balance_refunded_days", "0.00"))
                        ),
                        balance_refunded=bool(meta.get("balance_refunded", False)),
                    )

            ref_today = today_override if today_override is not None else now.date()
            has_started = ref_today >= req.start_date
            assert_can_cancel_leave_request(
                actor,
                employee_user_id=req.employee_user_id,
                status=req.status,
                has_started=has_started,
            )

            current_status = LeaveRequestStatus(req.status)
            _assert_leave_transition(current_status, LeaveRequestStatus.CANCELLED)

            if req.version != payload.expected_version:
                raise ConflictError(
                    "Leave request version conflict; reload and retry.",
                    error_code="VERSION_CONFLICT",
                )

            leave_type = tx_db.execute(
                select(LeaveType).where(LeaveType.id == req.leave_type_id)
            ).scalar_one()

            balance_released = _ZERO
            balance_refunded_days = _ZERO
            balance_refunded = False
            ledger_entry_type: LeaveBalanceLedgerEntryType | None = None
            delta_pending = _ZERO
            delta_used = _ZERO

            if req.status in PENDING_LEAVE_STATUSES and leave_type.deducts_from_balance:
                balance_released = req.requested_days
                delta_pending = -req.requested_days
                ledger_entry_type = LeaveBalanceLedgerEntryType.RELEASE_PENDING
            elif (
                current_status == LeaveRequestStatus.APPROVED
                and not has_started
                and leave_type.deducts_from_balance
            ):
                balance_refunded_days = req.requested_days
                balance_refunded = True
                delta_used = -req.requested_days
                ledger_entry_type = LeaveBalanceLedgerEntryType.REFUND_USED

            # Lock Step HR-3: Update balance if releasing pending or refunding pre-start used
            updated_balance: LeaveBalance | None = None
            if ledger_entry_type is not None:
                updated_balance = self._lock_and_update_balance_in_tx(
                    tx_db,
                    employee_user_id=req.employee_user_id,
                    leave_type_id=req.leave_type_id,
                    accrual_year=req.accrual_year,
                    delta_pending=delta_pending,
                    delta_used=delta_used,
                    require_available=None,
                    now=now,
                )

            new_version = payload.expected_version + 1
            res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(LeaveRequest)
                    .where(
                        LeaveRequest.id == req.id,
                        LeaveRequest.version == payload.expected_version,
                        LeaveRequest.status == current_status.value,
                    )
                    .values(
                        status=LeaveRequestStatus.CANCELLED.value,
                        current_approver_role=None,
                        current_approver_user_id=None,
                        finalized_at=now,
                        version=new_version,
                        updated_at=now,
                    )
                ),
            )
            if res.rowcount != 1:  # pragma: no cover
                raise ConflictError(
                    "Leave request was modified concurrently.",
                    error_code="VERSION_CONFLICT",
                )
            tx_db.expire(req)
            updated_req = tx_db.execute(
                select(LeaveRequest).where(LeaveRequest.id == req.id)
            ).scalar_one()

            # Lock Step 10: Cancel active LEAVE_APPROVAL task if cancelling from PENDING_*
            closed_task: OperationalTask | None = None
            closed_prev_status: str | None = None
            if current_status.value in PENDING_LEAVE_STATUSES:
                closed_task, closed_prev_status = (
                    self._tasks.prepare_leave_approval_task_close_in_tx(
                        tx_db,
                        leave_request_id=updated_req.id,
                        actor_id=actor.id,
                        target_status=TaskStatus.CANCELLED,
                        resolution_code=TaskResolutionCode.CANCELLED_BY_REQUESTER,
                        now=now,
                    )
                )

            # Lock Step 11 (LAST): SHA-256 Audit Chain
            audit_entry = AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="HR_LEAVE_REQUEST_CANCELLED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="leave_request",
                entity_id=str(updated_req.id),
                payload={
                    "request_number": updated_req.request_number,
                    "employee_user_id": str(updated_req.employee_user_id),
                    "department_id": str(updated_req.department_id),
                    "from_status": current_status.value,
                    "to_status": LeaveRequestStatus.CANCELLED.value,
                    "has_started": has_started,
                    "balance_released_days": str(balance_released),
                    "balance_refunded_days": str(balance_refunded_days),
                    "balance_refunded": balance_refunded,
                    "new_version": new_version,
                },
                ip_address=client_ip,
                created_at=now,
            )

            if updated_balance is not None and ledger_entry_type is not None:
                tx_db.add(
                    LeaveBalanceLedger(
                        balance_id=updated_balance.id,
                        leave_request_id=updated_req.id,
                        entry_type=ledger_entry_type.value,
                        delta_entitled=_ZERO,
                        delta_carryover=_ZERO,
                        delta_adjustment=_ZERO,
                        delta_pending=delta_pending,
                        delta_used=delta_used,
                        actor_id=actor.id,
                        actor_role=actor.role.value,
                        audit_log_id=audit_entry.id,
                        idempotency_key=clean_idem,
                        payload_hash=p_hash if clean_idem is not None else None,
                        reason_safe=(
                            f"Leave {updated_req.request_number} cancelled: "
                            f"{ledger_entry_type.value}."
                        ),
                        created_at=now,
                    )
                )

            leave_evt = LeaveApprovalEvent(
                leave_request_id=updated_req.id,
                event_type=LeaveApprovalEventType.CANCELLED.value,
                from_status=current_status.value,
                to_status=LeaveRequestStatus.CANCELLED.value,
                actor_id=actor.id,
                actor_role=actor.role.value,
                audit_log_id=audit_entry.id,
                idempotency_key=clean_idem,
                payload_hash=p_hash if clean_idem is not None else None,
                comment_safe=payload.reason,
                metadata_json=canonical_json(
                    {
                        "has_started": has_started,
                        "balance_released_days": str(balance_released),
                        "balance_refunded_days": str(balance_refunded_days),
                        "balance_refunded": balance_refunded,
                    }
                ),
                created_at=now,
            )
            tx_db.add(leave_evt)
            tx_db.flush()

            if closed_task is not None and closed_prev_status is not None:
                close_task_evt = self._tasks.record_leave_task_close_event_in_tx(
                    tx_db,
                    task=closed_task,
                    from_status=closed_prev_status,
                    actor=actor,
                    audit_log_id=audit_entry.id,
                    leave_event_id=leave_evt.id,
                    resolution_code=TaskResolutionCode.CANCELLED_BY_REQUESTER,
                    now=now,
                )
                if actor.id != updated_req.employee_user_id:
                    self._notifications.notify_leave_participants_in_tx(
                        tx_db,
                        recipient_user_ids=(updated_req.employee_user_id,),
                        task_id=closed_task.id,
                        task_event_id=close_task_evt.id,
                        leave_event_id=leave_evt.id,
                        notification_type="LEAVE_CANCELLED",
                        title=f"Leave request cancelled: {updated_req.request_number}",
                        body_safe=(
                            f"Leave request {updated_req.request_number} was cancelled by HR."
                        ),
                        now=now,
                        exclude_actor_id=actor.id,
                    )
            elif (
                current_status == LeaveRequestStatus.APPROVED
                and actor.id != updated_req.employee_user_id
            ):
                # Anchor notification to the latest closed LEAVE_APPROVAL task event
                last_pair = tx_db.execute(
                    select(OperationalTask.id, OperationalTaskEvent.id)
                    .join(
                        OperationalTaskEvent,
                        OperationalTaskEvent.task_id == OperationalTask.id,
                    )
                    .where(
                        OperationalTask.leave_request_id == updated_req.id,
                        OperationalTask.task_type == TaskType.LEAVE_APPROVAL.value,
                    )
                    .order_by(OperationalTaskEvent.created_at.desc())
                    .limit(1)
                ).first()
                if last_pair is not None:
                    self._notifications.notify_leave_participants_in_tx(
                        tx_db,
                        recipient_user_ids=(updated_req.employee_user_id,),
                        task_id=last_pair[0],
                        task_event_id=last_pair[1],
                        leave_event_id=leave_evt.id,
                        notification_type="LEAVE_APPROVED_CANCELLED",
                        title=f"Approved leave cancelled: {updated_req.request_number}",
                        body_safe=(
                            f"Approved leave request {updated_req.request_number} was "
                            "cancelled by HR."
                        ),
                        now=now,
                        exclude_actor_id=actor.id,
                    )

            tx_db.flush()
            return LeaveCancelResultRead(
                leave_request=_to_leave_read(updated_req),
                balance_released_days=balance_released,
                balance_refunded_days=balance_refunded_days,
                balance_refunded=balance_refunded,
            )

        return run_locked_write_transaction(
            self._engine,
            _tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    # ------------------------------------------------------------------
    # Read Operations (Strict RBAC, Anti-IDOR, Department & SoD Scope)
    # ------------------------------------------------------------------

    def get_leave_request(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        leave_request_id: uuid.UUID,
    ) -> LeaveRequestRead:
        """Read one leave request under strict fail-closed RBAC and anti-enumeration."""
        assert_can_access_hr_domain(actor)
        row = db.execute(
            select(LeaveRequest, EmployeeProfile.manager_user_id)
            .outerjoin(
                EmployeeProfile, EmployeeProfile.user_id == LeaveRequest.employee_user_id
            )
            .where(LeaveRequest.id == leave_request_id)
        ).one_or_none()
        if row is None:
            if actor.role != Role.HR_OFFICER:
                raise ForbiddenError(
                    "You do not have access to this leave request.",
                    error_code="SCOPE_FORBIDDEN",
                )
            raise NotFoundError(
                "Leave request not found.", error_code="LEAVE_REQUEST_NOT_FOUND"
            )

        req, manager_user_id = row
        assert_can_read_leave_request(
            actor,
            employee_user_id=req.employee_user_id,
            department_id=req.department_id,
            manager_user_id=manager_user_id,
            current_approver_user_id=req.current_approver_user_id,
        )
        return _to_leave_read(req)

    def list_leave_approval_events(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        leave_request_id: uuid.UUID,
    ) -> list[LeaveApprovalEventRead]:
        """List append-only approval timeline events for a leave request actor may read."""
        self.get_leave_request(db, actor=actor, leave_request_id=leave_request_id)
        events = (
            db.execute(
                select(LeaveApprovalEvent)
                .where(LeaveApprovalEvent.leave_request_id == leave_request_id)
                .order_by(LeaveApprovalEvent.created_at.asc())
            )
            .scalars()
            .all()
        )
        return [_to_leave_event_read(ev) for ev in events]

    def list_leave_requests(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        mine_only: bool = False,
        employee_user_id: uuid.UUID | None = None,
        department_id: uuid.UUID | None = None,
        status: LeaveRequestStatus | None = None,
        leave_type_id: uuid.UUID | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[LeaveRequestRead]:
        """List leave requests strictly bounded by caller's server-enforced HR scope."""
        if limit < 1 or limit > _MAX_LIST_LIMIT:
            raise ValidationDomainError(
                f"limit must be between 1 and {_MAX_LIST_LIMIT}.",
                error_code="INVALID_PAGINATION",
            )
        if offset < 0:
            raise ValidationDomainError(
                "offset must be >= 0.",
                error_code="INVALID_PAGINATION",
            )

        if mine_only:
            assert_can_access_hr_domain(actor)
            stmt = (
                select(LeaveRequest)
                .where(LeaveRequest.employee_user_id == actor.id)
                .order_by(LeaveRequest.created_at.desc())
            )
        else:
            scope = resolve_employee_profile_list_scope(
                actor,
                requested_department_id=department_id,
                requested_manager_user_id=None,
            )
            if (
                scope.only_user_id is not None
                and employee_user_id is not None
                and employee_user_id != scope.only_user_id
            ):
                raise ForbiddenError(
                    "You can only list your own leave requests.",
                    error_code="SCOPE_FORBIDDEN",
                )

            if actor.role == Role.DEPARTMENT_MANAGER and employee_user_id is not None:
                target_row = db.execute(
                    select(User, EmployeeProfile.manager_user_id)
                    .outerjoin(EmployeeProfile, EmployeeProfile.user_id == User.id)
                    .where(User.id == employee_user_id)
                ).one_or_none()
                if target_row is None:
                    raise ForbiddenError(
                        "You do not have access to this employee's leave requests.",
                        error_code="SCOPE_FORBIDDEN",
                    )
                t_user, t_mgr = target_row
                assert_can_read_leave_request(
                    actor,
                    employee_user_id=t_user.id,
                    department_id=t_user.department_id,
                    manager_user_id=t_mgr,
                    current_approver_user_id=None,
                )

            stmt = (
                select(LeaveRequest)
                .outerjoin(
                    EmployeeProfile,
                    EmployeeProfile.user_id == LeaveRequest.employee_user_id,
                )
                .order_by(LeaveRequest.created_at.desc())
            )
            if scope.only_user_id is not None:
                stmt = stmt.where(LeaveRequest.employee_user_id == scope.only_user_id)
            elif scope.include_direct_reports_of is not None:
                stmt = stmt.where(
                    or_(
                        LeaveRequest.department_id == scope.department_id,
                        EmployeeProfile.manager_user_id
                        == scope.include_direct_reports_of,
                        LeaveRequest.current_approver_user_id == actor.id,
                        LeaveRequest.employee_user_id == actor.id,
                    )
                )
            elif scope.department_id is not None:
                stmt = stmt.where(LeaveRequest.department_id == scope.department_id)

            if employee_user_id is not None:
                stmt = stmt.where(LeaveRequest.employee_user_id == employee_user_id)

        if status is not None:
            stmt = stmt.where(LeaveRequest.status == status.value)
        if leave_type_id is not None:
            stmt = stmt.where(LeaveRequest.leave_type_id == leave_type_id)
        if from_date is not None:
            stmt = stmt.where(LeaveRequest.end_date >= from_date)
        if to_date is not None:
            stmt = stmt.where(LeaveRequest.start_date <= to_date)

        rows = db.execute(stmt.offset(offset).limit(limit)).scalars().all()
        return [_to_leave_read(r) for r in rows]

    def list_pending_leave_approvals(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        limit: int = 50,
        offset: int = 0,
    ) -> list[LeaveRequestRead]:
        """List SoD-filtered pending leave requests awaiting the caller's approval."""
        assert_can_list_pending_leave_approvals(actor)
        if limit < 1 or limit > _MAX_LIST_LIMIT:
            raise ValidationDomainError(
                f"limit must be between 1 and {_MAX_LIST_LIMIT}.",
                error_code="INVALID_PAGINATION",
            )
        if offset < 0:
            raise ValidationDomainError(
                "offset must be >= 0.",
                error_code="INVALID_PAGINATION",
            )

        prior_approved_ids = select(LeaveApprovalEvent.leave_request_id).where(
            LeaveApprovalEvent.actor_id == actor.id,
            LeaveApprovalEvent.event_type
            == LeaveApprovalEventType.MANAGER_APPROVED.value,
        )

        stmt = select(LeaveRequest).where(
            LeaveRequest.employee_user_id != actor.id,
            ~LeaveRequest.id.in_(prior_approved_ids),
        )
        if actor.role == Role.DEPARTMENT_MANAGER:
            stmt = stmt.where(
                LeaveRequest.status == LeaveRequestStatus.PENDING_MANAGER.value,
                LeaveRequest.current_approver_role == Role.DEPARTMENT_MANAGER.value,
                or_(
                    LeaveRequest.current_approver_user_id == actor.id,
                    and_(
                        LeaveRequest.current_approver_user_id.is_(None),
                        LeaveRequest.department_id == actor.department_id,
                    ),
                ),
            )
        else:
            stmt = stmt.where(
                LeaveRequest.status == LeaveRequestStatus.PENDING_HR.value,
                LeaveRequest.current_approver_role == Role.HR_OFFICER.value,
            )

        rows = (
            db.execute(
                stmt.order_by(LeaveRequest.submitted_at.asc())
                .offset(offset)
                .limit(limit)
            )
            .scalars()
            .all()
        )
        return [_to_leave_read(r) for r in rows]
