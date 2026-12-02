"""Domain exceptions and safe, non-leaking HTTP error payload helpers."""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    """Base application error carrying HTTP status and safe client error code."""

    status_code: int = 500
    default_code: str = "INTERNAL_ERROR"

    def __init__(
        self,
        message: str,
        *,
        error_code: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.error_code = error_code or self.default_code
        self.headers = headers or {}


class UnauthorizedError(AppError):
    status_code = 401
    default_code = "UNAUTHORIZED"


class ForbiddenError(AppError):
    status_code = 403
    default_code = "FORBIDDEN"


class NotFoundError(AppError):
    status_code = 404
    default_code = "NOT_FOUND"


class ConflictError(AppError):
    status_code = 409
    default_code = "CONFLICT"


class ValidationDomainError(AppError):
    status_code = 422
    default_code = "VALIDATION_ERROR"


class PayloadTooLargeError(AppError):
    status_code = 413
    default_code = "PAYLOAD_TOO_LARGE"


class UnsupportedMediaTypeError(AppError):
    status_code = 415
    default_code = "UNSUPPORTED_MEDIA_TYPE"


class RateLimitExceededError(AppError):
    status_code = 429
    default_code = "RATE_LIMIT_EXCEEDED"

    def __init__(
        self,
        message: str = "Rate limit exceeded. Please retry later.",
        *,
        retry_after: int = 60,
        error_code: str | None = None,
    ) -> None:
        super().__init__(
            message,
            error_code=error_code or self.default_code,
            headers={"Retry-After": str(max(1, retry_after))},
        )
        self.retry_after = max(1, retry_after)


class ServiceUnavailableError(AppError):
    status_code = 503
    default_code = "SERVICE_UNAVAILABLE"

    def __init__(
        self,
        message: str = "Service temporarily busy. Please retry shortly.",
        *,
        retry_after: int = 2,
        error_code: str | None = None,
    ) -> None:
        super().__init__(
            message,
            error_code=error_code or self.default_code,
            headers={"Retry-After": str(max(1, retry_after))},
        )
        self.retry_after = max(1, retry_after)


def build_error_payload(
    *,
    error_code: str,
    message: str,
    correlation_id: str,
) -> dict[str, Any]:
    """Build a uniform error envelope that never leaks stack traces or DB internals."""
    return {
        "error": {
            "code": error_code,
            "message": message,
            "correlation_id": correlation_id,
        }
    }
