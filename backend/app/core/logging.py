"""Structured JSON logging with mandatory secret/PII redaction and correlation ID propagation."""

from __future__ import annotations

import json
import logging
import re
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

correlation_id_ctx: ContextVar[str] = ContextVar("correlation_id", default="-")

REDACTED_MARKER = "[REDACTED]"
REDACTED_API_KEY_MARKER = "[REDACTED_API_KEY]"
REDACTED_JWT_MARKER = "[REDACTED_JWT]"
REDACTED_PHONE_MARKER = "[REDACTED_PHONE]"
REDACTED_TCKN_MARKER = "[REDACTED_TCKN]"

_MAX_SANITIZE_DEPTH = 16
_MAX_EMBEDDED_JSON_CHARS = 16384

_SENSITIVE_EXACT_KEYS = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "password_hash",
        "new_password",
        "old_password",
        "current_password",
        "token",
        "access_token",
        "refresh_token",
        "csrf_token",
        "x-csrf-token",
        "authorization",
        "proxy-authorization",
        "proxy_authorization",
        "cookie",
        "cookies",
        "set-cookie",
        "refresh_cookie",
        "secret",
        "client_secret",
        "jwt_secret_key",
        "api_key",
        "ai_api_key",
        "llm_api_key",
        "openai_api_key",
        "anthropic_api_key",
        "gemini_api_key",
        "x-api-key",
        "x_api_key",
        "private_key",
        "secret_key",
        "signing_key",
        "encryption_key",
    }
)

_SENSITIVE_KEY_SUFFIXES = (
    "_password",
    "_passwd",
    "_secret",
    "_token",
    "_api_key",
    "_private_key",
    "_access_key",
    "_signing_key",
    "_cookie",
    "_auth",
)

_EMAIL_EXACT_KEYS = frozenset(
    {"email", "user_email", "recipient_email", "contact_email", "actor_email"}
)
_PHONE_EXACT_KEYS = frozenset({"phone", "phone_number", "mobile", "telephone", "tel"})
_TCKN_EXACT_KEYS = frozenset({"tckn", "tc_kimlik", "tc_no", "national_id", "identity_number"})

_API_KEY_PREFIX_PATTERN = re.compile(
    r"\b(?:sk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,})\b"
)
_JWT_PATTERN = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*\b")
_BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*")
_BASIC_AUTH_PATTERN = re.compile(r"(?i)\bBasic\s+[A-Za-z0-9+/=]{6,}")
_INLINE_SECRET_PATTERN = re.compile(
    r"(?i)\b((?:[a-z][a-z0-9_-]*_)?(?:password|passwd|pwd|secret|token|authorization|"
    r"proxy[-_]?authorization|api[-_]?key|x[-_]?api[-_]?key|set[-_]?cookie|cookie))\b"
    r"\s*[:=]\s*(?!\[REDACTED)(?:\"[^\"]*\"|'[^']*'|[^\s,;&\"'\r\n]+)"
)
_QUERY_SECRET_PATTERN = re.compile(
    r"(?i)([?&](?:api[-_]?key|token|access_token|refresh_token|key|secret|password|passwd)=)"
    r"([^&\s\"'#]+)"
)
_IBAN_TR_PATTERN = re.compile(r"\bTR\d{2}(?:\s?[0-9A-Z]{4}){5}\s?([0-9A-Z]{2})\b")
_TCKN_LABELED_PATTERN = re.compile(
    r"(?i)\b(tckn|tc\s*kimlik(?:\s*no)?|tc\s*no|national_id)\b(\s*[:=#]\s*|\s+)[1-9]\d{10}\b"
)
_ELEVEN_DIGITS_PATTERN = re.compile(r"(?<!\d)[1-9]\d{10}(?!\d)")
_EMAIL_PATTERN = re.compile(
    r"\b([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b"
)
_TR_PHONE_PATTERN = re.compile(
    r"(?<!\w)(?:\+90|0090|0)\s*5\d{2}[\s.-]?\d{3}[\s.-]?\d{2}[\s.-]?\d{2}(?!\w)"
)
_INTL_PHONE_PATTERN = re.compile(
    r"(?<!\w)\+[1-9]\d{0,2}(?:[\s.-]?\(?\d{2,4}\)?){2,4}(?!\w)"
)


