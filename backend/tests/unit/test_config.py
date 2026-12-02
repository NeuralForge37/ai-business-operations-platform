"""Unit tests for fail-fast Settings configuration and security invariants."""

from __future__ import annotations

import pytest
from app.core.config import Settings
from pydantic import SecretStr, ValidationError


def _valid_secret() -> SecretStr:
    return SecretStr("K9!mP4#xQ8@zL2$vN7^wR5&tY1*bC6(fD3)hJ0+s")


def test_settings_defaults_argon2_concurrency_is_two() -> None:
    cfg = Settings(
        APP_ENV="development",
        JWT_SECRET_KEY=_valid_secret(),
        COOKIE_SECURE=False,
    )
    assert cfg.ARGON2_MAX_CONCURRENT == 2
    assert cfg.ARGON2_MEMORY_COST == 19456
    assert cfg.TRUSTED_PROXIES == []


def test_settings_rejects_short_or_placeholder_jwt_secret() -> None:
    with pytest.raises(ValidationError):
        Settings(APP_ENV="test", JWT_SECRET_KEY=SecretStr("short_secret_value"))

    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="test",
            JWT_SECRET_KEY=SecretStr("CHANGE_ME_GENERATE_AT_LEAST_32_RANDOM_BYTES"),
        )


def test_settings_production_requires_secure_cookie() -> None:
    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="production",
            JWT_SECRET_KEY=_valid_secret(),
            COOKIE_SECURE=False,
        )


def test_settings_rejects_wildcard_cors_origin() -> None:
    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="test",
            JWT_SECRET_KEY=_valid_secret(),
            ALLOWED_ORIGINS=["*"],
        )


def test_settings_rejects_weak_argon2_outside_test_env() -> None:
    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="development",
            JWT_SECRET_KEY=_valid_secret(),
            ARGON2_MEMORY_COST=1024,
        )


def test_phase5_defaults_are_safe_and_normalize_blank_optional_fields() -> None:
    cfg = Settings(
        APP_ENV="development",
        JWT_SECRET_KEY=_valid_secret(),
        COOKIE_SECURE=False,
        AI_BASE_URL="   ",
        AI_API_KEY=SecretStr("   "),
    )
    assert cfg.AI_PROVIDER == "mock"
    assert cfg.AI_BASE_URL is None
    assert cfg.AI_API_KEY is None
    assert cfg.AI_ALLOWED_HOSTS == []
    assert cfg.AI_ALLOW_LOCALHOST_PROVIDER is False
    assert cfg.AI_REDACT_PII_BEFORE_EXTERNAL_LLM is True
    assert cfg.OCR_BACKEND == "auto"
    assert cfg.OCR_TIMEOUT_SEC == 15.0
    assert cfg.OCR_MAX_CONCURRENT == 1
    assert cfg.AI_REQUEST_TIMEOUT_SEC == 25.0
    assert cfg.AI_WORKER_LEASE_TTL_SEC == 20.0
    assert cfg.AI_WORKER_HEARTBEAT_INTERVAL_SEC == 6.0
    assert cfg.AI_JOB_HARD_TIMEOUT_SEC == 60.0
    assert cfg.RATE_LIMIT_AI_PER_MINUTE == 10
    assert cfg.AI_PRECHECK_GATE_DEFAULT_ACTIVE is False


def test_phase5_positive_production_and_dev_localhost_configs_mask_api_key() -> None:
    synthetic_key = "syn-test-external-key-alpha-9876543210"
    prod_cfg = Settings(
        APP_ENV="production",
        JWT_SECRET_KEY=_valid_secret(),
        COOKIE_SECURE=True,
        AI_PROVIDER="openai_compatible",
        AI_BASE_URL="https://API.Example.com/v1/",
        AI_ALLOWED_HOSTS=["API.Example.com", "api.example.com"],
        AI_API_KEY=SecretStr(synthetic_key),
    )
    assert prod_cfg.AI_BASE_URL == "https://API.Example.com/v1"
    assert prod_cfg.AI_ALLOWED_HOSTS == ["api.example.com"]
    assert prod_cfg.AI_API_KEY is not None
    assert synthetic_key not in repr(prod_cfg)
    assert synthetic_key not in str(prod_cfg.AI_API_KEY)

    dev_ollama = Settings(
        APP_ENV="development",
        JWT_SECRET_KEY=_valid_secret(),
        COOKIE_SECURE=False,
        AI_PROVIDER="openai_compatible",
        AI_BASE_URL="http://127.0.0.1:11434/v1/",
        AI_ALLOW_LOCALHOST_PROVIDER=True,
    )
    assert dev_ollama.AI_BASE_URL == "http://127.0.0.1:11434/v1"


def test_phase5_timing_consistency_and_exact_boundaries() -> None:
    # Exact decimal boundaries must succeed
    exact = Settings(
        APP_ENV="test",
        JWT_SECRET_KEY=_valid_secret(),
        OCR_TIMEOUT_SEC=15.0,
        AI_REQUEST_TIMEOUT_SEC=25.0,
        AI_JOB_HARD_TIMEOUT_SEC=50.0,
        AI_WORKER_LEASE_TTL_SEC=20.1,
        AI_WORKER_HEARTBEAT_INTERVAL_SEC=6.7,
    )
    assert exact.AI_JOB_HARD_TIMEOUT_SEC == 50.0

    with pytest.raises(ValidationError):
        Settings(APP_ENV="test", JWT_SECRET_KEY=_valid_secret(), OCR_TIMEOUT_SEC=0.0)

    with pytest.raises(ValidationError):
        Settings(APP_ENV="test", JWT_SECRET_KEY=_valid_secret(), AI_REQUEST_TIMEOUT_SEC=-2.0)

    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="test",
            JWT_SECRET_KEY=_valid_secret(),
            AI_WORKER_LEASE_TTL_SEC=18.0,
            AI_WORKER_HEARTBEAT_INTERVAL_SEC=6.1,
        )

    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="test",
            JWT_SECRET_KEY=_valid_secret(),
            OCR_TIMEOUT_SEC=15.0,
            AI_REQUEST_TIMEOUT_SEC=25.0,
            AI_JOB_HARD_TIMEOUT_SEC=49.9,
        )


