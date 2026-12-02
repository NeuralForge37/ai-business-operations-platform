"""Work calendar, public holiday, leave type, versioned leave policy, and balance service.

Integrates the pure deterministic `leave_calculator` engine at the service layer with
fail-closed RBAC, optimistic locking, append-only ledger entries, and SHA-256 audit logging.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import CursorResult, Engine, or_, select, update
from sqlalchemy.orm import Session

from app.core.authorization import (
    CurrentUser,
    assert_can_access_hr_domain,
    assert_can_manage_hr_records,
    assert_can_read_employee_profile,
    assert_can_read_hr_catalog,
    assert_can_read_leave_balance,
    assert_can_read_leave_balance_ledger,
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
    AccrualMode,
    EmployeeProfile,
    EmploymentStatus,
    LeaveBalance,
    LeaveBalanceLedger,
    LeaveBalanceLedgerEntryType,
    LeavePolicy,
    LeaveType,
    PublicHoliday,
    WorkCalendarConfig,
)
from app.models.user import Role, User
from app.schemas.hr import (
    LeaveAccrualRunRequest,
    LeaveBalanceAdjustRequest,
    LeaveBalanceLedgerRead,
    LeaveBalanceRead,
    LeaveEntitlementPreviewRead,
    LeavePolicyCreateRequest,
    LeavePolicyNewVersionRequest,
    LeavePolicyRead,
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
from app.services.audit_service import (
    AuditService,
    hash_idempotency_payload,
    validate_idempotency_key,
)
from app.services.leave_calculator import (
    HolidaySpec,
    LeavePolicyRuleSpec,
    WorkCalendarSpec,
    calculate_leave_entitlement,
    calculate_working_days,
    compute_available_leave_days,
    parse_weekend_days_json,
)

_ZERO = Decimal("0.00")
_MAX_LIST_LIMIT = 200


def _date_ranges_overlap(
    a_start: date,
    a_end: date | None,
    b_start: date,
    b_end: date | None,
) -> bool:
    """Return True if inclusive date intervals [a_start, a_end] and [b_start, b_end] overlap."""
    if a_end is not None and a_end < b_start:
        return False
    return not (b_end is not None and b_end < a_start)


def _tenure_ranges_overlap(
    a_min: int,
    a_max: int | None,
    b_min: int,
    b_max: int | None,
) -> bool:
    """Return True if half-open tenure bands [a_min, a_max) and [b_min, b_max) overlap."""
    if a_max is not None and a_max <= b_min:
        return False
    return not (b_max is not None and b_max <= a_min)


def _policy_to_spec(policy: LeavePolicy) -> LeavePolicyRuleSpec:
    return LeavePolicyRuleSpec(
        policy_code=policy.policy_code,
        version=policy.version,
        min_tenure_months=policy.min_tenure_months,
        max_tenure_months=policy.max_tenure_months,
        annual_entitlement_days=policy.annual_entitlement_days,
        carryover_cap_days=policy.carryover_cap_days,
        accrual_mode=AccrualMode(policy.accrual_mode),
        effective_from=policy.effective_from,
        effective_to=policy.effective_to,
    )


class LeavePolicyService:
    """Manages HR work calendars, holidays, leave types, versioned policies, and balances."""

    def __init__(self, *, settings: Settings, engine: Engine) -> None:
        self._settings = settings
        self._engine = engine

    @staticmethod
    def _calendar_to_read(cal: WorkCalendarConfig) -> WorkCalendarRead:
        return WorkCalendarRead(
            code=cal.code,
            name=cal.name,
            weekend_days=sorted(parse_weekend_days_json(cal.weekend_days_json)),
            is_default=cal.is_default,
            is_active=cal.is_active,
            created_at=cal.created_at,
            updated_at=cal.updated_at,
        )

    @staticmethod
    def _balance_to_read(balance: LeaveBalance) -> LeaveBalanceRead:
        available = compute_available_leave_days(
            entitled_days=balance.entitled_days,
            carryover_days=balance.carryover_days,
            adjustment_days=balance.adjustment_days,
            pending_days=balance.pending_days,
            used_days=balance.used_days,
        )
        return LeaveBalanceRead(
            id=balance.id,
            employee_user_id=balance.employee_user_id,
            leave_type_id=balance.leave_type_id,
            accrual_year=balance.accrual_year,
            entitled_days=balance.entitled_days,
            carryover_days=balance.carryover_days,
            adjustment_days=balance.adjustment_days,
            pending_days=balance.pending_days,
            used_days=balance.used_days,
            available_days=available,
            version=balance.version,
            created_at=balance.created_at,
            updated_at=balance.updated_at,
        )

    @staticmethod
    def _assert_no_ambiguous_policy_overlap(
        tx_db: Session,
        *,
        leave_type_id: uuid.UUID,
        policy_code: str,
        min_tenure_months: int,
        max_tenure_months: int | None,
        effective_from: date,
        effective_to: date | None,
    ) -> None:
        """Prevent overlapping active policies across distinct policy codes for one leave type."""
        peers = (
            tx_db.execute(
                select(LeavePolicy).where(
                    LeavePolicy.leave_type_id == leave_type_id,
                    LeavePolicy.is_active.is_(True),
                    LeavePolicy.policy_code != policy_code,
                )
            )
            .scalars()
            .all()
        )
        for peer in peers:
            if _date_ranges_overlap(
                effective_from,
                effective_to,
                peer.effective_from,
                peer.effective_to,
            ) and _tenure_ranges_overlap(
                min_tenure_months,
                max_tenure_months,
                peer.min_tenure_months,
                peer.max_tenure_months,
            ):
                raise ConflictError(
                    "Active leave policy overlaps another active policy's tenure "
                    "and effective date range for this leave type.",
                    error_code="LEAVE_POLICY_OVERLAP",
                )

    # ------------------------------------------------------------------
    # Work Calendars
    # ------------------------------------------------------------------

    def create_work_calendar(
        self,
        *,
        actor: CurrentUser,
        payload: WorkCalendarCreateRequest,
        client_ip: str,
    ) -> WorkCalendarRead:
        """Create a configurable workweek calendar (hr_officer only)."""
        assert_can_manage_hr_records(actor)
        # Validate through the pure deterministic calculator spec
        WorkCalendarSpec(
            code=payload.code,
            weekend_days=frozenset(payload.weekend_days),
        )
        weekend_json = json.dumps(sorted(payload.weekend_days), separators=(",", ":"))

        def _tx(tx_db: Session) -> WorkCalendarRead:
            existing = tx_db.execute(
                select(WorkCalendarConfig).where(
                    WorkCalendarConfig.code == payload.code
                )
            ).scalar_one_or_none()
            if existing is not None:
                raise ConflictError(
                    "Work calendar code already exists.",
                    error_code="WORK_CALENDAR_EXISTS",
                )

            now = utc_now()
            if payload.is_default:
                tx_db.execute(
                    update(WorkCalendarConfig)
                    .where(WorkCalendarConfig.is_default.is_(True))
                    .values(is_default=False, updated_at=now)
                )

            cal = WorkCalendarConfig(
                code=payload.code,
                name=payload.name,
                weekend_days_json=weekend_json,
                is_default=payload.is_default,
                is_active=payload.is_active,
                created_at=now,
                updated_at=now,
            )
            tx_db.add(cal)
            tx_db.flush()

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="HR_WORK_CALENDAR_CREATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="work_calendar_config",
                entity_id=cal.code,
                payload={
                    "code": cal.code,
                    "weekend_days": sorted(payload.weekend_days),
                    "is_default": cal.is_default,
                    "is_active": cal.is_active,
                },
                ip_address=client_ip,
            )
            return self._calendar_to_read(cal)

        return run_locked_write_transaction(
            self._engine,
            _tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def update_work_calendar(
        self,
        *,
        actor: CurrentUser,
        code: str,
        payload: WorkCalendarUpdateRequest,
        client_ip: str,
    ) -> WorkCalendarRead:
        """Update or soft-deactivate a workweek calendar (hr_officer only)."""
        assert_can_manage_hr_records(actor)
        normalized_code = code.strip().upper()

        def _tx(tx_db: Session) -> WorkCalendarRead:
            cal = tx_db.execute(
                with_row_lock(
                    select(WorkCalendarConfig).where(
                        WorkCalendarConfig.code == normalized_code
                    ),
                    tx_db,
                )
            ).scalar_one_or_none()
            if cal is None:
                raise NotFoundError(
                    "Work calendar not found.",
                    error_code="WORK_CALENDAR_NOT_FOUND",
                )

            new_name = payload.name if payload.name is not None else cal.name
            new_weekend_days = (
                sorted(payload.weekend_days)
                if payload.weekend_days is not None
                else sorted(parse_weekend_days_json(cal.weekend_days_json))
            )
            WorkCalendarSpec(
                code=cal.code,
                weekend_days=frozenset(new_weekend_days),
            )
            new_weekend_json = json.dumps(new_weekend_days, separators=(",", ":"))
            new_is_default = (
                payload.is_default
                if payload.is_default is not None
                else cal.is_default
            )
            new_is_active = (
                payload.is_active if payload.is_active is not None else cal.is_active
            )

            if new_is_default and not new_is_active:
                raise ValidationDomainError(
                    "Default work calendar cannot be inactive.",
                    error_code="CANNOT_DEACTIVATE_DEFAULT_CALENDAR",
                )

            now = utc_now()
            if new_is_default and not cal.is_default:
                tx_db.execute(
                    update(WorkCalendarConfig)
                    .where(
                        WorkCalendarConfig.is_default.is_(True),
                        WorkCalendarConfig.code != cal.code,
                    )
                    .values(is_default=False, updated_at=now)
                )

            cal.name = new_name
            cal.weekend_days_json = new_weekend_json
            cal.is_default = new_is_default
            cal.is_active = new_is_active
            cal.updated_at = now
            tx_db.flush()

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="HR_WORK_CALENDAR_UPDATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="work_calendar_config",
                entity_id=cal.code,
                payload={
                    "code": cal.code,
                    "weekend_days": new_weekend_days,
                    "is_default": cal.is_default,
                    "is_active": cal.is_active,
                },
                ip_address=client_ip,
            )
            return self._calendar_to_read(cal)

        return run_locked_write_transaction(
            self._engine,
            _tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def list_work_calendars(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        include_inactive: bool = False,
    ) -> list[WorkCalendarRead]:
        """List work calendars (inactive rows restricted to hr_officer; admin denied)."""
        assert_can_read_hr_catalog(actor, include_inactive=include_inactive)
        stmt = select(WorkCalendarConfig).order_by(WorkCalendarConfig.code.asc())
        if not include_inactive:
            stmt = stmt.where(WorkCalendarConfig.is_active.is_(True))
        rows = db.execute(stmt).scalars().all()
        return [self._calendar_to_read(row) for row in rows]

    def get_work_calendar(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        code: str,
    ) -> WorkCalendarRead:
        """Read a single work calendar (inactive rows restricted to hr_officer)."""
        assert_can_read_hr_catalog(actor)
        normalized_code = code.strip().upper()
        cal = db.execute(
            select(WorkCalendarConfig).where(
                WorkCalendarConfig.code == normalized_code
            )
        ).scalar_one_or_none()
        if cal is None:
            raise NotFoundError(
                "Work calendar not found.",
                error_code="WORK_CALENDAR_NOT_FOUND",
            )
        if not cal.is_active and actor.role != Role.HR_OFFICER:
            raise ForbiddenError(
                "Only hr_officer actors can inspect inactive work calendars.",
                error_code="INSUFFICIENT_ROLE",
            )
        return self._calendar_to_read(cal)

    # ------------------------------------------------------------------
    # Public Holidays
    # ------------------------------------------------------------------

    def create_public_holiday(
        self,
        *,
        actor: CurrentUser,
        payload: PublicHolidayCreateRequest,
        client_ip: str,
    ) -> PublicHolidayRead:
        """Add a full-day (1.00) or half-day (0.50) public holiday (hr_officer only)."""
        assert_can_manage_hr_records(actor)
        HolidaySpec(
            holiday_date=payload.holiday_date,
            name=payload.name,
            day_fraction=payload.day_fraction,
        )

        def _tx(tx_db: Session) -> PublicHolidayRead:
            cal = tx_db.execute(
                select(WorkCalendarConfig).where(
                    WorkCalendarConfig.code == payload.calendar_code
                )
            ).scalar_one_or_none()
            if cal is None:
                raise NotFoundError(
                    "Work calendar not found.",
                    error_code="WORK_CALENDAR_NOT_FOUND",
                )

            existing = tx_db.execute(
                select(PublicHoliday).where(
                    PublicHoliday.calendar_code == payload.calendar_code,
                    PublicHoliday.holiday_date == payload.holiday_date,
                )
            ).scalar_one_or_none()
            if existing is not None:
                raise ConflictError(
                    "A public holiday already exists on this date for the selected calendar.",
                    error_code="PUBLIC_HOLIDAY_EXISTS",
                )

            now = utc_now()
            holiday = PublicHoliday(
                calendar_code=payload.calendar_code,
                holiday_date=payload.holiday_date,
                name=payload.name,
                day_fraction=payload.day_fraction,
                is_active=payload.is_active,
                created_at=now,
                updated_at=now,
            )
            tx_db.add(holiday)
            tx_db.flush()

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="HR_PUBLIC_HOLIDAY_CREATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="public_holiday",
                entity_id=str(holiday.id),
                payload={
                    "calendar_code": holiday.calendar_code,
                    "holiday_date": holiday.holiday_date.isoformat(),
                    "day_fraction": str(holiday.day_fraction),
                    "is_active": holiday.is_active,
                },
                ip_address=client_ip,
            )
            return PublicHolidayRead.model_validate(holiday)

        return run_locked_write_transaction(
            self._engine,
            _tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def update_public_holiday(
        self,
        *,
        actor: CurrentUser,
        holiday_id: uuid.UUID,
        payload: PublicHolidayUpdateRequest,
        client_ip: str,
    ) -> PublicHolidayRead:
        """Update or soft-deactivate a public holiday (never physically deletes)."""
        assert_can_manage_hr_records(actor)

        def _tx(tx_db: Session) -> PublicHolidayRead:
            holiday = tx_db.execute(
                with_row_lock(
                    select(PublicHoliday).where(PublicHoliday.id == holiday_id),
                    tx_db,
                )
            ).scalar_one_or_none()
            if holiday is None:
                raise NotFoundError(
                    "Public holiday not found.",
                    error_code="PUBLIC_HOLIDAY_NOT_FOUND",
                )

            new_name = payload.name if payload.name is not None else holiday.name
            new_fraction = (
                payload.day_fraction
                if payload.day_fraction is not None
                else holiday.day_fraction
            )
            new_active = (
                payload.is_active
                if payload.is_active is not None
                else holiday.is_active
            )
            HolidaySpec(
                holiday_date=holiday.holiday_date,
                name=new_name,
                day_fraction=new_fraction,
            )

            holiday.name = new_name
            holiday.day_fraction = new_fraction
            holiday.is_active = new_active
            holiday.updated_at = utc_now()
            tx_db.flush()

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="HR_PUBLIC_HOLIDAY_UPDATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="public_holiday",
                entity_id=str(holiday.id),
                payload={
                    "calendar_code": holiday.calendar_code,
                    "holiday_date": holiday.holiday_date.isoformat(),
                    "day_fraction": str(holiday.day_fraction),
                    "is_active": holiday.is_active,
                },
                ip_address=client_ip,
            )
            return PublicHolidayRead.model_validate(holiday)

        return run_locked_write_transaction(
            self._engine,
            _tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def list_public_holidays(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        calendar_code: str,
        year: int | None = None,
        include_inactive: bool = False,
    ) -> list[PublicHolidayRead]:
        """List public holidays for a calendar (inactive rows restricted to hr_officer)."""
        assert_can_read_hr_catalog(actor, include_inactive=include_inactive)
        normalized_code = calendar_code.strip().upper()
        stmt = (
            select(PublicHoliday)
            .where(PublicHoliday.calendar_code == normalized_code)
            .order_by(PublicHoliday.holiday_date.asc())
        )
        if not include_inactive:
            stmt = stmt.where(PublicHoliday.is_active.is_(True))
        if year is not None:
            if year < 2000 or year > 2200:
                raise ValidationDomainError(
                    "year must be between 2000 and 2200.",
                    error_code="INVALID_YEAR",
                )
            stmt = stmt.where(
                PublicHoliday.holiday_date >= date(year, 1, 1),
                PublicHoliday.holiday_date <= date(year, 12, 31),
            )
        rows = db.execute(stmt).scalars().all()
        return [PublicHolidayRead.model_validate(row) for row in rows]

    # ------------------------------------------------------------------
    # Deterministic Working-Day Preview (leave_calculator integration)
    # ------------------------------------------------------------------

    def preview_working_days(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        payload: WorkingDayPreviewRequest,
    ) -> WorkingDayPreviewRead:
        """Calculate exact Decimal working days from persisted work calendar and holidays."""
        assert_can_read_hr_catalog(actor)
        cal = db.execute(
            select(WorkCalendarConfig).where(
                WorkCalendarConfig.code == payload.calendar_code,
                WorkCalendarConfig.is_active.is_(True),
            )
        ).scalar_one_or_none()
        if cal is None:
            raise NotFoundError(
                "Active work calendar not found.",
                error_code="WORK_CALENDAR_NOT_FOUND",
            )

        allow_half_day = True
        if payload.leave_type_id is not None:
            lt = db.execute(
                select(LeaveType).where(
                    LeaveType.id == payload.leave_type_id,
                    LeaveType.is_active.is_(True),
                )
            ).scalar_one_or_none()
            if lt is None:
                raise NotFoundError(
                    "Active leave type not found.",
                    error_code="LEAVE_TYPE_NOT_FOUND",
                )
            allow_half_day = lt.allow_half_day

        holidays = (
            db.execute(
                select(PublicHoliday)
                .where(
                    PublicHoliday.calendar_code == cal.code,
                    PublicHoliday.is_active.is_(True),
                    PublicHoliday.holiday_date >= payload.start_date,
                    PublicHoliday.holiday_date <= payload.end_date,
                )
                .order_by(PublicHoliday.holiday_date.asc())
            )
            .scalars()
            .all()
        )
        cal_spec = WorkCalendarSpec(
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
            start_date=payload.start_date,
            end_date=payload.end_date,
            calendar_spec=cal_spec,
            allow_half_day=allow_half_day,
            start_half_day=payload.start_half_day,
            end_half_day=payload.end_half_day,
        )
        return WorkingDayPreviewRead(
            calendar_code=breakdown.calendar_code,
            start_date=breakdown.start_date,
            end_date=breakdown.end_date,
            start_half_day=breakdown.start_half_day,
            end_half_day=breakdown.end_half_day,
            requested_days=breakdown.requested_days,
            weekend_dates=list(breakdown.weekend_dates),
            full_holiday_dates=list(breakdown.full_holiday_dates),
            half_holiday_dates=list(breakdown.half_holiday_dates),
            snapshot=breakdown.snapshot_dict,
            snapshot_json=breakdown.snapshot_json,
        )

    # ------------------------------------------------------------------
    # Leave Types
    # ------------------------------------------------------------------

    def create_leave_type(
        self,
        *,
        actor: CurrentUser,
        payload: LeaveTypeCreateRequest,
        client_ip: str,
    ) -> LeaveTypeRead:
        """Create a configurable leave type (hr_officer only)."""
        assert_can_manage_hr_records(actor)

        def _tx(tx_db: Session) -> LeaveTypeRead:
            existing = tx_db.execute(
                select(LeaveType).where(LeaveType.code == payload.code)
            ).scalar_one_or_none()
            if existing is not None:
                raise ConflictError(
                    "Leave type code already exists.",
                    error_code="LEAVE_TYPE_EXISTS",
                )

            now = utc_now()
            leave_type = LeaveType(
                code=payload.code,
                name_tr=payload.name_tr,
                name_en=payload.name_en,
                is_paid=payload.is_paid,
                deducts_from_balance=payload.deducts_from_balance,
                requires_second_approval=payload.requires_second_approval,
                second_approval_role=(
                    payload.second_approval_role.value
                    if payload.second_approval_role is not None
                    else None
                ),
                allow_half_day=payload.allow_half_day,
                min_notice_days=payload.min_notice_days,
                max_consecutive_days=payload.max_consecutive_days,
                is_active=payload.is_active,
                version=1,
                created_at=now,
                updated_at=now,
            )
            tx_db.add(leave_type)
            tx_db.flush()

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="HR_LEAVE_TYPE_CREATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="leave_type",
                entity_id=str(leave_type.id),
                payload={
                    "code": leave_type.code,
                    "is_paid": leave_type.is_paid,
                    "deducts_from_balance": leave_type.deducts_from_balance,
                    "requires_second_approval": leave_type.requires_second_approval,
                    "second_approval_role": leave_type.second_approval_role,
                    "version": leave_type.version,
                },
                ip_address=client_ip,
            )
            return LeaveTypeRead.model_validate(leave_type)

        return run_locked_write_transaction(
            self._engine,
            _tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def update_leave_type(
        self,
        *,
        actor: CurrentUser,
        leave_type_id: uuid.UUID,
        payload: LeaveTypeUpdateRequest,
        client_ip: str,
    ) -> LeaveTypeRead:
        """Update a leave type with optimistic locking (hr_officer only, no physical delete)."""
        assert_can_manage_hr_records(actor)

        def _tx(tx_db: Session) -> LeaveTypeRead:
            lt = tx_db.execute(
                with_row_lock(
                    select(LeaveType).where(LeaveType.id == leave_type_id),
                    tx_db,
                )
            ).scalar_one_or_none()
            if lt is None:
                raise NotFoundError(
                    "Leave type not found.",
                    error_code="LEAVE_TYPE_NOT_FOUND",
                )
            if lt.version != payload.expected_version:
                raise ConflictError(
                    "Leave type version conflict; reload and retry.",
                    error_code="VERSION_CONFLICT",
                )

            new_name_tr = payload.name_tr if payload.name_tr is not None else lt.name_tr
            new_name_en = payload.name_en if payload.name_en is not None else lt.name_en
            new_is_paid = payload.is_paid if payload.is_paid is not None else lt.is_paid
            new_deducts = (
                payload.deducts_from_balance
                if payload.deducts_from_balance is not None
                else lt.deducts_from_balance
            )
            new_req_second = (
                payload.requires_second_approval
                if payload.requires_second_approval is not None
                else lt.requires_second_approval
            )
            if new_req_second:
                new_second_role: str | None = (
                    payload.second_approval_role.value
                    if payload.second_approval_role is not None
                    else (lt.second_approval_role or Role.HR_OFFICER.value)
                )
                if new_second_role != Role.HR_OFFICER.value:
                    raise ValidationDomainError(
                        "second_approval_role must be 'hr_officer'.",
                        error_code="INVALID_LEAVE_TYPE",
                    )
            else:
                if payload.second_approval_role is not None:
                    raise ValidationDomainError(
                        "second_approval_role cannot be set when "
                        "requires_second_approval is False.",
                        error_code="INVALID_LEAVE_TYPE",
                    )
                new_second_role = None

            new_allow_half = (
                payload.allow_half_day
                if payload.allow_half_day is not None
                else lt.allow_half_day
            )
            new_min_notice = (
                payload.min_notice_days
                if payload.min_notice_days is not None
                else lt.min_notice_days
            )
            new_max_consec = lt.max_consecutive_days
            if payload.clear_max_consecutive_days:
                new_max_consec = None
            elif payload.max_consecutive_days is not None:
                new_max_consec = payload.max_consecutive_days
            new_is_active = (
                payload.is_active if payload.is_active is not None else lt.is_active
            )

            now = utc_now()
            res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(LeaveType)
                    .where(
                        LeaveType.id == lt.id,
                        LeaveType.version == payload.expected_version,
                    )
                    .values(
                        name_tr=new_name_tr,
                        name_en=new_name_en,
                        is_paid=new_is_paid,
                        deducts_from_balance=new_deducts,
                        requires_second_approval=new_req_second,
                        second_approval_role=new_second_role,
                        allow_half_day=new_allow_half,
                        min_notice_days=new_min_notice,
                        max_consecutive_days=new_max_consec,
                        is_active=new_is_active,
                        version=payload.expected_version + 1,
                        updated_at=now,
                    )
                ),
            )
            if res.rowcount != 1:
                raise ConflictError(
                    "Leave type was modified concurrently.",
                    error_code="VERSION_CONFLICT",
                )

            tx_db.expire(lt)
            updated = tx_db.execute(
                select(LeaveType).where(LeaveType.id == leave_type_id)
            ).scalar_one()

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="HR_LEAVE_TYPE_UPDATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="leave_type",
                entity_id=str(updated.id),
                payload={
                    "code": updated.code,
                    "old_version": payload.expected_version,
                    "new_version": updated.version,
                    "requires_second_approval": updated.requires_second_approval,
                    "is_active": updated.is_active,
                },
                ip_address=client_ip,
            )
            return LeaveTypeRead.model_validate(updated)

        return run_locked_write_transaction(
            self._engine,
            _tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def list_leave_types(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        include_inactive: bool = False,
    ) -> list[LeaveTypeRead]:
        """List leave types (inactive rows restricted to hr_officer; admin denied)."""
        assert_can_read_hr_catalog(actor, include_inactive=include_inactive)
        stmt = select(LeaveType).order_by(LeaveType.code.asc())
        if not include_inactive:
            stmt = stmt.where(LeaveType.is_active.is_(True))
        rows = db.execute(stmt).scalars().all()
        return [LeaveTypeRead.model_validate(row) for row in rows]

    def get_leave_type(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        leave_type_id: uuid.UUID,
    ) -> LeaveTypeRead:
        """Read a single leave type (inactive rows restricted to hr_officer)."""
        assert_can_read_hr_catalog(actor)
        lt = db.execute(
            select(LeaveType).where(LeaveType.id == leave_type_id)
        ).scalar_one_or_none()
        if lt is None:
            raise NotFoundError(
                "Leave type not found.",
                error_code="LEAVE_TYPE_NOT_FOUND",
            )
        if not lt.is_active and actor.role != Role.HR_OFFICER:
            raise ForbiddenError(
                "Only hr_officer actors can inspect inactive leave types.",
                error_code="INSUFFICIENT_ROLE",
            )
        return LeaveTypeRead.model_validate(lt)

    # ------------------------------------------------------------------
    # Versioned Leave Policies
    # ------------------------------------------------------------------

    def create_leave_policy(
        self,
        *,
        actor: CurrentUser,
        payload: LeavePolicyCreateRequest,
        client_ip: str,
    ) -> LeavePolicyRead:
        """Create version 1 of a configurable leave policy (hr_officer only)."""
        assert_can_manage_hr_records(actor)
        LeavePolicyRuleSpec(
            policy_code=payload.policy_code,
            version=1,
            min_tenure_months=payload.min_tenure_months,
            max_tenure_months=payload.max_tenure_months,
            annual_entitlement_days=payload.annual_entitlement_days,
            carryover_cap_days=payload.carryover_cap_days,
            accrual_mode=payload.accrual_mode,
            effective_from=payload.effective_from,
            effective_to=payload.effective_to,
        )

        def _tx(tx_db: Session) -> LeavePolicyRead:
            lt = tx_db.execute(
                select(LeaveType).where(LeaveType.id == payload.leave_type_id)
            ).scalar_one_or_none()
            if lt is None:
                raise NotFoundError(
                    "Leave type not found.",
                    error_code="LEAVE_TYPE_NOT_FOUND",
                )
            if not lt.is_active:
                raise ValidationDomainError(
                    "Cannot create a leave policy for an inactive leave type.",
                    error_code="INACTIVE_LEAVE_TYPE",
                )

            existing = tx_db.execute(
                select(LeavePolicy.id)
                .where(LeavePolicy.policy_code == payload.policy_code)
                .limit(1)
            ).scalar_one_or_none()
            if existing is not None:
                raise ConflictError(
                    "Policy code already exists; publish a new version instead.",
                    error_code="LEAVE_POLICY_CODE_EXISTS",
                )

            if payload.is_active:
                self._assert_no_ambiguous_policy_overlap(
                    tx_db,
                    leave_type_id=lt.id,
                    policy_code=payload.policy_code,
                    min_tenure_months=payload.min_tenure_months,
                    max_tenure_months=payload.max_tenure_months,
                    effective_from=payload.effective_from,
                    effective_to=payload.effective_to,
                )

            now = utc_now()
            policy = LeavePolicy(
                policy_code=payload.policy_code,
                version=1,
                leave_type_id=lt.id,
                min_tenure_months=payload.min_tenure_months,
                max_tenure_months=payload.max_tenure_months,
                annual_entitlement_days=payload.annual_entitlement_days,
                carryover_cap_days=payload.carryover_cap_days,
                accrual_mode=payload.accrual_mode.value,
                effective_from=payload.effective_from,
                effective_to=payload.effective_to,
                is_active=payload.is_active,
                created_by_user_id=actor.id,
                created_at=now,
                updated_at=now,
            )
            tx_db.add(policy)
            tx_db.flush()

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="HR_LEAVE_POLICY_CREATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="leave_policy",
                entity_id=str(policy.id),
                payload={
                    "policy_code": policy.policy_code,
                    "version": policy.version,
                    "leave_type_id": str(policy.leave_type_id),
                    "accrual_mode": policy.accrual_mode,
                    "annual_entitlement_days": str(policy.annual_entitlement_days),
                    "carryover_cap_days": (
                        str(policy.carryover_cap_days)
                        if policy.carryover_cap_days is not None
                        else None
                    ),
                    "effective_from": policy.effective_from.isoformat(),
                    "effective_to": (
                        policy.effective_to.isoformat()
                        if policy.effective_to is not None
                        else None
                    ),
                },
                ip_address=client_ip,
            )
            return LeavePolicyRead.model_validate(policy)

        return run_locked_write_transaction(
            self._engine,
            _tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def create_leave_policy_version(
        self,
        *,
        actor: CurrentUser,
        policy_code: str,
        payload: LeavePolicyNewVersionRequest,
        client_ip: str,
    ) -> LeavePolicyRead:
        """Publish an immutable new version (max+1) of an existing policy (hr_officer only)."""
        assert_can_manage_hr_records(actor)
        normalized_code = policy_code.strip().upper()

        def _tx(tx_db: Session) -> LeavePolicyRead:
            existing_versions = (
                tx_db.execute(
                    with_row_lock(
                        select(LeavePolicy)
                        .where(LeavePolicy.policy_code == normalized_code)
                        .order_by(LeavePolicy.version.desc()),
                        tx_db,
                    )
                )
                .scalars()
                .all()
            )
            if not existing_versions:
                raise NotFoundError(
                    "Leave policy not found.",
                    error_code="LEAVE_POLICY_NOT_FOUND",
                )

            latest = existing_versions[0]
            next_version = latest.version + 1
            LeavePolicyRuleSpec(
                policy_code=normalized_code,
                version=next_version,
                min_tenure_months=payload.min_tenure_months,
                max_tenure_months=payload.max_tenure_months,
                annual_entitlement_days=payload.annual_entitlement_days,
                carryover_cap_days=payload.carryover_cap_days,
                accrual_mode=payload.accrual_mode,
                effective_from=payload.effective_from,
                effective_to=payload.effective_to,
            )

            if payload.is_active:
                self._assert_no_ambiguous_policy_overlap(
                    tx_db,
                    leave_type_id=latest.leave_type_id,
                    policy_code=normalized_code,
                    min_tenure_months=payload.min_tenure_months,
                    max_tenure_months=payload.max_tenure_months,
                    effective_from=payload.effective_from,
                    effective_to=payload.effective_to,
                )

            now = utc_now()
            if payload.close_previous_version and latest.is_active:
                if payload.effective_from > latest.effective_from:
                    if (
                        latest.effective_to is None
                        or latest.effective_to >= payload.effective_from
                    ):
                        latest.effective_to = payload.effective_from - timedelta(days=1)
                        latest.updated_at = now
                else:
                    latest.is_active = False
                    latest.updated_at = now

            new_policy = LeavePolicy(
                policy_code=normalized_code,
                version=next_version,
                leave_type_id=latest.leave_type_id,
                min_tenure_months=payload.min_tenure_months,
                max_tenure_months=payload.max_tenure_months,
                annual_entitlement_days=payload.annual_entitlement_days,
                carryover_cap_days=payload.carryover_cap_days,
                accrual_mode=payload.accrual_mode.value,
                effective_from=payload.effective_from,
                effective_to=payload.effective_to,
                is_active=payload.is_active,
                created_by_user_id=actor.id,
                created_at=now,
                updated_at=now,
            )
            tx_db.add(new_policy)
            tx_db.flush()

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="HR_LEAVE_POLICY_VERSION_CREATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="leave_policy",
                entity_id=str(new_policy.id),
                payload={
                    "policy_code": new_policy.policy_code,
                    "previous_version": latest.version,
                    "new_version": new_policy.version,
                    "leave_type_id": str(new_policy.leave_type_id),
                    "annual_entitlement_days": str(new_policy.annual_entitlement_days),
                    "effective_from": new_policy.effective_from.isoformat(),
                },
                ip_address=client_ip,
            )
            return LeavePolicyRead.model_validate(new_policy)

        return run_locked_write_transaction(
            self._engine,
            _tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def deactivate_leave_policy(
        self,
        *,
        actor: CurrentUser,
        policy_id: uuid.UUID,
        reason: str,
        client_ip: str,
    ) -> LeavePolicyRead:
        """Soft-deactivate a policy version without deleting historical rules (hr_officer only)."""
        assert_can_manage_hr_records(actor)
        if len(reason.strip()) < 3:
            raise ValidationDomainError(
                "Deactivation reason must be at least 3 non-whitespace characters.",
                error_code="INVALID_REASON",
            )

        def _tx(tx_db: Session) -> LeavePolicyRead:
            policy = tx_db.execute(
                with_row_lock(
                    select(LeavePolicy).where(LeavePolicy.id == policy_id),
                    tx_db,
                )
            ).scalar_one_or_none()
            if policy is None:
                raise NotFoundError(
                    "Leave policy not found.",
                    error_code="LEAVE_POLICY_NOT_FOUND",
                )
            policy.is_active = False
            policy.updated_at = utc_now()
            tx_db.flush()

            AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="HR_LEAVE_POLICY_DEACTIVATED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="leave_policy",
                entity_id=str(policy.id),
                payload={
                    "policy_code": policy.policy_code,
                    "version": policy.version,
                    "is_active": False,
                },
                ip_address=client_ip,
            )
            return LeavePolicyRead.model_validate(policy)

        return run_locked_write_transaction(
            self._engine,
            _tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def list_leave_policies(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        leave_type_id: uuid.UUID | None = None,
        policy_code: str | None = None,
        include_inactive: bool = False,
    ) -> list[LeavePolicyRead]:
        """List versioned leave policies (inactive versions restricted to hr_officer)."""
        assert_can_read_hr_catalog(actor, include_inactive=include_inactive)
        stmt = select(LeavePolicy).order_by(
            LeavePolicy.policy_code.asc(), LeavePolicy.version.desc()
        )
        if not include_inactive:
            stmt = stmt.where(LeavePolicy.is_active.is_(True))
        if leave_type_id is not None:
            stmt = stmt.where(LeavePolicy.leave_type_id == leave_type_id)
        if policy_code is not None:
            stmt = stmt.where(LeavePolicy.policy_code == policy_code.strip().upper())
        rows = db.execute(stmt).scalars().all()
        return [LeavePolicyRead.model_validate(row) for row in rows]

    # ------------------------------------------------------------------
    # Deterministic Entitlement Preview, Accrual Grant & Balance Ledger
    # ------------------------------------------------------------------

    def preview_leave_entitlement(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        employee_user_id: uuid.UUID,
        leave_type_id: uuid.UUID,
        as_of_date: date,
        prior_unused_days: Decimal = _ZERO,
        active_months_in_year: int | None = None,
    ) -> LeaveEntitlementPreviewRead:
        """Deterministically preview tenure & versioned-policy entitlement for an employee."""
        assert_can_access_hr_domain(actor)
        row = db.execute(
            select(EmployeeProfile, User)
            .join(User, User.id == EmployeeProfile.user_id)
            .where(EmployeeProfile.user_id == employee_user_id)
        ).one_or_none()
        if row is None:
            if actor.role != Role.HR_OFFICER and actor.id != employee_user_id:
                raise ForbiddenError(
                    "You do not have access to this employee HR profile.",
                    error_code="SCOPE_FORBIDDEN",
                )
            raise NotFoundError(
                "Employee HR profile not found.",
                error_code="EMPLOYEE_PROFILE_NOT_FOUND",
            )

        profile, user = row
        assert_can_read_employee_profile(
            actor,
            target_user_id=user.id,
            target_department_id=user.department_id,
            target_manager_user_id=profile.manager_user_id,
        )

        lt = db.execute(
            select(LeaveType).where(
                LeaveType.id == leave_type_id,
                LeaveType.is_active.is_(True),
            )
        ).scalar_one_or_none()
        if lt is None:
            raise NotFoundError(
                "Active leave type not found.",
                error_code="LEAVE_TYPE_NOT_FOUND",
            )

        policies = (
            db.execute(
                select(LeavePolicy).where(
                    LeavePolicy.leave_type_id == lt.id,
                    LeavePolicy.is_active.is_(True),
                )
            )
            .scalars()
            .all()
        )
        res = calculate_leave_entitlement(
            hire_date=profile.hire_date,
            as_of_date=as_of_date,
            policies=[_policy_to_spec(p) for p in policies],
            prior_unused_days=prior_unused_days,
            active_months_in_year=active_months_in_year,
        )
        return LeaveEntitlementPreviewRead(
            employee_user_id=profile.user_id,
            leave_type_id=lt.id,
            as_of_date=res.as_of_date,
            completed_tenure_months=res.completed_tenure_months,
            matched_policy_code=res.matched_policy_code,
            matched_policy_version=res.matched_policy_version,
            accrual_mode=res.accrual_mode,
            entitled_days=res.entitled_days,
            carryover_applied_days=res.carryover_applied_days,
            carryover_forfeited_days=res.carryover_forfeited_days,
        )

    def run_leave_accrual(
        self,
        *,
        actor: CurrentUser,
        payload: LeaveAccrualRunRequest,
        client_ip: str,
        idempotency_key: str | None = None,
    ) -> LeaveBalanceRead:
        """Grant idempotent policy-calculated leave accrual and append immutable ledger entries."""
        assert_can_manage_hr_records(actor)
        idem_key = validate_idempotency_key(idempotency_key)
        payload_hash = hash_idempotency_payload(
            {
                "employee_user_id": str(payload.employee_user_id),
                "leave_type_id": str(payload.leave_type_id),
                "accrual_year": payload.accrual_year,
                "as_of_date": payload.as_of_date.isoformat(),
                "prior_unused_days": str(payload.prior_unused_days),
                "active_months_in_year": payload.active_months_in_year,
            }
        )

        def _tx(tx_db: Session) -> LeaveBalanceRead:
            # Canonical Lock Step HR-1: EmployeeProfile
            profile = tx_db.execute(
                with_row_lock(
                    select(EmployeeProfile).where(
                        EmployeeProfile.user_id == payload.employee_user_id
                    ),
                    tx_db,
                )
            ).scalar_one_or_none()
            if profile is None:
                raise NotFoundError(
                    "Employee HR profile not found.",
                    error_code="EMPLOYEE_PROFILE_NOT_FOUND",
                )
            if profile.employment_status == EmploymentStatus.TERMINATED.value:
                raise ValidationDomainError(
                    "Cannot grant leave accrual to a terminated employee.",
                    error_code="EMPLOYEE_TERMINATED",
                )

            lt = tx_db.execute(
                select(LeaveType).where(
                    LeaveType.id == payload.leave_type_id,
                    LeaveType.is_active.is_(True),
                )
            ).scalar_one_or_none()
            if lt is None:
                raise NotFoundError(
                    "Active leave type not found.",
                    error_code="LEAVE_TYPE_NOT_FOUND",
                )
            if not lt.deducts_from_balance:
                raise ValidationDomainError(
                    "Selected leave type does not track a leave balance.",
                    error_code="LEAVE_TYPE_NO_BALANCE",
                )

            policies = (
                tx_db.execute(
                    select(LeavePolicy).where(
                        LeavePolicy.leave_type_id == lt.id,
                        LeavePolicy.is_active.is_(True),
                    )
                )
                .scalars()
                .all()
            )
            calc = calculate_leave_entitlement(
                hire_date=profile.hire_date,
                as_of_date=payload.as_of_date,
                policies=[_policy_to_spec(p) for p in policies],
                prior_unused_days=payload.prior_unused_days,
                active_months_in_year=payload.active_months_in_year,
            )

            # Canonical Lock Step HR-3: LeaveBalance
            balance = tx_db.execute(
                with_row_lock(
                    select(LeaveBalance).where(
                        LeaveBalance.employee_user_id == payload.employee_user_id,
                        LeaveBalance.leave_type_id == lt.id,
                        LeaveBalance.accrual_year == payload.accrual_year,
                    ),
                    tx_db,
                )
            ).scalar_one_or_none()

            now = utc_now()
            if balance is not None:
                if idem_key is not None:
                    existing_idem = tx_db.execute(
                        select(LeaveBalanceLedger).where(
                            LeaveBalanceLedger.balance_id == balance.id,
                            LeaveBalanceLedger.entry_type
                            == LeaveBalanceLedgerEntryType.ACCRUAL_GRANT.value,
                            LeaveBalanceLedger.idempotency_key == idem_key,
                        )
                    ).scalar_one_or_none()
                    if existing_idem is not None:
                        if existing_idem.payload_hash != payload_hash:
                            raise ConflictError(
                                "Idempotency-Key reused with a different accrual payload.",
                                error_code="IDEMPOTENCY_CONFLICT",
                            )
                        return self._balance_to_read(balance)

                prior_grant = tx_db.execute(
                    select(LeaveBalanceLedger.id)
                    .where(
                        LeaveBalanceLedger.balance_id == balance.id,
                        LeaveBalanceLedger.entry_type
                        == LeaveBalanceLedgerEntryType.ACCRUAL_GRANT.value,
                    )
                    .limit(1)
                ).scalar_one_or_none()
                if prior_grant is not None:
                    raise ConflictError(
                        "Leave accrual has already been granted for this employee, "
                        "leave type, and accrual year.",
                        error_code="ACCRUAL_ALREADY_GRANTED",
                    )

                balance.entitled_days = quantize_decimal(
                    balance.entitled_days + calc.entitled_days, 2
                )
                balance.carryover_days = quantize_decimal(
                    balance.carryover_days + calc.carryover_applied_days, 2
                )
                balance.version += 1
                balance.updated_at = now
                tx_db.flush()
            else:
                balance = LeaveBalance(
                    employee_user_id=payload.employee_user_id,
                    leave_type_id=lt.id,
                    accrual_year=payload.accrual_year,
                    entitled_days=calc.entitled_days,
                    carryover_days=calc.carryover_applied_days,
                    adjustment_days=_ZERO,
                    pending_days=_ZERO,
                    used_days=_ZERO,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
                tx_db.add(balance)
                tx_db.flush()

            # Canonical Lock Step 11 (always last): SHA-256 Audit Chain
            audit_entry = AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="HR_LEAVE_ACCRUAL_GRANTED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="leave_balance",
                entity_id=str(balance.id),
                payload={
                    "employee_user_id": str(balance.employee_user_id),
                    "leave_type_id": str(balance.leave_type_id),
                    "accrual_year": balance.accrual_year,
                    "policy_code": calc.matched_policy_code,
                    "policy_version": calc.matched_policy_version,
                    "entitled_days": str(calc.entitled_days),
                    "carryover_applied_days": str(calc.carryover_applied_days),
                    "carryover_forfeited_days": str(calc.carryover_forfeited_days),
                    "new_version": balance.version,
                },
                ip_address=client_ip,
            )

            tx_db.add(
                LeaveBalanceLedger(
                    balance_id=balance.id,
                    leave_request_id=None,
                    entry_type=LeaveBalanceLedgerEntryType.ACCRUAL_GRANT.value,
                    delta_entitled=calc.entitled_days,
                    delta_carryover=_ZERO,
                    delta_adjustment=_ZERO,
                    delta_pending=_ZERO,
                    delta_used=_ZERO,
                    actor_id=actor.id,
                    actor_role=actor.role.value,
                    audit_log_id=audit_entry.id,
                    idempotency_key=idem_key,
                    payload_hash=payload_hash,
                    reason_safe=payload.reason,
                    created_at=now,
                )
            )
            if calc.carryover_applied_days > _ZERO:
                tx_db.add(
                    LeaveBalanceLedger(
                        balance_id=balance.id,
                        leave_request_id=None,
                        entry_type=LeaveBalanceLedgerEntryType.CARRYOVER_IN.value,
                        delta_entitled=_ZERO,
                        delta_carryover=calc.carryover_applied_days,
                        delta_adjustment=_ZERO,
                        delta_pending=_ZERO,
                        delta_used=_ZERO,
                        actor_id=actor.id,
                        actor_role=actor.role.value,
                        audit_log_id=audit_entry.id,
                        idempotency_key=idem_key,
                        payload_hash=payload_hash,
                        reason_safe=payload.reason,
                        created_at=now,
                    )
                )
            tx_db.flush()
            return self._balance_to_read(balance)

        return run_locked_write_transaction(
            self._engine,
            _tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def adjust_leave_balance(
        self,
        *,
        actor: CurrentUser,
        balance_id: uuid.UUID,
        payload: LeaveBalanceAdjustRequest,
        client_ip: str,
        idempotency_key: str | None = None,
    ) -> LeaveBalanceRead:
        """Apply an audited, optimistic-locked HR manual balance adjustment."""
        assert_can_manage_hr_records(actor)
        idem_key = validate_idempotency_key(idempotency_key)
        payload_hash = hash_idempotency_payload(
            {
                "balance_id": str(balance_id),
                "delta_days": str(payload.delta_days),
                "reason": payload.reason,
            }
        )

        def _tx(tx_db: Session) -> LeaveBalanceRead:
            balance = tx_db.execute(
                with_row_lock(
                    select(LeaveBalance).where(LeaveBalance.id == balance_id),
                    tx_db,
                )
            ).scalar_one_or_none()
            if balance is None:
                raise NotFoundError(
                    "Leave balance not found.",
                    error_code="LEAVE_BALANCE_NOT_FOUND",
                )

            if idem_key is not None:
                existing_idem = tx_db.execute(
                    select(LeaveBalanceLedger).where(
                        LeaveBalanceLedger.balance_id == balance.id,
                        LeaveBalanceLedger.entry_type
                        == LeaveBalanceLedgerEntryType.HR_ADJUSTMENT.value,
                        LeaveBalanceLedger.idempotency_key == idem_key,
                    )
                ).scalar_one_or_none()
                if existing_idem is not None:
                    if existing_idem.payload_hash != payload_hash:
                        raise ConflictError(
                            "Idempotency-Key reused with a different adjustment payload.",
                            error_code="IDEMPOTENCY_CONFLICT",
                        )
                    return self._balance_to_read(balance)

            if balance.version != payload.expected_version:
                raise ConflictError(
                    "Leave balance version conflict; reload and retry.",
                    error_code="VERSION_CONFLICT",
                )

            new_adjustment = quantize_decimal(
                balance.adjustment_days + payload.delta_days, 2
            )
            new_available = compute_available_leave_days(
                entitled_days=balance.entitled_days,
                carryover_days=balance.carryover_days,
                adjustment_days=new_adjustment,
                pending_days=balance.pending_days,
                used_days=balance.used_days,
            )
            if new_available < _ZERO:
                raise ValidationDomainError(
                    "Adjustment would reduce available leave balance below 0.00 days.",
                    error_code="INSUFFICIENT_LEAVE_BALANCE",
                )

            now = utc_now()
            res = cast(
                CursorResult[Any],
                tx_db.execute(
                    update(LeaveBalance)
                    .where(
                        LeaveBalance.id == balance.id,
                        LeaveBalance.version == payload.expected_version,
                    )
                    .values(
                        adjustment_days=new_adjustment,
                        version=payload.expected_version + 1,
                        updated_at=now,
                    )
                ),
            )
            if res.rowcount != 1:
                raise ConflictError(
                    "Leave balance was modified concurrently.",
                    error_code="VERSION_CONFLICT",
                )

            tx_db.expire(balance)
            updated = tx_db.execute(
                select(LeaveBalance).where(LeaveBalance.id == balance_id)
            ).scalar_one()

            audit_entry = AuditService.record_in_tx(
                tx_db,
                event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                event_type="HR_LEAVE_BALANCE_ADJUSTED",
                actor_type=AuditActorType.USER,
                actor_id=actor.id,
                actor_role=actor.role.value,
                entity_type="leave_balance",
                entity_id=str(updated.id),
                payload={
                    "employee_user_id": str(updated.employee_user_id),
                    "leave_type_id": str(updated.leave_type_id),
                    "accrual_year": updated.accrual_year,
                    "delta_days": str(payload.delta_days),
                    "new_available_days": str(new_available),
                    "old_version": payload.expected_version,
                    "new_version": updated.version,
                },
                ip_address=client_ip,
            )

            tx_db.add(
                LeaveBalanceLedger(
                    balance_id=updated.id,
                    leave_request_id=None,
                    entry_type=LeaveBalanceLedgerEntryType.HR_ADJUSTMENT.value,
                    delta_entitled=_ZERO,
                    delta_carryover=_ZERO,
                    delta_adjustment=payload.delta_days,
                    delta_pending=_ZERO,
                    delta_used=_ZERO,
                    actor_id=actor.id,
                    actor_role=actor.role.value,
                    audit_log_id=audit_entry.id,
                    idempotency_key=idem_key,
                    payload_hash=payload_hash,
                    reason_safe=payload.reason,
                    created_at=now,
                )
            )
            tx_db.flush()
            return self._balance_to_read(updated)

        return run_locked_write_transaction(
            self._engine,
            _tx,
            retry_attempts=self._settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )

    def get_leave_balance(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        balance_id: uuid.UUID,
    ) -> LeaveBalanceRead:
        """Read a single leave balance under fail-closed HR scope and anti-IDOR protection."""
        assert_can_access_hr_domain(actor)
        row = db.execute(
            select(LeaveBalance, User, EmployeeProfile.manager_user_id)
            .join(User, User.id == LeaveBalance.employee_user_id)
            .outerjoin(
                EmployeeProfile, EmployeeProfile.user_id == LeaveBalance.employee_user_id
            )
            .where(LeaveBalance.id == balance_id)
        ).one_or_none()
        if row is None:
            if actor.role != Role.HR_OFFICER:
                raise ForbiddenError(
                    "You do not have access to this leave balance.",
                    error_code="SCOPE_FORBIDDEN",
                )
            raise NotFoundError(
                "Leave balance not found.",
                error_code="LEAVE_BALANCE_NOT_FOUND",
            )

        balance, user, manager_user_id = row
        assert_can_read_leave_balance(
            actor,
            employee_user_id=user.id,
            employee_department_id=user.department_id,
            employee_manager_user_id=manager_user_id,
        )
        return self._balance_to_read(balance)

    def list_leave_balances(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        employee_user_id: uuid.UUID | None = None,
        department_id: uuid.UUID | None = None,
        accrual_year: int | None = None,
        leave_type_id: uuid.UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[LeaveBalanceRead]:
        """List leave balances strictly bounded by the caller's server-enforced HR scope."""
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
                "You can only query your own leave balances.",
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
                    "You do not have access to this employee's leave balances.",
                    error_code="SCOPE_FORBIDDEN",
                )
            target_user, target_mgr_id = target_row
            assert_can_read_leave_balance(
                actor,
                employee_user_id=target_user.id,
                employee_department_id=target_user.department_id,
                employee_manager_user_id=target_mgr_id,
            )

        stmt = (
            select(LeaveBalance)
            .join(User, User.id == LeaveBalance.employee_user_id)
            .outerjoin(
                EmployeeProfile, EmployeeProfile.user_id == LeaveBalance.employee_user_id
            )
            .order_by(LeaveBalance.accrual_year.desc(), LeaveBalance.created_at.asc())
        )

        if scope.only_user_id is not None:
            stmt = stmt.where(LeaveBalance.employee_user_id == scope.only_user_id)
        elif scope.include_direct_reports_of is not None:
            stmt = stmt.where(
                or_(
                    User.department_id == scope.department_id,
                    EmployeeProfile.manager_user_id == scope.include_direct_reports_of,
                    LeaveBalance.employee_user_id == actor.id,
                )
            )
        elif scope.department_id is not None:
            stmt = stmt.where(User.department_id == scope.department_id)

        if employee_user_id is not None:
            stmt = stmt.where(LeaveBalance.employee_user_id == employee_user_id)
        if accrual_year is not None:
            stmt = stmt.where(LeaveBalance.accrual_year == accrual_year)
        if leave_type_id is not None:
            stmt = stmt.where(LeaveBalance.leave_type_id == leave_type_id)

        rows = db.execute(stmt.offset(offset).limit(limit)).scalars().all()
        return [self._balance_to_read(row) for row in rows]

    def list_leave_balance_ledger(
        self,
        db: Session,
        *,
        actor: CurrentUser,
        balance_id: uuid.UUID,
    ) -> list[LeaveBalanceLedgerRead]:
        """List immutable ledger movements for a balance (strictly hr_officer or owner)."""
        assert_can_access_hr_domain(actor)
        balance = db.execute(
            select(LeaveBalance).where(LeaveBalance.id == balance_id)
        ).scalar_one_or_none()
        if balance is None:
            if actor.role != Role.HR_OFFICER:
                raise ForbiddenError(
                    "Only hr_officer or the employee owner can view detailed "
                    "leave balance ledger entries.",
                    error_code="SCOPE_FORBIDDEN",
                )
            raise NotFoundError(
                "Leave balance not found.",
                error_code="LEAVE_BALANCE_NOT_FOUND",
            )

        assert_can_read_leave_balance_ledger(
            actor, employee_user_id=balance.employee_user_id
        )
        rows = (
            db.execute(
                select(LeaveBalanceLedger)
                .where(LeaveBalanceLedger.balance_id == balance.id)
                .order_by(LeaveBalanceLedger.created_at.asc())
            )
            .scalars()
            .all()
        )
        return [LeaveBalanceLedgerRead.model_validate(row) for row in rows]
