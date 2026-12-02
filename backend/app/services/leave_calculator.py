"""Pure deterministic working-day, tenure, leave entitlement, and balance math engine.

Zero database, HTTP, or AI dependencies. Strictly uses Python Decimal (never float)
and configurable versioned policy rules without hardcoded statutory assumptions.
"""

from __future__ import annotations

import calendar
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from app.core.exceptions import ValidationDomainError
from app.core.types import quantize_decimal, to_strict_decimal
from app.models.hr import AccrualMode
from app.services.audit_service import canonical_json

_ZERO = Decimal("0.00")
_HALF = Decimal("0.50")
_ONE = Decimal("1.00")
_VALID_HOLIDAY_FRACTIONS = frozenset({_HALF, _ONE})


def _strict_days(value: Decimal | str | int, *, field_name: str) -> Decimal:
    """Validate and quantize a day value to 2 decimal places while strictly forbidding float."""
    if isinstance(value, (bool, float)):
        raise ValidationDomainError(
            f"{field_name} must be an exact Decimal, int, or numeric string (not float/bool).",
            error_code="INVALID_DECIMAL_INPUT",
        )
    try:
        dec = to_strict_decimal(value)
    except (TypeError, ValueError) as exc:
        raise ValidationDomainError(
            f"Invalid numeric value for {field_name}.",
            error_code="INVALID_DECIMAL_INPUT",
        ) from exc
    return quantize_decimal(dec, 2)


@dataclass(frozen=True)
class HolidaySpec:
    """Pure specification of a single active public holiday."""

    holiday_date: date
    name: str
    day_fraction: Decimal = _ONE

    def __post_init__(self) -> None:
        frac = _strict_days(self.day_fraction, field_name="day_fraction")
        if frac not in _VALID_HOLIDAY_FRACTIONS:
            raise ValidationDomainError(
                "Holiday day_fraction must be exactly 0.50 or 1.00.",
                error_code="INVALID_HOLIDAY_FRACTION",
            )
        object.__setattr__(self, "day_fraction", frac)


@dataclass(frozen=True)
class WorkCalendarSpec:
    """Pure specification of configurable weekend weekdays (0=Mon..6=Sun) and holidays."""

    code: str
    weekend_days: frozenset[int] = frozenset({5, 6})
    holidays: tuple[HolidaySpec, ...] = ()

    def __post_init__(self) -> None:
        if not self.code.strip():
            raise ValidationDomainError(
                "Work calendar code cannot be empty.",
                error_code="INVALID_WORK_CALENDAR",
            )
        for day in self.weekend_days:
            if isinstance(day, bool) or not isinstance(day, int) or day < 0 or day > 6:
                raise ValidationDomainError(
                    "Weekend weekday values must be integers between 0 (Mon) and 6 (Sun).",
                    error_code="INVALID_WORK_CALENDAR",
                )
        if len(self.weekend_days) >= 7:
            raise ValidationDomainError(
                "Work calendar must include at least one working weekday.",
                error_code="INVALID_WORK_CALENDAR",
            )
        seen_dates: set[date] = set()
        for holiday in self.holidays:
            if holiday.holiday_date in seen_dates:
                iso_day = holiday.holiday_date.isoformat()
                raise ValidationDomainError(
                    f"Duplicate public holiday date in calendar: {iso_day}.",
                    error_code="DUPLICATE_PUBLIC_HOLIDAY",
                )
            seen_dates.add(holiday.holiday_date)


@dataclass(frozen=True)
class WorkingDayBreakdown:
    """Deterministic working-day computation result with frozen JSON snapshot."""

    calendar_code: str
    start_date: date
    end_date: date
    start_half_day: bool
    end_half_day: bool
    requested_days: Decimal
    weekend_dates: tuple[date, ...]
    full_holiday_dates: tuple[date, ...]
    half_holiday_dates: tuple[date, ...]
    snapshot_dict: dict[str, Any]
    snapshot_json: str