def test_phase5_production_blocks_http_localhost_missing_key_and_private_ips() -> None:
    # Even in mock mode, localhost provider flag and private hosts are forbidden in production
    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="production",
            JWT_SECRET_KEY=_valid_secret(),
            COOKIE_SECURE=True,
            AI_ALLOW_LOCALHOST_PROVIDER=True,
        )

    for bad_host in ("localhost", "127.0.0.1", "10.0.0.5", "169.254.169.254", "100.64.0.1"):
        with pytest.raises(ValidationError):
            Settings(
                APP_ENV="production",
                JWT_SECRET_KEY=_valid_secret(),
                COOKIE_SECURE=True,
                AI_ALLOWED_HOSTS=[bad_host],
            )

    synthetic_key = "syn-test-external-key-beta-1234567890"
    # HTTP forbidden in production
    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="production",
            JWT_SECRET_KEY=_valid_secret(),
            COOKIE_SECURE=True,
            AI_PROVIDER="openai_compatible",
            AI_BASE_URL="http://api.example.com/v1",
            AI_ALLOWED_HOSTS=["api.example.com"],
            AI_API_KEY=SecretStr(synthetic_key),
        )

    # Unlisted host or empty AI_ALLOWED_HOSTS forbidden in production
    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="production",
            JWT_SECRET_KEY=_valid_secret(),
            COOKIE_SECURE=True,
            AI_PROVIDER="openai_compatible",
            AI_BASE_URL="https://api.example.com/v1",
            AI_ALLOWED_HOSTS=[],
            AI_API_KEY=SecretStr(synthetic_key),
        )

    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="production",
            JWT_SECRET_KEY=_valid_secret(),
            COOKIE_SECURE=True,
            AI_PROVIDER="openai_compatible",
            AI_BASE_URL="https://other.example.com/v1",
            AI_ALLOWED_HOSTS=["api.example.com"],
            AI_API_KEY=SecretStr(synthetic_key),
        )

    # Missing API key forbidden for external provider in production
    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="production",
            JWT_SECRET_KEY=_valid_secret(),
            COOKIE_SECURE=True,
            AI_PROVIDER="openai_compatible",
            AI_BASE_URL="https://api.example.com/v1",
            AI_ALLOWED_HOSTS=["api.example.com"],
            AI_API_KEY=None,
        )

    # IPv4-mapped IPv6 loopback in production URL must fail
    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="production",
            JWT_SECRET_KEY=_valid_secret(),
            COOKIE_SECURE=True,
            AI_PROVIDER="mock",
            AI_BASE_URL="https://[::ffff:127.0.0.1]/v1",
            AI_ALLOWED_HOSTS=["api.example.com"],
        )


def test_phase5_rejects_mock_ocr_precheck_bypass_bad_urls_and_never_leaks_key() -> None:
    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="test",
            JWT_SECRET_KEY=_valid_secret(),
            OCR_BACKEND="mock",  # type: ignore[arg-type]
        )

    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="test",
            JWT_SECRET_KEY=_valid_secret(),
            AI_PRECHECK_GATE_DEFAULT_ACTIVE=True,
        )

    for bad_allowed in ("*.example.com", "https://api.example.com", "api.example.com:8443"):
        with pytest.raises(ValidationError):
            Settings(
                APP_ENV="test",
                JWT_SECRET_KEY=_valid_secret(),
                AI_ALLOWED_HOSTS=[bad_allowed],
            )

    # Dev HTTP blocked without localhost opt-in or for non-localhost host
    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="development",
            JWT_SECRET_KEY=_valid_secret(),
            COOKIE_SECURE=False,
            AI_PROVIDER="openai_compatible",
            AI_BASE_URL="http://127.0.0.1:11434/v1",
            AI_ALLOW_LOCALHOST_PROVIDER=False,
        )

    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="development",
            JWT_SECRET_KEY=_valid_secret(),
            COOKIE_SECURE=False,
            AI_PROVIDER="openai_compatible",
            AI_BASE_URL="http://api.example.com/v1",
            AI_ALLOW_LOCALHOST_PROVIDER=True,
        )

    # Embedded URL credentials rejected
    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="development",
            JWT_SECRET_KEY=_valid_secret(),
            COOKIE_SECURE=False,
            AI_PROVIDER="openai_compatible",
            AI_BASE_URL="https://user:pass@api.example.com/v1",
        )

    # Weak/placeholder AI_API_KEY rejected without leaking value
    placeholder = "syn-placeholder-key-987654"
    with pytest.raises(ValidationError) as placeholder_exc:
        Settings(
            APP_ENV="test",
            JWT_SECRET_KEY=_valid_secret(),
            AI_API_KEY=SecretStr(placeholder),
        )
    assert placeholder not in str(placeholder_exc.value)

    synthetic_secret = "syn-test-external-key-gamma-never-echo-9999"
    with pytest.raises(ValidationError) as prod_exc:
        Settings(
            APP_ENV="production",
            JWT_SECRET_KEY=_valid_secret(),
            COOKIE_SECURE=False,
            AI_API_KEY=SecretStr(synthetic_secret),
        )
    assert synthetic_secret not in str(prod_exc.value)