def is_sensitive_key(key: str) -> bool:
    """Return True if a dictionary key name represents a secret or credential."""
    normalized = key.strip().lower().replace("-", "_")
    if normalized in _SENSITIVE_EXACT_KEYS or key.strip().lower() in _SENSITIVE_EXACT_KEYS:
        return True
    if "password" in normalized or "passwd" in normalized or "secret" in normalized:
        return True
    return normalized.endswith(_SENSITIVE_KEY_SUFFIXES)


def _classify_pii_key(key: str) -> str | None:
    normalized = key.strip().lower().replace("-", "_")
    if normalized in _EMAIL_EXACT_KEYS or normalized.endswith("_email"):
        return "email"
    if normalized in _PHONE_EXACT_KEYS or normalized.endswith(("_phone", "_mobile")):
        return "phone"
    if normalized in _TCKN_EXACT_KEYS or normalized.endswith("_tckn"):
        return "tckn"
    return None


def _is_valid_tckn(digits: str) -> bool:
    if len(digits) != 11 or digits[0] == "0" or not digits.isdigit():
        return False
    nums = [int(ch) for ch in digits]
    d10 = ((sum(nums[0:9:2]) * 7) - sum(nums[1:8:2])) % 10
    d11 = sum(nums[:10]) % 10
    return nums[9] == d10 and nums[10] == d11


def _mask_tckn_match(match: re.Match[str]) -> str:
    return REDACTED_TCKN_MARKER if _is_valid_tckn(match.group(0)) else match.group(0)


def _mask_intl_phone_match(match: re.Match[str]) -> str:
    digits = sum(1 for ch in match.group(0) if ch.isdigit())
    if 8 <= digits <= 15:
        return REDACTED_PHONE_MARKER
    return match.group(0)


def _mask_email(raw: str) -> str:
    masked = _EMAIL_PATTERN.sub(r"\1***@\2", raw.strip())
    if masked != raw.strip():
        return masked
    return REDACTED_MARKER


def redact_text(text: str, *, redact_pii: bool = True) -> str:
    """Mask API keys, auth headers, tokens, passwords, IBANs, TCKNs, and optional PII."""
    masked = _API_KEY_PREFIX_PATTERN.sub(REDACTED_API_KEY_MARKER, text)
    masked = _JWT_PATTERN.sub(REDACTED_JWT_MARKER, masked)
    masked = _BEARER_PATTERN.sub(f"Bearer {REDACTED_MARKER}", masked)
    masked = _BASIC_AUTH_PATTERN.sub(f"Basic {REDACTED_MARKER}", masked)
    masked = _INLINE_SECRET_PATTERN.sub(rf"\1={REDACTED_MARKER}", masked)
    masked = _QUERY_SECRET_PATTERN.sub(rf"\1{REDACTED_MARKER}", masked)
    masked = _IBAN_TR_PATTERN.sub(r"TR** **** **** **** **** **\1", masked)
    masked = _TCKN_LABELED_PATTERN.sub(rf"\1\2{REDACTED_TCKN_MARKER}", masked)
    masked = _ELEVEN_DIGITS_PATTERN.sub(_mask_tckn_match, masked)
    if redact_pii:
        masked = _EMAIL_PATTERN.sub(r"\1***@\2", masked)
        masked = _TR_PHONE_PATTERN.sub(REDACTED_PHONE_MARKER, masked)
        masked = _INTL_PHONE_PATTERN.sub(_mask_intl_phone_match, masked)
    return masked


