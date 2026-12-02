"""Strict Pydantic v2 schemas for Phase 6 Step 2B HR profiles, calendars, policies, and balances.

All input schemas enforce extra='forbid', reject float/bool values for Decimal day fields,
and strictly exclude salary, IBAN, TCKN, and medical data.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.types import quantize_decimal, to_strict_decimal
from app.models.hr import (
    AccrualMode,
    EmploymentStatus,
    LeaveApprovalEventType,
    LeaveBalanceLedgerEntryType,
    LeaveRequestStatus,
)
from app.models.user import Role

_CODE_RE = re.compile(r"^[A-Z0-9_-]{2,32}$")
_POLICY_CODE_RE = re.compile(r"^[A-Z0-9_-]{2,64}$")
_VALID_HOLIDAY_FRACTIONS = frozenset({Decimal("0.50"), Decimal("1.00")})


def _normalize_code(raw: str, *, pattern: re.Pattern[str], label: str) -> str:
    cleaned = raw.strip().upper()
    if not pattern.fullmatch(cleaned):
        raise ValueError(
            f"{label} must contain only uppercase letters, digits, '_' or '-' "
            "and meet length constraints."
        )
    return cleaned


def _validate_non_empty_text(raw: str, *, min_len: int, label: str) -> str:
    cleaned = raw.strip()
    if len(cleaned) < min_len:
        raise ValueError(f"{label} must be at least {min_len} non-whitespace characters.")
    return cleaned


def _parse_strict_days(value: Any, *, field_name: str) -> Decimal:
    if isinstance(value, (bool, float)):
        raise ValueError(
            f"{field_name} must be an exact Decimal, int, or numeric string (not float/bool)."
        )
    try:
        dec = to_strict_decimal(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid numeric value for {field_name}.") from exc
    return quantize_decimal(dec, 2)


def _validate_weekend_days_list(days: list[int]) -> list[int]:
    unique: set[int] = set()
    for item in days:
        if isinstance(item, bool) or not isinstance(item, int) or item < 0 or item > 6:
            raise ValueError("Weekend days must be integers between 0 (Mon) and 6 (Sun).")
        unique.add(item)
    if len(unique) >= 7:
        raise ValueError("Work calendar must include at least one working weekday.")
    return sorted(unique)


# ---------------------------------------------------------------------------
# Work Calendar & Public Holiday Schemas
# ---------------------------------------------------------------------------


class WorkCalendarCreateRequest(BaseModel):
    """Input payload for creating a configurable workweek calendar."""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=2, max_length=32)
    name: str = Field(min_length=2, max_length=120)
    weekend_days: list[int] = Field(default_factory=lambda: [5, 6])
    is_default: bool = False
    is_active: bool = True

    @field_validator("code")
    @classmethod
    def _clean_code(cls, value: str) -> str:
        return _normalize_code(value, pattern=_CODE_RE, label="Calendar code")

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        return _validate_non_empty_text(value, min_len=2, label="Calendar name")

    @field_validator("weekend_days")
    @classmethod
    def _clean_weekend_days(cls, value: list[int]) -> list[int]:
        return _validate_weekend_days_list(value)

    @model_validator(mode="after")
    def _default_must_be_active(self) -> WorkCalendarCreateRequest:
        if self.is_default and not self.is_active:
            raise ValueError("Default work calendar must be active.")
        return self


class WorkCalendarUpdateRequest(BaseModel):
    """Input payload for updating a workweek calendar."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=2, max_length=120)
    weekend_days: list[int] | None = None
    is_default: bool | None = None
    is_active: bool | None = None
    reason: str = Field(min_length=3, max_length=500)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_non_empty_text(value, min_len=2, label="Calendar name")

    @field_validator("weekend_days")
    @classmethod
    def _clean_weekend_days(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return None
        return _validate_weekend_days_list(value)

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        return _validate_non_empty_text(value, min_len=3, label="Reason")


class WorkCalendarRead(BaseModel):
    """Read projection of a configurable workweek calendar."""

    code: str
    name: str
    weekend_days: list[int]
    is_default: bool
    is_active: bool
    created_at: datetime
    updated_at: datetime


class PublicHolidayCreateRequest(BaseModel):
    """Input payload for adding a full-day (1.00) or half-day (0.50) public holiday."""

    model_config = ConfigDict(extra="forbid")

    calendar_code: str = Field(min_length=2, max_length=32)
    holiday_date: date
    name: str = Field(min_length=2, max_length=120)
    day_fraction: Decimal = Decimal("1.00")
    is_active: bool = True

    @field_validator("calendar_code")
    @classmethod
    def _clean_calendar_code(cls, value: str) -> str:
        return _normalize_code(value, pattern=_CODE_RE, label="Calendar code")

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        return _validate_non_empty_text(value, min_len=2, label="Holiday name")

    @field_validator("day_fraction", mode="before")
    @classmethod
    def _clean_fraction(cls, value: Any) -> Decimal:
        dec = _parse_strict_days(value, field_name="day_fraction")
        if dec not in _VALID_HOLIDAY_FRACTIONS:
            raise ValueError("day_fraction must be exactly 0.50 or 1.00.")
        return dec


class PublicHolidayUpdateRequest(BaseModel):
    """Input payload for modifying or soft-deactivating a public holiday."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=2, max_length=120)
    day_fraction: Decimal | None = None
    is_active: bool | None = None
    reason: str = Field(min_length=3, max_length=500)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_non_empty_text(value, min_len=2, label="Holiday name")

    @field_validator("day_fraction", mode="before")
    @classmethod
    def _clean_fraction(cls, value: Any) -> Decimal | None:
        if value is None:
            return None
        dec = _parse_strict_days(value, field_name="day_fraction")
        if dec not in _VALID_HOLIDAY_FRACTIONS:
            raise ValueError("day_fraction must be exactly 0.50 or 1.00.")
        return dec

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        return _validate_non_empty_text(value, min_len=3, label="Reason")


class PublicHolidayRead(BaseModel):
    """Read projection of a public holiday entry."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    calendar_code: str
    holiday_date: date
    name: str
    day_fraction: Decimal
    is_active: bool
    created_at: datetime
    updated_at: datetime


class WorkingDayPreviewRequest(BaseModel):
    """Input payload for deterministic working-day calculation preview."""

    model_config = ConfigDict(extra="forbid")

    calendar_code: str = Field(min_length=2, max_length=32)
    start_date: date
    end_date: date
    leave_type_id: uuid.UUID | None = None
    start_half_day: bool = False
    end_half_day: bool = False

    @field_validator("calendar_code")
    @classmethod
    def _clean_calendar_code(cls, value: str) -> str:
        return _normalize_code(value, pattern=_CODE_RE, label="Calendar code")


class WorkingDayPreviewRead(BaseModel):
    """Deterministic working-day breakdown and frozen calendar snapshot."""

    calendar_code: str
    start_date: date
    end_date: date
    start_half_day: bool
    end_half_day: bool
    requested_days: Decimal
    weekend_dates: list[date]
    full_holiday_dates: list[date]
    half_holiday_dates: list[date]
    snapshot: dict[str, Any]
    snapshot_json: str


# ---------------------------------------------------------------------------
# Employee HR Profile Schemas
# ---------------------------------------------------------------------------


class EmployeeProfileCreateRequest(BaseModel):
    """Input payload for creating a 1:1 HR profile linked to an existing User."""

    model_config = ConfigDict(extra="forbid")

    user_id: uuid.UUID
    employee_number: str = Field(min_length=2, max_length=32)
    manager_user_id: uuid.UUID | None = None
    calendar_code: str = Field(min_length=2, max_length=32)
    job_title: str = Field(min_length=2, max_length=120)
    employment_status: EmploymentStatus = EmploymentStatus.ACTIVE
    hire_date: date
    termination_date: date | None = None

    @field_validator("employee_number")
    @classmethod
    def _clean_emp_number(cls, value: str) -> str:
        return _normalize_code(value, pattern=_CODE_RE, label="Employee number")

    @field_validator("calendar_code")
    @classmethod
    def _clean_cal_code(cls, value: str) -> str:
        return _normalize_code(value, pattern=_CODE_RE, label="Calendar code")

    @field_validator("job_title")
    @classmethod
    def _clean_job_title(cls, value: str) -> str:
        return _validate_non_empty_text(value, min_len=2, label="Job title")

    @model_validator(mode="after")
    def _validate_invariants(self) -> EmployeeProfileCreateRequest:
        if self.manager_user_id is not None and self.manager_user_id == self.user_id:
            raise ValueError("An employee cannot be their own manager.")
        if self.termination_date is not None and self.termination_date < self.hire_date:
            raise ValueError("termination_date cannot precede hire_date.")
        if (
            self.employment_status == EmploymentStatus.TERMINATED
            and self.termination_date is None
        ):
            raise ValueError("TERMINATED employment status requires termination_date.")
        if (
            self.employment_status != EmploymentStatus.TERMINATED
            and self.termination_date is not None
        ):
            raise ValueError(
                "termination_date can only be set when employment_status is TERMINATED."
            )
        return self


class EmployeeProfileUpdateRequest(BaseModel):
    """Input payload for hr_officer-only optimistic-locked HR profile updates."""

    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    manager_user_id: uuid.UUID | None = None
    clear_manager: bool = False
    calendar_code: str | None = Field(default=None, min_length=2, max_length=32)
    job_title: str | None = Field(default=None, min_length=2, max_length=120)
    employment_status: EmploymentStatus | None = None
    hire_date: date | None = None
    termination_date: date | None = None
    clear_termination_date: bool = False
    reason: str = Field(min_length=3, max_length=500)

    @field_validator("calendar_code")
    @classmethod
    def _clean_cal_code(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _normalize_code(value, pattern=_CODE_RE, label="Calendar code")

    @field_validator("job_title")
    @classmethod
    def _clean_job_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_non_empty_text(value, min_len=2, label="Job title")

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        return _validate_non_empty_text(value, min_len=3, label="Reason")

    @model_validator(mode="after")
    def _validate_clear_flags(self) -> EmployeeProfileUpdateRequest:
        if self.clear_manager and self.manager_user_id is not None:
            raise ValueError("Cannot set both clear_manager=True and manager_user_id.")
        if self.clear_termination_date and self.termination_date is not None:
            raise ValueError(
                "Cannot set both clear_termination_date=True and termination_date."
            )
        return self


class EmployeeProfileRead(BaseModel):
    """Role-projected read view of an employee HR profile joined with identity basics."""

    id: uuid.UUID
    user_id: uuid.UUID
    email: str
    full_name: str
    role: Role
    department_id: uuid.UUID
    employee_number: str
    manager_user_id: uuid.UUID | None
    calendar_code: str
    job_title: str
    employment_status: EmploymentStatus
    hire_date: date | None
    termination_date: date | None
    is_restricted_view: bool
    version: int
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------------------------
# Leave Type & Versioned Leave Policy Schemas
# ---------------------------------------------------------------------------


class LeaveTypeCreateRequest(BaseModel):
    """Input payload for defining a configurable leave type."""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=2, max_length=32)
    name_tr: str = Field(min_length=2, max_length=120)
    name_en: str = Field(min_length=2, max_length=120)
    is_paid: bool = True
    deducts_from_balance: bool = True
    requires_second_approval: bool = False
    second_approval_role: Role | None = None
    allow_half_day: bool = True
    min_notice_days: int = Field(default=0, ge=0, le=365)
    max_consecutive_days: int | None = Field(default=None, ge=1, le=366)
    is_active: bool = True

    @field_validator("code")
    @classmethod
    def _clean_code(cls, value: str) -> str:
        return _normalize_code(value, pattern=_CODE_RE, label="Leave type code")

    @field_validator("name_tr")
    @classmethod
    def _clean_name_tr(cls, value: str) -> str:
        return _validate_non_empty_text(value, min_len=2, label="name_tr")

    @field_validator("name_en")
    @classmethod
    def _clean_name_en(cls, value: str) -> str:
        return _validate_non_empty_text(value, min_len=2, label="name_en")

    @model_validator(mode="after")
    def _validate_second_approval(self) -> LeaveTypeCreateRequest:
        if self.requires_second_approval:
            if self.second_approval_role is None:
                self.second_approval_role = Role.HR_OFFICER
            elif self.second_approval_role != Role.HR_OFFICER:
                raise ValueError("second_approval_role must be 'hr_officer'.")
        else:
            if self.second_approval_role is not None:
                raise ValueError(
                    "second_approval_role must be omitted when requires_second_approval is False."
                )
        return self


class LeaveTypeUpdateRequest(BaseModel):
    """Input payload for optimistic-locked leave type updates (soft deactivate only)."""

    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    name_tr: str | None = Field(default=None, min_length=2, max_length=120)
    name_en: str | None = Field(default=None, min_length=2, max_length=120)
    is_paid: bool | None = None
    deducts_from_balance: bool | None = None
    requires_second_approval: bool | None = None
    second_approval_role: Role | None = None
    allow_half_day: bool | None = None
    min_notice_days: int | None = Field(default=None, ge=0, le=365)
    max_consecutive_days: int | None = Field(default=None, ge=1, le=366)
    clear_max_consecutive_days: bool = False
    is_active: bool | None = None
    reason: str = Field(min_length=3, max_length=500)

    @field_validator("name_tr")
    @classmethod
    def _clean_name_tr(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_non_empty_text(value, min_len=2, label="name_tr")

    @field_validator("name_en")
    @classmethod
    def _clean_name_en(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_non_empty_text(value, min_len=2, label="name_en")

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        return _validate_non_empty_text(value, min_len=3, label="Reason")

    @model_validator(mode="after")
    def _validate_flags(self) -> LeaveTypeUpdateRequest:
        if self.clear_max_consecutive_days and self.max_consecutive_days is not None:
            raise ValueError(
                "Cannot set both clear_max_consecutive_days=True and max_consecutive_days."
            )
        if (
            self.second_approval_role is not None
            and self.second_approval_role != Role.HR_OFFICER
        ):
            raise ValueError("second_approval_role must be 'hr_officer'.")
        return self


class LeaveTypeRead(BaseModel):
    """Read projection of a leave type definition."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name_tr: str
    name_en: str
    is_paid: bool
    deducts_from_balance: bool
    requires_second_approval: bool
    second_approval_role: str | None
    allow_half_day: bool
    min_notice_days: int
    max_consecutive_days: int | None
    is_active: bool
    version: int
    created_at: datetime
    updated_at: datetime


class LeavePolicyCreateRequest(BaseModel):
    """Input payload for creating version 1 of a configurable leave accrual policy."""

    model_config = ConfigDict(extra="forbid")

    policy_code: str = Field(min_length=2, max_length=64)
    leave_type_id: uuid.UUID
    min_tenure_months: int = Field(default=0, ge=0, le=1200)
    max_tenure_months: int | None = Field(default=None, ge=1, le=1200)
    annual_entitlement_days: Decimal
    carryover_cap_days: Decimal | None = None
    accrual_mode: AccrualMode = AccrualMode.ANNUAL_GRANT
    effective_from: date
    effective_to: date | None = None
    is_active: bool = True
    reason: str = Field(min_length=3, max_length=500)

    @field_validator("policy_code")
    @classmethod
    def _clean_policy_code(cls, value: str) -> str:
        return _normalize_code(value, pattern=_POLICY_CODE_RE, label="Policy code")

    @field_validator("annual_entitlement_days", mode="before")
    @classmethod
    def _clean_entitlement(cls, value: Any) -> Decimal:
        dec = _parse_strict_days(value, field_name="annual_entitlement_days")
        if dec < Decimal("0.00"):
            raise ValueError("annual_entitlement_days cannot be negative.")
        return dec

    @field_validator("carryover_cap_days", mode="before")
    @classmethod
    def _clean_carryover(cls, value: Any) -> Decimal | None:
        if value is None:
            return None
        dec = _parse_strict_days(value, field_name="carryover_cap_days")
        if dec < Decimal("0.00"):
            raise ValueError("carryover_cap_days cannot be negative.")
        return dec

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        return _validate_non_empty_text(value, min_len=3, label="Reason")

    @model_validator(mode="after")
    def _validate_ranges(self) -> LeavePolicyCreateRequest:
        if (
            self.max_tenure_months is not None
            and self.max_tenure_months <= self.min_tenure_months
        ):
            raise ValueError("max_tenure_months must be greater than min_tenure_months.")
        if self.effective_to is not None and self.effective_to < self.effective_from:
            raise ValueError("effective_to cannot precede effective_from.")
        return self


class LeavePolicyNewVersionRequest(BaseModel):
    """Input payload for publishing a new immutable version of an existing leave policy."""

    model_config = ConfigDict(extra="forbid")

    min_tenure_months: int = Field(default=0, ge=0, le=1200)
    max_tenure_months: int | None = Field(default=None, ge=1, le=1200)
    annual_entitlement_days: Decimal
    carryover_cap_days: Decimal | None = None
    accrual_mode: AccrualMode = AccrualMode.ANNUAL_GRANT
    effective_from: date
    effective_to: date | None = None
    is_active: bool = True
    close_previous_version: bool = True
    reason: str = Field(min_length=3, max_length=500)

    @field_validator("annual_entitlement_days", mode="before")
    @classmethod
    def _clean_entitlement(cls, value: Any) -> Decimal:
        dec = _parse_strict_days(value, field_name="annual_entitlement_days")
        if dec < Decimal("0.00"):
            raise ValueError("annual_entitlement_days cannot be negative.")
        return dec

    @field_validator("carryover_cap_days", mode="before")
    @classmethod
    def _clean_carryover(cls, value: Any) -> Decimal | None:
        if value is None:
            return None
        dec = _parse_strict_days(value, field_name="carryover_cap_days")
        if dec < Decimal("0.00"):
            raise ValueError("carryover_cap_days cannot be negative.")
        return dec

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        return _validate_non_empty_text(value, min_len=3, label="Reason")

    @model_validator(mode="after")
    def _validate_ranges(self) -> LeavePolicyNewVersionRequest:
        if (
            self.max_tenure_months is not None
            and self.max_tenure_months <= self.min_tenure_months
        ):
            raise ValueError("max_tenure_months must be greater than min_tenure_months.")
        if self.effective_to is not None and self.effective_to < self.effective_from:
            raise ValueError("effective_to cannot precede effective_from.")
        return self


class LeavePolicyRead(BaseModel):
    """Read projection of one versioned leave accrual policy."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    policy_code: str
    version: int
    leave_type_id: uuid.UUID
    min_tenure_months: int
    max_tenure_months: int | None
    annual_entitlement_days: Decimal
    carryover_cap_days: Decimal | None
    accrual_mode: AccrualMode
    effective_from: date
    effective_to: date | None
    is_active: bool
    created_by_user_id: uuid.UUID
    created_at: datetime
    updated_at: datetime


class LeavePolicyDeactivateRequest(BaseModel):
    """Input payload for soft-deactivating a leave policy version."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=3, max_length=500)

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        return _validate_non_empty_text(value, min_len=3, label="Reason")


class LeaveEntitlementPreviewRequest(BaseModel):
    """Input payload for deterministic tenure & policy entitlement preview."""

    model_config = ConfigDict(extra="forbid")

    employee_user_id: uuid.UUID
    leave_type_id: uuid.UUID
    as_of_date: date
    prior_unused_days: Decimal = Decimal("0.00")
    active_months_in_year: int | None = Field(default=None, ge=0, le=12)

    @field_validator("prior_unused_days", mode="before")
    @classmethod
    def _clean_prior_unused(cls, value: Any) -> Decimal:
        dec = _parse_strict_days(value, field_name="prior_unused_days")
        if dec < Decimal("0.00"):
            raise ValueError("prior_unused_days cannot be negative.")
        return dec


# ---------------------------------------------------------------------------
# Entitlement Preview, Accrual Grant & Leave Balance Schemas
# ---------------------------------------------------------------------------


class LeaveEntitlementPreviewRead(BaseModel):
    """Deterministic tenure and policy entitlement preview for an employee."""

    employee_user_id: uuid.UUID
    leave_type_id: uuid.UUID
    as_of_date: date
    completed_tenure_months: int
    matched_policy_code: str
    matched_policy_version: int
    accrual_mode: AccrualMode
    entitled_days: Decimal
    carryover_applied_days: Decimal
    carryover_forfeited_days: Decimal


class LeaveAccrualRunRequest(BaseModel):
    """Input payload for hr_officer-only idempotent annual/prorata leave accrual grant."""

    model_config = ConfigDict(extra="forbid")

    employee_user_id: uuid.UUID
    leave_type_id: uuid.UUID
    accrual_year: int = Field(ge=2000, le=2200)
    as_of_date: date
    prior_unused_days: Decimal = Decimal("0.00")
    active_months_in_year: int | None = Field(default=None, ge=0, le=12)
    reason: str = Field(min_length=3, max_length=500)

    @field_validator("prior_unused_days", mode="before")
    @classmethod
    def _clean_prior_unused(cls, value: Any) -> Decimal:
        dec = _parse_strict_days(value, field_name="prior_unused_days")
        if dec < Decimal("0.00"):
            raise ValueError("prior_unused_days cannot be negative.")
        return dec

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        return _validate_non_empty_text(value, min_len=3, label="Reason")


class LeaveBalanceAdjustRequest(BaseModel):
    """Input payload for hr_officer-only audited manual balance adjustment."""

    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    delta_days: Decimal
    reason: str = Field(min_length=3, max_length=500)

    @field_validator("delta_days", mode="before")
    @classmethod
    def _clean_delta(cls, value: Any) -> Decimal:
        dec = _parse_strict_days(value, field_name="delta_days")
        if dec == Decimal("0.00"):
            raise ValueError("delta_days cannot be zero.")
        return dec

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        return _validate_non_empty_text(value, min_len=3, label="Reason")


class LeaveBalanceRead(BaseModel):
    """Exact Decimal read projection of an employee leave balance."""

    id: uuid.UUID
    employee_user_id: uuid.UUID
    leave_type_id: uuid.UUID
    accrual_year: int
    entitled_days: Decimal
    carryover_days: Decimal
    adjustment_days: Decimal
    pending_days: Decimal
    used_days: Decimal
    available_days: Decimal
    version: int
    created_at: datetime
    updated_at: datetime


class LeaveBalanceLedgerRead(BaseModel):
    """Read projection of an immutable leave balance ledger entry."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    balance_id: uuid.UUID
    leave_request_id: uuid.UUID | None
    entry_type: LeaveBalanceLedgerEntryType
    delta_entitled: Decimal
    delta_carryover: Decimal
    delta_adjustment: Decimal
    delta_pending: Decimal
    delta_used: Decimal
    actor_id: uuid.UUID | None
    actor_role: str | None
    audit_log_id: uuid.UUID
    reason_safe: str
    created_at: datetime


# ---------------------------------------------------------------------------
# Phase 6 Step 2C: Leave Request & Approval Workflow Schemas
# ---------------------------------------------------------------------------


class LeaveDecisionAction(StrEnum):
    """Permitted human approval decision actions on a pending leave request."""

    APPROVE = "APPROVE"
    REJECT = "REJECT"
    REQUEST_REVISION = "REQUEST_REVISION"


class LeaveRequestCreateRequest(BaseModel):
    """Input payload for creating a DRAFT leave request (strictly extra='forbid')."""

    model_config = ConfigDict(extra="forbid")

    leave_type_id: uuid.UUID
    start_date: date
    end_date: date
    start_half_day: bool = False
    end_half_day: bool = False
    reason: str = Field(default="", max_length=1000)

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def _validate_dates(self) -> LeaveRequestCreateRequest:
        if self.end_date < self.start_date:
            raise ValueError("end_date cannot precede start_date.")
        if self.start_date.year != self.end_date.year:
            raise ValueError(
                "Leave requests cannot span across calendar years; "
                "submit separate requests per year."
            )
        if self.start_date == self.end_date and self.start_half_day and self.end_half_day:
            raise ValueError(
                "Cannot set both start_half_day and end_half_day on a single-day request."
            )
        return self


class LeaveRequestUpdateRequest(BaseModel):
    """Input payload for editing a DRAFT or NEEDS_REVISION leave request."""

    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    leave_type_id: uuid.UUID | None = None
    start_date: date | None = None
    end_date: date | None = None
    start_half_day: bool | None = None
    end_half_day: bool | None = None
    reason: str | None = Field(default=None, max_length=1000)

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None


class LeaveRequestSubmitRequest(BaseModel):
    """Input payload for submitting a DRAFT or NEEDS_REVISION leave request."""

    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)


class LeaveRequestDecisionRequest(BaseModel):
    """Input payload for manager or hr_officer approval decision."""

    model_config = ConfigDict(extra="forbid")

    decision: LeaveDecisionAction
    expected_version: int = Field(ge=1)
    comment: str | None = Field(default=None, max_length=1000)

    @field_validator("comment")
    @classmethod
    def _clean_comment(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned if cleaned else None

    @model_validator(mode="after")
    def _require_comment_for_reject_or_revision(self) -> LeaveRequestDecisionRequest:
        if self.decision in {
            LeaveDecisionAction.REJECT,
            LeaveDecisionAction.REQUEST_REVISION,
        } and (self.comment is None or len(self.comment) < 3):
            raise ValueError(
                "A comment of at least 3 characters is required when rejecting "
                "or requesting revision."
            )
        return self


class LeaveRequestCancelRequest(BaseModel):
    """Input payload for cancelling a leave request with optimistic lock and reason."""

    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=3, max_length=1000)

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        return _validate_non_empty_text(value, min_len=3, label="Reason")


class LeaveRequestRead(BaseModel):
    """Read projection of a leave request with frozen working-day snapshot."""

    id: uuid.UUID
    request_number: str
    employee_user_id: uuid.UUID
    department_id: uuid.UUID
    leave_type_id: uuid.UUID
    accrual_year: int
    start_date: date
    end_date: date
    start_half_day: bool
    end_half_day: bool
    requested_days: Decimal
    calendar_snapshot: dict[str, Any]
    status: LeaveRequestStatus
    current_approver_role: str | None
    current_approver_user_id: uuid.UUID | None
    reason_safe: str
    version: int
    submitted_at: datetime | None
    finalized_at: datetime | None
    created_at: datetime
    updated_at: datetime


class LeaveCancelResultRead(BaseModel):
    """Result of cancelling a leave request including explicit balance refund status."""

    leave_request: LeaveRequestRead
    balance_released_days: Decimal
    balance_refunded_days: Decimal
    balance_refunded: bool


class LeaveApprovalEventRead(BaseModel):
    """Read projection of an immutable leave approval event."""

    id: uuid.UUID
    leave_request_id: uuid.UUID
    event_type: LeaveApprovalEventType
    from_status: LeaveRequestStatus | None
    to_status: LeaveRequestStatus
    actor_id: uuid.UUID
    actor_role: str
    audit_log_id: uuid.UUID
    comment_safe: str | None
    metadata: dict[str, Any]
    created_at: datetime
