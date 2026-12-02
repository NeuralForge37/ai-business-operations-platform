"""Password strength policy: length, UTF-8 byte cap, offline breach list, and context checks."""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from pathlib import Path

from app.core.exceptions import ValidationDomainError

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 128
MAX_PASSWORD_UTF8_BYTES = 256

_COMMON_PASSWORDS_FILE = Path(__file__).with_name("common_passwords.txt")


@lru_cache(maxsize=1)
def load_common_passwords() -> frozenset[str]:
    """Load lowercase common/breached passwords from local offline dictionary."""
    if not _COMMON_PASSWORDS_FILE.exists():
        return frozenset()
    entries: set[str] = set()
    for line in _COMMON_PASSWORDS_FILE.read_text(encoding="utf-8").splitlines():
        cleaned = line.strip().lower()
        if cleaned and not cleaned.startswith("#"):
            entries.add(cleaned)
    return frozenset(entries)


def validate_password_policy(
    password: str,
    *,
    email: str | None = None,
    full_name: str | None = None,
) -> None:
    """Validate password length, UTF-8 byte budget, and entropy rules without mutating input.

    Character-class composition rules (uppercase/digit/symbol) are intentionally NOT enforced
    to support high-entropy passphrases while preventing hash DoS and common/contextual passwords.
    """
    if any(
        ord(ch) < 32 or ord(ch) == 127 or unicodedata.category(ch).startswith("C")
        for ch in password
    ):
        raise ValidationDomainError(
            "Password must not contain control characters.",
            error_code="WEAK_PASSWORD",
        )

    if not password.strip():
        raise ValidationDomainError(
            "Password cannot consist solely of whitespace.",
            error_code="WEAK_PASSWORD",
        )

    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValidationDomainError(
            f"Password must be at least {MIN_PASSWORD_LENGTH} characters long.",
            error_code="WEAK_PASSWORD",
        )

    if len(password) > MAX_PASSWORD_LENGTH:
        raise ValidationDomainError(
            f"Password must not exceed {MAX_PASSWORD_LENGTH} characters.",
            error_code="WEAK_PASSWORD",
        )

    utf8_len = len(password.encode("utf-8"))
    if utf8_len > MAX_PASSWORD_UTF8_BYTES:
        raise ValidationDomainError(
            f"Password must not exceed {MAX_PASSWORD_UTF8_BYTES} UTF-8 bytes.",
            error_code="WEAK_PASSWORD",
        )

    if len(set(password)) <= 2:
        raise ValidationDomainError(
            "Password is too repetitive.",
            error_code="WEAK_PASSWORD",
        )

    lowered = password.lower()
    common_passwords = load_common_passwords()
    if lowered in common_passwords or lowered.strip() in common_passwords:
        raise ValidationDomainError(
            "Password is too common or appears in known breached password lists.",
            error_code="WEAK_PASSWORD",
        )

    if email:
        normalized_email = email.strip().lower()
        local_part = normalized_email.split("@", 1)[0]
        if normalized_email and normalized_email in lowered:
            raise ValidationDomainError(
                "Password must not contain your email address.",
                error_code="WEAK_PASSWORD",
            )
        if len(local_part) >= 4 and local_part in lowered:
            raise ValidationDomainError(
                "Password must not contain your email username.",
                error_code="WEAK_PASSWORD",
            )

    if full_name:
        tokens = [
            part.lower()
            for part in re.split(r"[\s._-]+", full_name.strip())
            if len(part) >= 4
        ]
        for token in tokens:
            if token in lowered:
                raise ValidationDomainError(
                    "Password must not contain your name.",
                    error_code="WEAK_PASSWORD",
                )
