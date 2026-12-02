"""Application configuration with fail-fast secret and security boundary validation."""

from __future__ import annotations

import ipaddress
from decimal import Decimal
from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_WEAK_SECRET_FRAGMENTS = (
    "change_me",
    "changeme",
    "secret",
    "password",
    "default",
    "example",
    "placeholder",
    "123456",
)

_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")


def _is_disallowed_external_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_disallowed_external_ip(ip.ipv4_mapped)
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NETWORK:
        return True
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _is_disallowed_external_host(host: str) -> bool:
    normalized = host.strip().lower().rstrip(".")
    if (
        not normalized
        or normalized == "localhost"
        or normalized.endswith(".localhost")
        or normalized == "localhost.localdomain"
    ):
        return True
    try:
        ip_obj = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    return _is_disallowed_external_ip(ip_obj)


class Settings(BaseSettings):
    """Validated runtime settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
    )

    APP_NAME: str = "AI Business Operations Copilot"
    APP_ENV: Literal["development", "demo", "test", "production"] = "development"
    DATABASE_URL: str = "sqlite:///./copilot_dev.db"

    JWT_SECRET_KEY: SecretStr
    JWT_ALGORITHM: Literal["HS256"] = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(default=15, ge=1, le=60)
    REFRESH_TOKEN_EXPIRE_DAYS: int = Field(default=7, ge=1, le=30)

    COOKIE_SECURE: bool = True
    COOKIE_SAMESITE: Literal["lax", "strict"] = "lax"

    ALLOWED_ORIGINS: list[str] = Field(
        default_factory=lambda: ["http://localhost:5173", "http://127.0.0.1:5173"]
    )
    TRUSTED_PROXIES: list[str] = Field(default_factory=list)

    # Argon2id OWASP baseline (19 MiB) with bounded concurrency (default 2) for local RAM safety
    ARGON2_MEMORY_COST: int = Field(default=19456, ge=1024)
    ARGON2_TIME_COST: int = Field(default=3, ge=1)
    ARGON2_PARALLELISM: int = Field(default=1, ge=1, le=4)
    ARGON2_MAX_CONCURRENT: int = Field(default=2, ge=1, le=64)
    ARGON2_ACQUIRE_TIMEOUT_SEC: float = Field(default=3.0, gt=0.0, le=30.0)

    LOGIN_LOCKOUT_THRESHOLD: int = Field(default=5, ge=3, le=20)
    LOGIN_LOCKOUT_MINUTES: int = Field(default=15, ge=1, le=1440)

    RATE_LIMIT_LOGIN_PER_MINUTE: int = Field(default=10, ge=1)
    RATE_LIMIT_REFRESH_PER_MINUTE: int = Field(default=30, ge=1)
    RATE_LIMIT_API_PER_MINUTE: int = Field(default=120, ge=1)

    SQLITE_BUSY_TIMEOUT_MS: int = Field(default=5000, ge=500, le=60000)
    SQLITE_AUDIT_RETRY_ATTEMPTS: int = Field(default=5, ge=1, le=20)
    LOG_LEVEL: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    DEMO_SEED_PASSWORD: SecretStr | None = None

    # Phase 3 procurement, upload isolation & document safety limits
    BASE_CURRENCY: Literal["TRY"] = "TRY"
    SUPPORTED_CURRENCIES: tuple[str, ...] = ("TRY", "USD", "EUR")
    UPLOAD_STORAGE_DIR: str = "./var/storage/uploads"
    MAX_UPLOAD_BYTES: int = Field(default=10 * 1024 * 1024, ge=1024, le=50 * 1024 * 1024)
    MAX_DOCUMENTS_PER_REQUEST: int = Field(default=10, ge=1, le=50)
    MAX_PDF_PAGES: int = Field(default=30, ge=1, le=200)
    MAX_PDF_OBJECTS: int = Field(default=5000, ge=100, le=50000)
    MAX_PDF_DEPTH: int = Field(default=32, ge=8, le=128)
    PDF_PARSE_TIMEOUT_SEC: float = Field(default=5.0, gt=0.1, le=60.0)
    MAX_IMAGE_PIXELS: int = Field(default=25_000_000, ge=10000, le=100_000_000)
    MAX_IMAGE_DIMENSION: int = Field(default=8000, ge=64, le=20000)

    # Phase 5 AI document analysis, isolated OCR, worker leases & policy defaults
    AI_PROVIDER: Literal["mock", "openai_compatible", "disabled"] = "mock"
    AI_BASE_URL: str | None = None
    AI_API_KEY: SecretStr | None = None
    AI_MODEL_NAME: str = "mock-deterministic-v1"
    AI_ALLOWED_HOSTS: list[str] = Field(default_factory=list)
    AI_ALLOW_LOCALHOST_PROVIDER: bool = False
    AI_REDACT_PII_BEFORE_EXTERNAL_LLM: bool = True
    AI_MAX_INPUT_CHARS: int = Field(default=16000, ge=500, le=100000)
    AI_MAX_OUTPUT_TOKENS: int = Field(default=2000, ge=100, le=8000)

    OCR_BACKEND: Literal["auto", "tesseract", "disabled"] = "auto"
    OCR_TIMEOUT_SEC: float = Field(default=15.0, gt=0.0, le=60.0)
    OCR_MAX_PAGES: int = Field(default=5, ge=1, le=50)
    OCR_MAX_CONCURRENT: int = Field(default=1, ge=1, le=8)
    OCR_SUBPROCESS_MAX_MEMORY_MB: int = Field(default=512, ge=128, le=4096)

    AI_REQUEST_TIMEOUT_SEC: float = Field(default=25.0, gt=0.0, le=120.0)
    AI_WORKER_CONCURRENCY: int = Field(default=1, ge=1, le=8)
    AI_WORKER_LEASE_TTL_SEC: float = Field(default=20.0, gt=0.0, le=120.0)
    AI_WORKER_HEARTBEAT_INTERVAL_SEC: float = Field(default=6.0, gt=0.0, le=60.0)
    AI_JOB_HARD_TIMEOUT_SEC: float = Field(default=60.0, gt=0.0, le=600.0)
    AI_JOB_MAX_ATTEMPTS: int = Field(default=3, ge=1, le=10)
    RATE_LIMIT_AI_PER_MINUTE: int = Field(default=10, ge=1, le=300)
    AI_PRECHECK_GATE_DEFAULT_ACTIVE: bool = False

    @field_validator("JWT_SECRET_KEY")
    @classmethod
    def validate_jwt_secret(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value()
        if len(raw.encode("utf-8")) < 32:
            raise ValueError("JWT_SECRET_KEY must be at least 32 UTF-8 bytes.")
        lowered = raw.lower()
        if any(fragment in lowered for fragment in _WEAK_SECRET_FRAGMENTS):
            raise ValueError(
                "JWT_SECRET_KEY contains a weak or placeholder fragment; use a random secret."
            )
        if len(set(raw)) < 8:
            raise ValueError("JWT_SECRET_KEY entropy is too low.")
        return value

    @field_validator("AI_PRECHECK_GATE_DEFAULT_ACTIVE")
    @classmethod
    def validate_ai_precheck_default_active(cls, value: bool) -> bool:
        if value:
            raise ValueError(
                "AI_PRECHECK_GATE_DEFAULT_ACTIVE must remain False; enable POL-AI-PRECHECK "
                "explicitly via policy_rules."
            )
        return value

    @field_validator("AI_ALLOWED_HOSTS")
    @classmethod
    def validate_ai_allowed_hosts(cls, hosts: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in hosts:
            host = raw.strip().lower().rstrip(".")
            if not host:
                continue
            if (
                "*" in host
                or "://" in host
                or "/" in host
                or "@" in host
                or ":" in host
                or any(ch.isspace() for ch in host)
            ):
                raise ValueError(
                    "AI_ALLOWED_HOSTS entries must be bare hostnames without wildcards, "
                    "schemes, ports, paths, or userinfo."
                )
            if host not in seen:
                seen.add(host)
                cleaned.append(host)
        return cleaned

    @field_validator("AI_API_KEY")
    @classmethod
    def validate_ai_api_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value().strip()
        if not raw:
            return None
        if len(raw) < 16:
            raise ValueError("AI_API_KEY must be at least 16 characters when provided.")
        lowered = raw.lower()
        if any(fragment in lowered for fragment in _WEAK_SECRET_FRAGMENTS):
            raise ValueError(
                "AI_API_KEY contains a weak or placeholder fragment; provide a valid secret."
            )
        return value

    @field_validator("AI_BASE_URL")
    @classmethod
    def validate_ai_base_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip().rstrip("/")
        return stripped or None

    @field_validator("ALLOWED_ORIGINS")
    @classmethod
    def validate_allowed_origins(cls, origins: list[str]) -> list[str]:
        cleaned: list[str] = []
        for origin in origins:
            stripped = origin.strip().rstrip("/")
            if stripped == "*":
                raise ValueError("Wildcard '*' is forbidden in ALLOWED_ORIGINS.")
            if stripped:
                cleaned.append(stripped)
        return cleaned

    @field_validator("TRUSTED_PROXIES")
    @classmethod
    def validate_trusted_proxies(cls, proxies: list[str]) -> list[str]:
        validated: list[str] = []
        for proxy in proxies:
            item = proxy.strip()
            if not item:
                continue
            ipaddress.ip_network(item, strict=False)
            validated.append(item)
        return validated

    @model_validator(mode="after")
    def validate_environment_security_rules(self) -> Settings:
        if self.APP_ENV == "production" and not self.COOKIE_SECURE:
            raise ValueError("COOKIE_SECURE must be True when APP_ENV is 'production'.")
        if self.APP_ENV != "test":
            if self.ARGON2_MEMORY_COST < 19456:
                raise ValueError(
                    "ARGON2_MEMORY_COST must be >= 19456 KiB (19 MiB) outside test mode."
                )
            if self.ARGON2_TIME_COST < 2:
                raise ValueError("ARGON2_TIME_COST must be >= 2 outside test mode.")

        self._validate_ai_timing_constraints()
        self._validate_ai_provider_security()
        return self

    def _validate_ai_timing_constraints(self) -> None:
        heartbeat = Decimal(str(self.AI_WORKER_HEARTBEAT_INTERVAL_SEC))
        lease_ttl = Decimal(str(self.AI_WORKER_LEASE_TTL_SEC))
        if heartbeat * Decimal("3") > lease_ttl:
            raise ValueError(
                "AI_WORKER_HEARTBEAT_INTERVAL_SEC must be <= AI_WORKER_LEASE_TTL_SEC / 3."
            )

        min_hard_timeout = (
            Decimal(str(self.OCR_TIMEOUT_SEC))
            + Decimal(str(self.AI_REQUEST_TIMEOUT_SEC))
            + Decimal("10")
        )
        if Decimal(str(self.AI_JOB_HARD_TIMEOUT_SEC)) < min_hard_timeout:
            raise ValueError(
                "AI_JOB_HARD_TIMEOUT_SEC must be >= "
                f"OCR_TIMEOUT_SEC + AI_REQUEST_TIMEOUT_SEC + 10 ({min_hard_timeout}s)."
            )

    def _validate_ai_provider_security(self) -> None:
        if self.APP_ENV == "production":
            if self.AI_ALLOW_LOCALHOST_PROVIDER:
                raise ValueError(
                    "AI_ALLOW_LOCALHOST_PROVIDER is strictly forbidden in production."
                )
            for allowed_host in self.AI_ALLOWED_HOSTS:
                if _is_disallowed_external_host(allowed_host):
                    raise ValueError(
                        "AI_ALLOWED_HOSTS cannot contain localhost or non-public IP addresses "
                        "in production."
                    )

        if self.AI_PROVIDER == "openai_compatible":
            if not self.AI_BASE_URL:
                raise ValueError(
                    "AI_BASE_URL is required when AI_PROVIDER='openai_compatible'."
                )
            if self.APP_ENV == "production" and self.AI_API_KEY is None:
                raise ValueError(
                    "AI_API_KEY is required in production when AI_PROVIDER='openai_compatible'."
                )

        if self.AI_BASE_URL is None:
            return

        parsed = urlsplit(self.AI_BASE_URL)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname:
            raise ValueError(
                "AI_BASE_URL must be an absolute http(s) URL with a valid hostname."
            )
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("AI_BASE_URL must not embed username/password credentials.")

        host = parsed.hostname.lower().rstrip(".")
        if self.APP_ENV == "production":
            if parsed.scheme != "https":
                raise ValueError("AI_BASE_URL must use https:// in production.")
            if _is_disallowed_external_host(host):
                raise ValueError(
                    "AI_BASE_URL cannot target localhost or non-public IP addresses in production."
                )
            if not self.AI_ALLOWED_HOSTS or host not in self.AI_ALLOWED_HOSTS:
                raise ValueError(
                    "AI_BASE_URL host must be explicitly listed in AI_ALLOWED_HOSTS in production."
                )
            return

        is_local_host = host in {"localhost", "127.0.0.1", "::1"}
        if parsed.scheme == "http" and not (self.AI_ALLOW_LOCALHOST_PROVIDER and is_local_host):
            raise ValueError(
                "Plain HTTP AI_BASE_URL is only allowed for localhost when "
                "AI_ALLOW_LOCALHOST_PROVIDER=True outside production."
            )
        if (
            self.AI_ALLOWED_HOSTS
            and host not in self.AI_ALLOWED_HOSTS
            and not (self.AI_ALLOW_LOCALHOST_PROVIDER and is_local_host)
        ):
            raise ValueError("AI_BASE_URL host must be listed in AI_ALLOWED_HOSTS.")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached runtime settings instance."""
    return Settings()