@dataclass(frozen=True)
class LeavePolicyRuleSpec:
    """Pure specification of one versioned leave accrual policy rule."""

    policy_code: str
    version: int
    min_tenure_months: int
    max_tenure_months: int | None
    annual_entitlement_days: Decimal
    carryover_cap_days: Decimal | None
    accrual_mode: AccrualMode
    effective_from: date
    effective_to: date | None = None

    def __post_init__(self) -> None:
        if not self.policy_code.strip():
            raise ValidationDomainError(
                "Leave policy code cannot be empty.",
                error_code="INVALID_LEAVE_POLICY",
            )
        if self.version < 1:
            raise ValidationDomainError(
                "Leave policy version must be >= 1.",
                error_code="INVALID_LEAVE_POLICY",
            )
        if self.min_tenure_months < 0:
            raise ValidationDomainError(
                "min_tenure_months must be >= 0.",
                error_code="INVALID_LEAVE_POLICY",
            )
        if (
            self.max_tenure_months is not None
            and self.max_tenure_months <= self.min_tenure_months
        ):
            raise ValidationDomainError(
                "max_tenure_months must be greater than min_tenure_months.",
                error_code="INVALID_LEAVE_POLICY",
            )
        if self.effective_to is not None and self.effective_to < self.effective_from:
            raise ValidationDomainError(
                "effective_to cannot precede effective_from.",
                error_code="INVALID_LEAVE_POLICY",
            )
        entitled = _strict_days(
            self.annual_entitlement_days, field_name="annual_entitlement_days"
        )
        if entitled < _ZERO:
            raise ValidationDomainError(
                "annual_entitlement_days cannot be negative.",
                error_code="INVALID_LEAVE_POLICY",
            )
        object.__setattr__(self, "annual_entitlement_days", entitled)
        if self.carryover_cap_days is not None:
            cap = _strict_days(self.carryover_cap_days, field_name="carryover_cap_days")
            if cap < _ZERO:
                raise ValidationDomainError(
                    "carryover_cap_days cannot be negative.",
                    error_code="INVALID_LEAVE_POLICY",
                )
            object.__setattr__(self, "carryover_cap_days", cap)


@dataclass(frozen=True)
class AccrualCalculationResult:
    """Deterministic result of tenure, policy match, entitlement, and carryover math."""

    as_of_date: date
    completed_tenure_months: int
    matched_policy_code: str
    matched_policy_version: int
    accrual_mode: AccrualMode
    entitled_days: Decimal
    carryover_applied_days: Decimal
    carryover_forfeited_days: Decimal


def parse_weekend_days_json(raw_json: str) -> frozenset[int]:
    """Parse and validate a JSON array of ISO weekday indices (0=Mon..6=Sun)."""
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValidationDomainError(
            "weekend_days_json is not valid JSON.",
            error_code="INVALID_WORK_CALENDAR",
        ) from exc
    if not isinstance(parsed, list):
        raise ValidationDomainError(
            "weekend_days_json must be a JSON array of integers 0..6.",
            error_code="INVALID_WORK_CALENDAR",
        )
    days: set[int] = set()
    for item in parsed:
        if isinstance(item, bool) or not isinstance(item, int) or item < 0 or item > 6:
            raise ValidationDomainError(
                "Each weekend day must be an integer between 0 (Mon) and 6 (Sun).",
                error_code="INVALID_WORK_CALENDAR",
            )
        days.add(item)
    if len(days) >= 7:
        raise ValidationDomainError(
            "Work calendar cannot mark all 7 days as weekend.",
            error_code="INVALID_WORK_CALENDAR",
        )
    return frozenset(days)