def sanitize_data(
    value: Any,
    *,
    redact_pii: bool = False,
    _depth: int = 0,
) -> Any:
    """Recursively redact sensitive keys, embedded JSON payloads, and exceptions."""
    if _depth > _MAX_SANITIZE_DEPTH:
        return REDACTED_MARKER

    if isinstance(value, BaseException):
        return f"{type(value).__name__}: {redact_text(str(value), redact_pii=redact_pii)}"

    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if is_sensitive_key(key_str):
                sanitized[key_str] = REDACTED_MARKER
                continue
            pii_kind = _classify_pii_key(key_str) if redact_pii else None
            if pii_kind is not None and not isinstance(v, (dict, list, tuple)):
                if pii_kind == "email":
                    sanitized[key_str] = _mask_email(str(v))
                elif pii_kind == "phone":
                    sanitized[key_str] = REDACTED_PHONE_MARKER
                else:
                    sanitized[key_str] = REDACTED_TCKN_MARKER
                continue
            sanitized[key_str] = sanitize_data(
                v, redact_pii=redact_pii, _depth=_depth + 1
            )
        return sanitized

    if isinstance(value, (list, tuple)):
        return [sanitize_data(item, redact_pii=redact_pii, _depth=_depth + 1) for item in value]

    if isinstance(value, str):
        stripped = value.strip()
        if (
            len(stripped) <= _MAX_EMBEDDED_JSON_CHARS
            and ((stripped.startswith("{") and stripped.endswith("}"))
                 or (stripped.startswith("[") and stripped.endswith("]")))
        ):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                parsed = None
            if isinstance(parsed, (dict, list)):
                cleaned_embedded = sanitize_data(
                    parsed, redact_pii=redact_pii, _depth=_depth + 1
                )
                return json.dumps(
                    cleaned_embedded, ensure_ascii=False, separators=(",", ":")
                )
        return redact_text(value, redact_pii=redact_pii)

    return value


def sanitize_log_data(value: Any) -> Any:
    """Recursively redact secrets AND PII (email, phone, TCKN, IBAN) for application logs."""
    return sanitize_data(value, redact_pii=True)


class RedactionFilter(logging.Filter):
    """Logging filter that injects correlation_id and strips sensitive values."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.correlation_id = correlation_id_ctx.get("-")
        if isinstance(record.msg, str):
            record.msg = redact_text(record.msg, redact_pii=True)
        if record.args:
            if isinstance(record.args, dict):
                cleaned_args = sanitize_log_data(record.args)
                if isinstance(cleaned_args, dict):
                    record.args = cleaned_args
            elif isinstance(record.args, tuple):
                record.args = tuple(sanitize_log_data(arg) for arg in record.args)
        extra_payload = getattr(record, "extra_data", None)
        if extra_payload is not None:
            record.extra_data = sanitize_log_data(extra_payload)
        return True


class JsonLogFormatter(logging.Formatter):
    """Formats log records as single-line structured UTC JSON."""

    def format(self, record: logging.LogRecord) -> str:
        log_obj: dict[str, Any] = {
            "timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "level": record.levelname,
            "logger": record.name,
            "correlation_id": getattr(record, "correlation_id", "-"),
            "message": redact_text(record.getMessage(), redact_pii=True),
        }
        extra_data = getattr(record, "extra_data", None)
        if isinstance(extra_data, dict) and extra_data:
            log_obj["context"] = sanitize_log_data(extra_data)
        if record.exc_info:
            exc_type, exc_val, _exc_tb = record.exc_info
            log_obj["exception_type"] = exc_type.__name__ if exc_type else "Exception"
            if exc_val is not None:
                log_obj["exception_message"] = redact_text(
                    str(exc_val), redact_pii=True
                )[:500]
        return json.dumps(log_obj, ensure_ascii=False, separators=(",", ":"))


def configure_logging(level: str = "INFO") -> None:
    """Configure root and application loggers with JSON output and redaction."""
    root_logger = logging.getLogger()
    root_logger.setLevel(getattr(logging, level.upper(), logging.INFO))

    handler = logging.StreamHandler()
    handler.setFormatter(JsonLogFormatter())
    handler.addFilter(RedactionFilter())

    root_logger.handlers.clear()
    root_logger.addHandler(handler)

    for uvicorn_logger_name in ("uvicorn.access", "uvicorn.error"):
        uv_logger = logging.getLogger(uvicorn_logger_name)
        uv_logger.handlers.clear()
        uv_logger.propagate = True
