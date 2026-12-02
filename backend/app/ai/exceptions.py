"""Safe, classified exceptions and error sanitization for Phase 5 document processing."""

from __future__ import annotations

import re

from app.core.exceptions import AppError
from app.core.logging import redact_text

_WIN_DRIVE_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s\"';,)\]]+")
_WIN_UNC_PATH_RE = re.compile(r"\\\\[^\s\"';,)\]]+")
_POSIX_ABS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.:])/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]*"
)


def sanitize_processing_error_message(raw: str, *, max_len: int = 240) -> str:
    """Strip filesystem paths, mask secrets/PII, and cap length for safe error reporting."""
    without_paths = _WIN_DRIVE_PATH_RE.sub("[PATH]", raw)
    without_paths = _WIN_UNC_PATH_RE.sub("[PATH]", without_paths)
    without_paths = _POSIX_ABS_PATH_RE.sub("[PATH]", without_paths)
    redacted = redact_text(without_paths, redact_pii=True)
    collapsed = " ".join(redacted.split())
    if not collapsed:
        return "Document processing error."
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 3].rstrip() + "..."


class DocumentProcessingError(AppError):
    """Classified safe failure from isolated PDF/image/OCR processing."""

    status_code: int = 422
    default_code: str = "DOCUMENT_PROCESSING_FAILED"

    def __init__(
        self,
        message: str,
        *,
        error_code: str | None = None,
        status_code: int | None = None,
        retryable: bool = False,
        headers: dict[str, str] | None = None,
    ) -> None:
        safe_msg = sanitize_processing_error_message(message)
        super().__init__(safe_msg, error_code=error_code, headers=headers)
        if status_code is not None:
            self.status_code = status_code
        self.retryable = retryable


class AIProviderError(AppError):
    """Classified safe failure from AI extraction provider or HTTP/SSRF guard."""

    status_code: int = 502
    default_code: str = "AI_PROVIDER_ERROR"

    def __init__(
        self,
        message: str,
        *,
        error_code: str | None = None,
        status_code: int | None = None,
        retryable: bool = False,
        headers: dict[str, str] | None = None,
    ) -> None:
        safe_msg = sanitize_processing_error_message(message)
        super().__init__(safe_msg, error_code=error_code, headers=headers)
        if status_code is not None:
            self.status_code = status_code
        self.retryable = retryable
