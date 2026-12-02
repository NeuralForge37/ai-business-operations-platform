"""Chunked file upload validation, magic-byte checks, Pillow image guard, and SHA-256."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from fastapi import UploadFile
from PIL import Image, UnidentifiedImageError

from app.core.config import Settings
from app.core.exceptions import (
    PayloadTooLargeError,
    UnsupportedMediaTypeError,
    ValidationDomainError,
)
from app.core.pdf_inspector import inspect_pdf_isolated

_CHUNK_SIZE = 64 * 1024  # 64 KiB

_ALLOWED_EXTENSIONS = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}

_SAFE_FILENAME_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")


class MalwareScanner(Protocol):
    """Pluggable malware scanner hook (e.g., ClamAV in production)."""

    def scan_file(self, path: Path) -> None:
        """Raise ValidationDomainError if malware is detected."""
        ...


class NoOpMalwareScanner:
    """Default local scanner placeholder when external AV daemon is not configured."""

    def scan_file(self, path: Path) -> None:
        return None


@dataclass(frozen=True)
class ValidatedUploadInfo:
    original_filename_sanitized: str
    mime_type_verified: str
    verified_ext: str
    size_bytes: int
    sha256_hash: str
    page_count: int | None
    image_width: int | None
    image_height: int | None


def sanitize_filename(raw_filename: str | None) -> tuple[str, str]:
    """Strip path traversal components and validate allowed extension."""
    if not raw_filename:
        raise UnsupportedMediaTypeError(
            "Uploaded file must include a filename with a supported extension.",
            error_code="UNSUPPORTED_FILE_TYPE",
        )
    # Handle both Windows and POSIX separators regardless of host OS
    base_name = raw_filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not base_name or base_name in {".", ".."}:
        raise UnsupportedMediaTypeError(
            "Invalid filename.",
            error_code="UNSUPPORTED_FILE_TYPE",
        )

    suffix = Path(base_name).suffix.lower()
    if suffix not in _ALLOWED_EXTENSIONS:
        raise UnsupportedMediaTypeError(
            "Only PDF, PNG, and JPEG files are supported.",
            error_code="UNSUPPORTED_FILE_TYPE",
        )

    stem = Path(base_name).stem
    safe_stem = _SAFE_FILENAME_CHARS_RE.sub("_", stem).strip("._-") or "document"
    safe_name = f"{safe_stem[:180]}{suffix}"
    return safe_name, suffix


def detect_magic_mime(header: bytes) -> tuple[str, str] | None:
    """Identify verified MIME type and canonical extension solely from magic bytes."""
    if header.startswith(b"%PDF-"):
        return "application/pdf", ".pdf"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    return None


def stream_upload_to_temp_and_hash(
    upload_file: UploadFile,
    *,
    tmp_path: Path,
    max_bytes: int,
) -> tuple[int, str, bytes]:
    """Stream uploaded file in 64 KiB chunks to tmp_path while computing SHA-256."""
    hasher = hashlib.sha256()
    total_bytes = 0
    header_buf = bytearray()

    try:
        with tmp_path.open("wb") as out:
            while True:
                chunk = upload_file.file.read(_CHUNK_SIZE)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise PayloadTooLargeError(
                        f"File exceeds maximum allowed size of {max_bytes} bytes.",
                        error_code="FILE_TOO_LARGE",
                    )
                if len(header_buf) < 16:
                    needed = 16 - len(header_buf)
                    header_buf.extend(chunk[:needed])
                hasher.update(chunk)
                out.write(chunk)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    if total_bytes == 0:
        tmp_path.unlink(missing_ok=True)
        raise ValidationDomainError(
            "Uploaded file cannot be empty.",
            error_code="EMPTY_FILE",
        )

    return total_bytes, hasher.hexdigest(), bytes(header_buf)


def validate_and_inspect_upload(
    upload_file: UploadFile,
    *,
    tmp_path: Path,
    settings: Settings,
    scanner: MalwareScanner | None = None,
) -> ValidatedUploadInfo:
    """Validate extension, stream size, magic bytes, PDF/image safety, and malware hook."""
    safe_name, declared_ext = sanitize_filename(upload_file.filename)
    expected_mime = _ALLOWED_EXTENSIONS[declared_ext]

    size_bytes, sha256_hash, header = stream_upload_to_temp_and_hash(
        upload_file,
        tmp_path=tmp_path,
        max_bytes=settings.MAX_UPLOAD_BYTES,
    )

    try:
        detected = detect_magic_mime(header)
        if detected is None:
            raise UnsupportedMediaTypeError(
                "File content does not match supported PDF, PNG, or JPEG signatures.",
                error_code="INVALID_FILE_SIGNATURE",
            )
        verified_mime, canonical_ext = detected
        if verified_mime != expected_mime:
            raise UnsupportedMediaTypeError(
                "File extension does not match verified magic-byte content type.",
                error_code="MIME_EXTENSION_MISMATCH",
            )

        page_count: int | None = None
        image_width: int | None = None
        image_height: int | None = None

        if verified_mime == "application/pdf":
            pdf_res = inspect_pdf_isolated(
                tmp_path,
                max_pages=settings.MAX_PDF_PAGES,
                max_objects=settings.MAX_PDF_OBJECTS,
                max_depth=settings.MAX_PDF_DEPTH,
                timeout_sec=settings.PDF_PARSE_TIMEOUT_SEC,
            )
            page_count = pdf_res.page_count
        else:
            image_width, image_height = _inspect_image_file(
                tmp_path,
                expected_format="PNG" if verified_mime == "image/png" else "JPEG",
                max_pixels=settings.MAX_IMAGE_PIXELS,
                max_dimension=settings.MAX_IMAGE_DIMENSION,
            )

        if scanner is not None:
            scanner.scan_file(tmp_path)

        return ValidatedUploadInfo(
            original_filename_sanitized=safe_name,
            mime_type_verified=verified_mime,
            verified_ext=canonical_ext,
            size_bytes=size_bytes,
            sha256_hash=sha256_hash,
            page_count=page_count,
            image_width=image_width,
            image_height=image_height,
        )
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _inspect_image_file(
    path: Path,
    *,
    expected_format: str,
    max_pixels: int,
    max_dimension: int,
) -> tuple[int, int]:
    Image.MAX_IMAGE_PIXELS = max_pixels
    try:
        with Image.open(path) as img:
            img.verify()
        with Image.open(path) as img:
            if img.format != expected_format:
                raise UnsupportedMediaTypeError(
                    "Image structure does not match expected format.",
                    error_code="INVALID_IMAGE_FORMAT",
                )
            width, height = img.size
            if width <= 0 or height <= 0:
                raise ValidationDomainError(
                    "Image dimensions must be positive.",
                    error_code="INVALID_IMAGE",
                )
            if width > max_dimension or height > max_dimension:
                raise ValidationDomainError(
                    f"Image dimensions exceed {max_dimension}px limit.",
                    error_code="IMAGE_DIMENSIONS_EXCEEDED",
                )
            if width * height > max_pixels:
                raise ValidationDomainError(
                    f"Image pixel count exceeds {max_pixels} limit.",
                    error_code="IMAGE_PIXELS_EXCEEDED",
                )
            return width, height
    except (UnsupportedMediaTypeError, ValidationDomainError):
        raise
    except Image.DecompressionBombError as exc:
        raise ValidationDomainError(
            "Image decompression bomb detected.",
            error_code="IMAGE_PIXELS_EXCEEDED",
        ) from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise ValidationDomainError(
            "Corrupted or unreadable image file.",
            error_code="INVALID_IMAGE",
        ) from exc