def calculate_working_days(
    *,
    start_date: date,
    end_date: date,
    calendar_spec: WorkCalendarSpec,
    allow_half_day: bool = True,
    start_half_day: bool = False,
    end_half_day: bool = False,
) -> WorkingDayBreakdown:
    """Compute exact working days and freeze a reproducible calendar snapshot.

    Rules enforced:
    - end_date >= start_date
    - Single calendar year only in v1 (start_date.year == end_date.year)
    - Configurable weekend days, full-day holidays (1.00), and half-day holidays (0.50)
    - Optional start/end half-day leave when allow_half_day=True
    - Rejects date ranges yielding 0.00 working days
    """
    if end_date < start_date:
        raise ValidationDomainError(
            "Leave end_date cannot precede start_date.",
            error_code="INVALID_DATE_RANGE",
        )
    if start_date.year != end_date.year:
        raise ValidationDomainError(
            "Leave requests cannot span across calendar years; submit one request per year.",
            error_code="CROSS_YEAR_LEAVE_NOT_ALLOWED",
        )
    if (start_half_day or end_half_day) and not allow_half_day:
        raise ValidationDomainError(
            "Half-day leave is not permitted for this leave type.",
            error_code="HALF_DAY_NOT_ALLOWED",
        )
    if start_date == end_date and start_half_day and end_half_day:
        raise ValidationDomainError(
            "Cannot set both start_half_day and end_half_day on a single-day leave request.",
            error_code="INVALID_HALF_DAY_COMBINATION",
        )

    holiday_map: dict[date, HolidaySpec] = {
        h.holiday_date: h for h in calendar_spec.holidays
    }
    weekend_dates: list[date] = []
    full_holiday_dates: list[date] = []
    half_holiday_dates: list[date] = []
    applied_holidays: list[dict[str, str]] = []

    total = _ZERO
    cursor = start_date
    while cursor <= end_date:
        if cursor.weekday() in calendar_spec.weekend_days:
            weekend_dates.append(cursor)
            day_weight = _ZERO
        else:
            hol = holiday_map.get(cursor)
            if hol is not None:
                applied_holidays.append(
                    {
                        "date": hol.holiday_date.isoformat(),
                        "name": hol.name,
                        "day_fraction": str(hol.day_fraction),
                    }
                )
                if hol.day_fraction == _ONE:
                    full_holiday_dates.append(cursor)
                    day_weight = _ZERO
                else:
                    # Half-day public holiday leaves 0.50 working day
                    half_holiday_dates.append(cursor)
                    day_weight = _HALF
            else:
                day_weight = _ONE

        if day_weight > _ZERO:
            if start_date == end_date:
                if start_half_day or end_half_day:
                    day_weight = min(day_weight, _HALF)
            else:
                if cursor == start_date and start_half_day:
                    day_weight = min(day_weight, _HALF)
                if cursor == end_date and end_half_day:
                    day_weight = min(day_weight, _HALF)

        total += day_weight
        cursor += timedelta(days=1)

    requested_days = quantize_decimal(total, 2)
    if requested_days <= _ZERO:
        raise ValidationDomainError(
            "Selected date range contains zero working days.",
            error_code="ZERO_WORKING_DAYS",
        )

    snapshot_dict: dict[str, Any] = {
        "schema_version": 1,
        "calendar_code": calendar_spec.code,
        "weekend_days": sorted(calendar_spec.weekend_days),
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "start_half_day": start_half_day,
        "end_half_day": end_half_day,
        "holidays_applied": applied_holidays,
        "computed_working_days": str(requested_days),
    }
    return WorkingDayBreakdown(
        calendar_code=calendar_spec.code,
        start_date=start_date,
        end_date=end_date,
        start_half_day=start_half_day,
        end_half_day=end_half_day,
        requested_days=requested_days,
        weekend_dates=tuple(weekend_dates),
        full_holiday_dates=tuple(full_holiday_dates),
        half_holiday_dates=tuple(half_holiday_dates),
        snapshot_dict=snapshot_dict,
        snapshot_json=canonical_json(snapshot_dict),
    )


def calculate_completed_tenure_months(*, hire_date: date, as_of_date: date) -> int:
    """Compute completed calendar months of tenure using exact month-end anniversary rules."""
    if as_of_date < hire_date:
        raise ValidationDomainError(
            "as_of_date cannot precede hire_date.",
            error_code="AS_OF_BEFORE_HIRE_DATE",
        )
    months = (as_of_date.year - hire_date.year) * 12 + (
        as_of_date.month - hire_date.month
    )
    target_last_day = calendar.monthrange(as_of_date.year, as_of_date.month)[1]
    anniversary_day = min(hire_date.day, target_last_day)
    if as_of_date.day < anniversary_day:
        months -= 1
    return max(0, months)


def select_matching_leave_policy(
    *,
    policies: Sequence[LeavePolicyRuleSpec],
    tenure_months: int,
    as_of_date: date,
) -> LeavePolicyRuleSpec:
    """Select the unique active policy rule effective on as_of_date for given tenure."""
    if tenure_months < 0:
        raise ValidationDomainError(
            "tenure_months cannot be negative.",
            error_code="INVALID_TENURE",
        )

    matched_by_code: dict[str, LeavePolicyRuleSpec] = {}
    for policy in policies:
        if policy.effective_from > as_of_date:
            continue
        if policy.effective_to is not None and as_of_date > policy.effective_to:
            continue
        if tenure_months < policy.min_tenure_months:
            continue
        if (
            policy.max_tenure_months is not None
            and tenure_months >= policy.max_tenure_months
        ):
            continue
        prev = matched_by_code.get(policy.policy_code)
        if prev is None or policy.version > prev.version:
            matched_by_code[policy.policy_code] = policy

    if not matched_by_code:
        raise ValidationDomainError(
            "No active leave policy matches the employee tenure and effective date.",
            error_code="NO_MATCHING_LEAVE_POLICY",
        )
    if len(matched_by_code) > 1:
        codes = ", ".join(sorted(matched_by_code.keys()))
        raise ValidationDomainError(
            f"Ambiguous leave policy configuration; multiple policies match ({codes}).",
            error_code="AMBIGUOUS_LEAVE_POLICY",
        )
    return next(iter(matched_by_code.values()))


