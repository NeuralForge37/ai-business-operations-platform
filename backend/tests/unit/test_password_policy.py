"""Unit tests for password length, UTF-8 byte cap, offline breach list, and passphrases."""

from __future__ import annotations

import pytest
from app.core.exceptions import ValidationDomainError
from app.core.password_policy import (
    MAX_PASSWORD_LENGTH,
    MAX_PASSWORD_UTF8_BYTES,
    MIN_PASSWORD_LENGTH,
    validate_password_policy,
)


def test_accepts_simple_lowercase_and_space_passphrases_without_class_rules() -> None:
    # No uppercase, no digits, no special symbols — high entropy via length/passphrase
    validate_password_policy("mavi deniz sakin ruzgar")
    validate_password_policy("yalnizcakucukharflerdenolusuyor")


def test_rejects_below_min_character_length() -> None:
    with pytest.raises(ValidationDomainError, match=str(MIN_PASSWORD_LENGTH)):
        validate_password_policy("shortpass11")


def test_rejects_above_max_character_length() -> None:
    too_long = "ab" * 65  # 130 ASCII chars > 128
    assert len(too_long) == 130
    with pytest.raises(ValidationDomainError, match=str(MAX_PASSWORD_LENGTH)):
        validate_password_policy(too_long)


def test_rejects_above_max_utf8_bytes_even_within_character_limit() -> None:
    # 70 emojis = 70 chars (<= 128) but 280 UTF-8 bytes (> 256)
    unicode_heavy = ("🔐🔑" * 35)
    assert len(unicode_heavy) == 70
    assert len(unicode_heavy.encode("utf-8")) == 280
    with pytest.raises(ValidationDomainError, match=str(MAX_PASSWORD_UTF8_BYTES)):
        validate_password_policy(unicode_heavy)


def test_accepts_turkish_unicode_passphrase_within_limits() -> None:
    turkish = "güzel güneşli bir bahar sabahı çayımız"
    assert 12 <= len(turkish) <= 128
    assert len(turkish.encode("utf-8")) <= 256
    validate_password_policy(turkish)


def test_does_not_silently_strip_or_accept_common_passwords() -> None:
    # Leading/trailing spaces around a common password must not make it pass or mutate input
    with pytest.raises(ValidationDomainError, match="common"):
        validate_password_policy("password12345")
    with pytest.raises(ValidationDomainError, match="common"):
        validate_password_policy(" password12345 ")


def test_rejects_contextual_email_and_name_and_control_chars() -> None:
    with pytest.raises(ValidationDomainError, match="email"):
        validate_password_policy(
            "ayse.yilmaz@corp.local-secret",
            email="ayse.yilmaz@corp.local",
            full_name="Ayse Yilmaz",
        )
    with pytest.raises(ValidationDomainError, match="name"):
        validate_password_policy(
            "yilmaz-copilot-gizli",
            email="ayse@corp.local",
            full_name="Ayse Yilmaz",
        )
    with pytest.raises(ValidationDomainError, match="control"):
        validate_password_policy("valid-phrase\nwith-newline")
