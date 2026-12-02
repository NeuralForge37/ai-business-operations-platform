"""Pluggable login throttling policy isolating lockout behavior for future evolution."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import NamedTuple, Protocol


class ThrottleCheckResult(NamedTuple):
    """Whether login attempts are currently throttled/locked."""

    blocked: bool
    locked_until: datetime | None
    reason: str | None


class FailedAttemptOutcome(NamedTuple):
    """Updated failure counter and lock expiration after a failed authentication."""

    failed_attempts: int
    locked_until: datetime | None
    just_locked: bool


class LoginThrottlePolicy(Protocol):
    """Strategy interface for brute-force mitigation on user accounts.

    Documented MVP risk: Fixed account lockout after N failures can enable targeted
    Account Lockout DoS against known corporate emails. Isolating this policy allows
    swapping to progressive delay / CAPTCHA challenges in later phases without schema changes.
    """

    def check_allowed(
        self,
        *,
        failed_attempts: int,
        locked_until: datetime | None,
        now: datetime,
    ) -> ThrottleCheckResult:
        """Evaluate whether a login attempt is permitted right now."""
        ...

    def record_failure(
        self,
        *,
        current_failed_attempts: int,
        now: datetime,
    ) -> FailedAttemptOutcome:
        """Compute new failure state after an invalid password attempt."""
        ...


class FixedLockoutThrottlePolicy:
    """MVP policy: locks account for `lockout_minutes` after `threshold` consecutive failures."""

    def __init__(self, *, threshold: int = 5, lockout_minutes: int = 15) -> None:
        self.threshold = threshold
        self.lockout_minutes = lockout_minutes

    def check_allowed(
        self,
        *,
        failed_attempts: int,
        locked_until: datetime | None,
        now: datetime,
    ) -> ThrottleCheckResult:
        if locked_until is not None and locked_until > now:
            return ThrottleCheckResult(
                blocked=True,
                locked_until=locked_until,
                reason="ACCOUNT_LOCKED",
            )
        return ThrottleCheckResult(blocked=False, locked_until=None, reason=None)

    def record_failure(
        self,
        *,
        current_failed_attempts: int,
        now: datetime,
    ) -> FailedAttemptOutcome:
        next_attempts = current_failed_attempts + 1
        if next_attempts >= self.threshold:
            return FailedAttemptOutcome(
                failed_attempts=next_attempts,
                locked_until=now + timedelta(minutes=self.lockout_minutes),
                just_locked=True,
            )
        return FailedAttemptOutcome(
            failed_attempts=next_attempts,
            locked_until=None,
            just_locked=False,
        )