def calculate_carryover(
    *,
    prior_unused_days: Decimal | str | int,
    carryover_cap_days: Decimal | str | int | None,
) -> tuple[Decimal, Decimal]:
    """Compute (carryover_applied, carryover_forfeited) under optional policy cap."""
    unused = _strict_days(prior_unused_days, field_name="prior_unused_days")
    if unused <= _ZERO:
        return _ZERO, _ZERO
    if carryover_cap_days is None:
        return unused, _ZERO
    cap = _strict_days(carryover_cap_days, field_name="carryover_cap_days")
    if cap < _ZERO:
        raise ValidationDomainError(
            "carryover_cap_days cannot be negative.",
            error_code="INVALID_LEAVE_POLICY",
        )
    applied = min(unused, cap)
    forfeited = quantize_decimal(unused - applied, 2)
    return applied, forfeited


def calculate_leave_entitlement(
    *,
    hire_date: date,
    as_of_date: date,
    policies: Sequence[LeavePolicyRuleSpec],
    prior_unused_days: Decimal | str | int = _ZERO,
    active_months_in_year: int | None = None,
) -> AccrualCalculationResult:
    """Calculate exact Decimal entitlement and carryover from versioned leave policies.

    Supports:
    - ANNUAL_GRANT: full annual_entitlement_days of matched policy rule
    - MONTHLY_PRORATA: (annual_entitlement_days * active_months / 12) quantized to 2 decimals
    """
    tenure_months = calculate_completed_tenure_months(
        hire_date=hire_date, as_of_date=as_of_date
    )
    matched = select_matching_leave_policy(
        policies=policies, tenure_months=tenure_months, as_of_date=as_of_date
    )

    if matched.accrual_mode == AccrualMode.ANNUAL_GRANT:
        entitled = matched.annual_entitlement_days
    elif matched.accrual_mode == AccrualMode.MONTHLY_PRORATA:
        if active_months_in_year is not None:
            if (
                isinstance(active_months_in_year, bool)
                or active_months_in_year < 0
                or active_months_in_year > 12
            ):
                raise ValidationDomainError(
                    "active_months_in_year must be an integer between 0 and 12.",
                    error_code="INVALID_ACCRUAL_MONTHS",
                )
            months_count = active_months_in_year
        else:
            period_start = max(hire_date, date(as_of_date.year, 1, 1))
            inclusive_end = as_of_date + timedelta(days=1)
            months_count = min(
                12,
                calculate_completed_tenure_months(
                    hire_date=period_start, as_of_date=inclusive_end
                ),
            )
        entitled = quantize_decimal(
            (matched.annual_entitlement_days * Decimal(months_count)) / Decimal(12),
            2,
        )
    else:  # pragma: no cover
        raise ValidationDomainError(
            f"Unsupported accrual mode: {matched.accrual_mode}.",
            error_code="INVALID_LEAVE_POLICY",
        )

    carry_applied, carry_forfeited = calculate_carryover(
        prior_unused_days=prior_unused_days,
        carryover_cap_days=matched.carryover_cap_days,
    )
    return AccrualCalculationResult(
        as_of_date=as_of_date,
        completed_tenure_months=tenure_months,
        matched_policy_code=matched.policy_code,
        matched_policy_version=matched.version,
        accrual_mode=matched.accrual_mode,
        entitled_days=entitled,
        carryover_applied_days=carry_applied,
        carryover_forfeited_days=carry_forfeited,
    )


def compute_available_leave_days(
    *,
    entitled_days: Decimal | str | int,
    carryover_days: Decimal | str | int,
    adjustment_days: Decimal | str | int,
    pending_days: Decimal | str | int,
    used_days: Decimal | str | int,
) -> Decimal:
    """Compute exact remaining available leave days in Python Decimal."""
    entitled = _strict_days(entitled_days, field_name="entitled_days")
    carryover = _strict_days(carryover_days, field_name="carryover_days")
    adjustment = _strict_days(adjustment_days, field_name="adjustment_days")
    pending = _strict_days(pending_days, field_name="pending_days")
    used = _strict_days(used_days, field_name="used_days")
    return quantize_decimal(entitled + carryover + adjustment - pending - used, 2)
