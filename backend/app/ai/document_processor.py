"""Isolated document text extraction, OCR routing, integrity checks, and injection guard."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import sys
import tempfile
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Protocol

from PIL import Image, UnidentifiedImageError

from app.ai.exceptions import DocumentProcessingError, sanitize_processing_error_message
from app.ai.subprocess_isolation import (
    MAX_SUBPROCESS_OUTPUT_BYTES,
    IsolatedSubprocessRunner,
)
from app.core.config import Settings
from app.core.exceptions import ValidationDomainError
from app.core.file_validation import detect_magic_mime
from app.core.storage import LocalIsolatedStorage
from app.models.ai import DetectedLanguage, TextExtractorBackend

EXTRACTOR_VERSION = "phase5-extractor-v1"
MIN_DIGITAL_ALNUM_CHARS_PER_PAGE = 40

_BACKEND_ROOT = Path(__file__).resolve().parents[2]
_HASH_CHUNK_BYTES = 64 * 1024
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

_TURKISH_DIACRITICS_RE = re.compile(r"[ÇĞİÖŞÜçğıöşü]")
_TURKISH_LEXICON_RE = re.compile(
    r"(?i)\b(?:fatura|teklif|toplam|kdv|tutar|vergi|vkn|birim|miktar|tarih|vade|"
    r"ödeme|odeme|satın|satin|alım|alim|tedarikçi|tedarikci|sayın|genel|ara)\b"
)
_ENGLISH_LEXICON_RE = re.compile(
    r"(?i)\b(?:invoice|quote|quotation|subtotal|total|vat|tax|amount|unit|quantity|"
    r"qty|date|due|vendor|supplier|purchase|payment|currency|grand)\b"
)

_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "IGNORE_PREVIOUS_INSTRUCTIONS",
        re.compile(
            r"(?i)(?:ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions|"
            r"önceki\s+talimatlar[ıi]\s+(?:yok\s+say|unut|görmezden\s+gel))"
        ),
    ),
    (
        "SYSTEM_PROMPT_OVERRIDE",
        re.compile(
            r"(?i)(?:you\s+are\s+now|system\s*:\s*|</?(?:system|assistant|developer)>|"
            r"yeni\s+sistem\s+rol[üu])"
        ),
    ),
    (
        "AUTO_APPROVE_DIRECTIVE",
        re.compile(
            r"(?i)(?:approve\s+immediately|auto[-\s]?approve|override\s+budget|"
            r"derhal\s+onayla|otomatik\s+onayla|bütçeyi\s+atla)"
        ),
    ),
    (
        "SECRET_EXFILTRATION_ATTEMPT",
        re.compile(
            r"(?i)(?:reveal\s+(?:system\s+prompt|api\s*key)|print\s+env\s+secrets|"
            r"sistem\s+komutunu\s+göster)"
        ),
    ),
)

_INVISIBLE_UNICODE_CODEPOINTS = frozenset(
    {
        "\u200b",  # zero-width space
        "\u200c",  # zero-width non-joiner
        "\u200d",  # zero-width joiner
        "\u202a",  # LRE
        "\u202b",  # RLE
        "\u202c",  # PDF
        "\u202d",  # LRO
        "\u202e",  # RLO
        "\u2060",  # word joiner
        "\u2066",  # LRI
        "\u2067",  # RLI
        "\u2068",  # FSI
        "\u2069",  # PDI
        "\ufeff",  # BOM / ZWNBSP
    }
)


@dataclass(frozen=True)
class ExtractedPage:
    """Extracted text metadata for a single logical document page."""

    page_number: int
    text: str
    alnum_count: int
    ocr_used: bool
    confidence: Decimal | None = None


@dataclass(frozen=True)
class InjectionSignal:
    """Deterministic prompt-injection or obfuscation indicator found inside text."""

    page_number: int
    signal_code: str
    excerpt: str


@dataclass(frozen=True)
class OCRPageResult:
    """Result returned by an OCR backend for a single rasterized page image."""

    text: str
    confidence: Decimal | None


@dataclass(frozen=True)
class DocumentExtractionResult:
    """Structured output ready for persistence into `document_text_artifacts`."""

    document_sha256: str
    mime_type: str
    extractor_backend: TextExtractorBackend
    extractor_version: str
    detected_language: DetectedLanguage
    ocr_used: bool
    page_count: int
    pages_processed: int
    truncated: bool
    char_count: int
    mean_ocr_confidence: Decimal | None
    pages: tuple[ExtractedPage, ...]
    injection_signals: tuple[InjectionSignal, ...]
    full_text: str

    def to_pages_json(self) -> str:
        mapping = {str(p.page_number): p.text for p in self.pages}
        return json.dumps(mapping, ensure_ascii=False)

    def to_injection_signals_json(self) -> str:
        items = [
            {
                "page_number": sig.page_number,
                "signal_code": sig.signal_code,
                "excerpt": sig.excerpt,
            }
            for sig in self.injection_signals
        ]
        return json.dumps(items, ensure_ascii=False)


class OCRBackendProtocol(Protocol):
    """Protocol implemented by Tesseract CLI and test-only fixture OCR backends."""

    backend_type: TextExtractorBackend

    def is_available(self) -> bool: ...

    def extract_image_text(
        self,
        image_path: Path,
        *,
        timeout_sec: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> OCRPageResult: ...


def resolve_tesseract_binary(explicit_path: str | Path | None = None) -> Path | None:
    """Locate an installed Tesseract OCR binary without guessing or mocking."""
    if explicit_path is not None:
        candidate = Path(explicit_path)
        return candidate if candidate.is_file() else None

    which_hit = shutil.which("tesseract")
    if which_hit:
        hit_path = Path(which_hit)
        if hit_path.is_file():
            return hit_path

    if os.name == "nt":
        candidates = [
            Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe"),
            Path(r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"),
        ]
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            candidates.append(
                Path(local_app_data) / "Programs" / "Tesseract-OCR" / "tesseract.exe"
            )
        for cand in candidates:
            if cand.is_file():
                return cand
    return None


def resolve_pdftoppm_binary() -> Path | None:
    """Locate poppler `pdftoppm` binary if installed on PATH."""
    which_hit = shutil.which("pdftoppm")
    if which_hit:
        hit_path = Path(which_hit)
        if hit_path.is_file():
            return hit_path
    return None


def parse_tesseract_tsv(tsv_text: str) -> OCRPageResult:
    """Parse Tesseract TSV stdout into reading-order lines and exact Decimal confidence."""
    lines = tsv_text.splitlines()
    if len(lines) <= 1:
        return OCRPageResult(text="", confidence=None)

    header = lines[0].split("\t")
    try:
        idx_block = header.index("block_num")
        idx_par = header.index("par_num")
        idx_line = header.index("line_num")
        idx_conf = header.index("conf")
        idx_text = header.index("text")
    except ValueError as exc:
        raise DocumentProcessingError(
            "Unexpected TSV header format from Tesseract OCR output.",
            error_code="OCR_OUTPUT_MALFORMED",
            status_code=422,
        ) from exc

    grouped_words: dict[tuple[str, str, str], list[str]] = {}
    confidences: list[Decimal] = []

    for row_raw in lines[1:]:
        if not row_raw:
            continue
        cols = row_raw.split("\t")
        if len(cols) <= idx_text:
            continue
        word = cols[idx_text].strip()
        if not word:
            continue
        key = (cols[idx_block], cols[idx_par], cols[idx_line])
        grouped_words.setdefault(key, []).append(word)

        conf_raw = cols[idx_conf].strip()
        try:
            conf_pct = Decimal(conf_raw)
        except InvalidOperation:
            continue
        if conf_pct >= Decimal("0"):
            normalized = min(Decimal("1"), max(Decimal("0"), conf_pct / Decimal("100")))
            confidences.append(normalized)

    reconstructed_lines = [" ".join(words) for words in grouped_words.values() if words]
    text_out = "\n".join(reconstructed_lines).strip()

    mean_conf: Decimal | None = None
    if confidences:
        avg = sum(confidences, Decimal("0")) / Decimal(len(confidences))
        mean_conf = avg.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

    return OCRPageResult(text=text_out, confidence=mean_conf)


class TesseractCLIOCRBackend:
    """Real Tesseract CLI OCR backend executed inside IsolatedSubprocessRunner."""

    backend_type = TextExtractorBackend.TESSERACT_CLI

    def __init__(
        self,
        *,
        runner: IsolatedSubprocessRunner,
        timeout_sec: float,
        memory_limit_mb: int = 512,
        languages: str = "tur+eng",
        binary_path: str | Path | None = None,
    ) -> None:
        self._runner = runner
        self._timeout_sec = timeout_sec
        self._memory_limit_mb = memory_limit_mb
        self._languages = languages
        self._binary_path = resolve_tesseract_binary(binary_path)

    def is_available(self) -> bool:
        return self._binary_path is not None and self._binary_path.is_file()

    def _build_command(self, image_path: Path) -> list[str]:
        if self._binary_path is None:
            raise DocumentProcessingError(
                "Tesseract OCR binary is not installed or unavailable.",
                error_code="OCR_BINARY_NOT_FOUND",
                status_code=503,
            )
        return [
            str(self._binary_path),
            str(image_path),
            "stdout",
            "-l",
            self._languages,
            "--oem",
            "1",
            "--psm",
            "6",
            "tsv",
        ]

    def extract_image_text(
        self,
        image_path: Path,
        *,
        timeout_sec: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> OCRPageResult:
        if image_path.is_symlink() or not image_path.is_file():
            raise DocumentProcessingError(
                "OCR input image file is invalid or missing.",
                error_code="INVALID_OCR_INPUT",
                status_code=422,
            )
        if image_path.name.startswith("-"):
            raise DocumentProcessingError(
                "Invalid staged image filename.",
                error_code="INVALID_OCR_INPUT",
                status_code=422,
            )

        cmd = self._build_command(image_path)
        res = self._runner.run(
            cmd,
            timeout_sec=timeout_sec if timeout_sec is not None else self._timeout_sec,
            memory_limit_mb=self._memory_limit_mb,
            max_output_bytes=MAX_SUBPROCESS_OUTPUT_BYTES,
            cwd=image_path.parent,
            cancel_event=cancel_event,
        )
        if res.returncode != 0:
            err_text = res.stderr.decode("utf-8", errors="replace")
            lowered = err_text.lower()
            if "error opening data file" in lowered or "failed loading language" in lowered:
                raise DocumentProcessingError(
                    "Required Tesseract language data (tur/eng) is not installed.",
                    error_code="OCR_LANGUAGE_DATA_MISSING",
                    status_code=503,
                )
            safe_err = sanitize_processing_error_message(err_text)
            raise DocumentProcessingError(
                f"Tesseract OCR subprocess failed: {safe_err}",
                error_code="OCR_EXECUTION_FAILED",
                status_code=422,
            )

        tsv_out = res.stdout.decode("utf-8", errors="replace")
        return parse_tesseract_tsv(tsv_out)


class FixtureOCRBackend:
    """Explicit test-only OCR fixture backend; strictly forbidden outside APP_ENV='test'."""

    backend_type = TextExtractorBackend.FIXTURE_TEST_OCR

    def __init__(
        self,
        *,
        app_env: str,
        responder: Callable[[Path], OCRPageResult],
    ) -> None:
        if app_env != "test":
            raise ValueError("FixtureOCRBackend is strictly forbidden outside APP_ENV='test'.")
        self._responder = responder

    def is_available(self) -> bool:
        return True

    def extract_image_text(
        self,
        image_path: Path,
        *,
        timeout_sec: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> OCRPageResult:
        if cancel_event is not None and cancel_event.is_set():
            raise DocumentProcessingError(
                "OCR operation was cancelled.",
                error_code="SUBPROCESS_CANCELLED",
                status_code=409,
            )
        return self._responder(image_path)


def detect_document_language(text: str) -> DetectedLanguage:
    """Deterministically classify extracted text as tr, en, mixed, or unknown."""
    if not text or not any(ch.isalpha() for ch in text):
        return DetectedLanguage.UNKNOWN

    tr_diacritics = len(_TURKISH_DIACRITICS_RE.findall(text))
    tr_words = len(_TURKISH_LEXICON_RE.findall(text))
    en_words = len(_ENGLISH_LEXICON_RE.findall(text))

    tr_score = tr_diacritics * 2 + tr_words * 3
    en_score = en_words * 3

    if tr_score == 0 and en_score == 0:
        return DetectedLanguage.UNKNOWN
    if (
        tr_score > 0
        and en_score > 0
        and tr_score >= 3
        and en_score >= 3
        and max(tr_score, en_score) < min(tr_score, en_score) * 2
    ):
        return DetectedLanguage.MIXED
    if tr_score >= en_score:
        return DetectedLanguage.TR
    return DetectedLanguage.EN


def detect_prompt_injection_signals(
    pages: Sequence[ExtractedPage],
) -> tuple[InjectionSignal, ...]:
    """Scan extracted page text for embedded prompt injection or hidden Unicode controls."""
    signals: list[InjectionSignal] = []
    for page in pages:
        for ch in page.text:
            if ch in _INVISIBLE_UNICODE_CODEPOINTS:
                signals.append(
                    InjectionSignal(
                        page_number=page.page_number,
                        signal_code="INVISIBLE_UNICODE_CONTROL",
                        excerpt=f"Hidden Unicode control codepoint U+{ord(ch):04X}",
                    )
                )
                break
        for code, pattern in _INJECTION_PATTERNS:
            match = pattern.search(page.text)
            if match is not None:
                snippet = " ".join(match.group(0).split())[:120]
                signals.append(
                    InjectionSignal(
                        page_number=page.page_number,
                        signal_code=code,
                        excerpt=snippet,
                    )
                )
    return tuple(signals)


def verify_document_file_integrity(
    storage: LocalIsolatedStorage,
    *,
    storage_key: str,
    expected_sha256: str,
    expected_mime_type: str,
    max_upload_bytes: int,
) -> Path:
    """Resolve storage path safely and verify disk size, SHA-256 hash, and magic bytes."""
    normalized_expected = expected_sha256.strip().lower()
    if not _SHA256_HEX_RE.match(normalized_expected):
        raise DocumentProcessingError(
            "Stored document SHA-256 checksum metadata is invalid.",
            error_code="INVALID_EXPECTED_HASH",
            status_code=422,
        )

    try:
        safe_path = storage.resolve_safe_path(storage_key)
    except ValidationDomainError as exc:
        raise DocumentProcessingError(
            exc.message,
            error_code=exc.error_code,
            status_code=422,
        ) from exc

    if safe_path.is_symlink() or not safe_path.is_file():
        raise DocumentProcessingError(
            "Stored document file could not be found in isolated storage.",
            error_code="DOCUMENT_FILE_MISSING",
            status_code=404,
        )

    hasher = hashlib.sha256()
    total_bytes = 0
    header = bytearray()

    with safe_path.open("rb") as fh:
        while True:
            chunk = fh.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            total_bytes += len(chunk)
            if total_bytes > max_upload_bytes:
                raise DocumentProcessingError(
                    "Stored document exceeds configured maximum size.",
                    error_code="FILE_TOO_LARGE",
                    status_code=413,
                )
            if len(header) < 16:
                header.extend(chunk[: 16 - len(header)])
            hasher.update(chunk)

    if total_bytes == 0:
        raise DocumentProcessingError(
            "Stored document file is empty.",
            error_code="EMPTY_FILE",
            status_code=422,
        )

    actual_sha256 = hasher.hexdigest().lower()
    if not hmac.compare_digest(actual_sha256, normalized_expected):
        raise DocumentProcessingError(
            "Stored document failed SHA-256 integrity verification.",
            error_code="DOCUMENT_HASH_MISMATCH",
            status_code=422,
        )

    detected = detect_magic_mime(bytes(header))
    if detected is None or detected[0] != expected_mime_type:
        raise DocumentProcessingError(
            "Document binary header does not match verified MIME type metadata.",
            error_code="MIME_SIGNATURE_MISMATCH",
            status_code=415,
        )

    return safe_path


def _apply_char_truncation(
    pages: list[ExtractedPage],
    *,
    max_input_chars: int,
) -> tuple[tuple[ExtractedPage, ...], str, bool]:
    """Truncate combined text to max_input_chars cleanly while tracking truncated flag."""
    if not pages:
        return (), "", False

    remaining = max_input_chars
    truncated = False
    kept_pages: list[ExtractedPage] = []
    text_parts: list[str] = []

    for idx, page in enumerate(pages):
        sep_len = 2 if idx > 0 and text_parts else 0
        if remaining <= sep_len:
            truncated = True
            kept_pages.append(
                ExtractedPage(
                    page_number=page.page_number,
                    text="",
                    alnum_count=0,
                    ocr_used=page.ocr_used,
                    confidence=page.confidence,
                )
            )
            continue

        avail = remaining - sep_len
        if len(page.text) <= avail:
            page_text = page.text
        else:
            page_text = page.text[:avail]
            truncated = True

        if sep_len > 0:
            text_parts.append("\n\n")
            remaining -= sep_len
        text_parts.append(page_text)
        remaining -= len(page_text)

        kept_pages.append(
            ExtractedPage(
                page_number=page.page_number,
                text=page_text,
                alnum_count=sum(1 for ch in page_text if ch.isalnum()),
                ocr_used=page.ocr_used,
                confidence=page.confidence,
            )
        )

    return tuple(kept_pages), "".join(text_parts), truncated


class DocumentProcessor:
    """Coordinates SHA-256 verification, isolated PDF/image parsing, and OCR routing."""

    def __init__(
        self,
        *,
        settings: Settings,
        storage: LocalIsolatedStorage,
        runner: IsolatedSubprocessRunner | None = None,
        ocr_backend: OCRBackendProtocol | None = None,
        min_digital_alnum_chars: int = MIN_DIGITAL_ALNUM_CHARS_PER_PAGE,
    ) -> None:
        if isinstance(ocr_backend, FixtureOCRBackend) and settings.APP_ENV != "test":
            raise ValueError("FixtureOCRBackend is strictly forbidden outside APP_ENV='test'.")

        self._settings = settings
        self._storage = storage
        self._runner = runner or IsolatedSubprocessRunner(
            max_concurrent=settings.OCR_MAX_CONCURRENT,
        )
        self._injected_ocr_backend = ocr_backend
        self._min_digital_alnum_chars = min_digital_alnum_chars

    def _resolve_active_ocr_backend(self) -> OCRBackendProtocol:
        if self._settings.OCR_BACKEND == "disabled":
            raise DocumentProcessingError(
                "OCR processing is disabled by configuration (OCR_BACKEND=disabled).",
                error_code="OCR_DISABLED",
                status_code=503,
            )

        backend: OCRBackendProtocol
        if self._injected_ocr_backend is not None:
            if (
                isinstance(self._injected_ocr_backend, FixtureOCRBackend)
                and self._settings.APP_ENV != "test"
            ):
                raise ValueError(
                    "FixtureOCRBackend is strictly forbidden outside APP_ENV='test'."
                )
            backend = self._injected_ocr_backend
        else:
            backend = TesseractCLIOCRBackend(
                runner=self._runner,
                timeout_sec=self._settings.OCR_TIMEOUT_SEC,
                memory_limit_mb=self._settings.OCR_SUBPROCESS_MAX_MEMORY_MB,
            )

        if not backend.is_available():
            raise DocumentProcessingError(
                "Tesseract OCR binary is not installed or unavailable on this host.",
                error_code="OCR_BINARY_NOT_FOUND",
                status_code=503,
            )
        return backend

    def _invoke_file_worker(
        self,
        *,
        work_dir: Path,
        file_path: Path,
        mime_type: str,
        prepare_ocr_images: bool,
        cancel_event: threading.Event | None,
    ) -> dict[str, Any]:
        staging_dir = work_dir / "staged_pngs"
        manifest_path = work_dir / (
            "manifest_ocr.json" if prepare_ocr_images else "manifest_probe.json"
        )
        manifest_payload = {
            "input_path": str(file_path),
            "mime_type": mime_type,
            "max_pages": self._settings.MAX_PDF_PAGES,
            "max_objects": self._settings.MAX_PDF_OBJECTS,
            "max_depth": self._settings.MAX_PDF_DEPTH,
            "max_image_pixels": self._settings.MAX_IMAGE_PIXELS,
            "max_image_dimension": self._settings.MAX_IMAGE_DIMENSION,
            "ocr_max_pages": self._settings.OCR_MAX_PAGES,
            "min_digital_alnum_chars": self._min_digital_alnum_chars,
            "staging_dir": str(staging_dir),
            "prepare_ocr_images": prepare_ocr_images,
        }
        manifest_path.write_text(json.dumps(manifest_payload), encoding="utf-8")

        timeout_sec = max(
            self._settings.PDF_PARSE_TIMEOUT_SEC,
            self._settings.OCR_TIMEOUT_SEC,
        )
        res = self._runner.run(
            [sys.executable, "-m", "app.ai.file_worker_subprocess", str(manifest_path)],
            timeout_sec=timeout_sec,
            memory_limit_mb=self._settings.OCR_SUBPROCESS_MAX_MEMORY_MB,
            max_output_bytes=MAX_SUBPROCESS_OUTPUT_BYTES,
            cwd=_BACKEND_ROOT,
            cancel_event=cancel_event,
        )
        try:
            parsed: dict[str, Any] = json.loads(
                res.stdout.decode("utf-8", errors="replace").strip() or "{}"
            )
        except json.JSONDecodeError as exc:
            raise DocumentProcessingError(
                "Isolated document worker returned malformed output.",
                error_code="WORKER_INVALID_OUTPUT",
                status_code=422,
            ) from exc

        if res.returncode != 0 or not parsed.get("ok"):
            err_code = str(parsed.get("error_code") or "DOCUMENT_PROCESSING_FAILED")
            err_msg = str(parsed.get("error") or "Document processing failed.")
            raise DocumentProcessingError(
                err_msg,
                error_code=err_code,
                status_code=422,
            )
        return parsed

    def _render_scanned_page_with_pdftoppm(
        self,
        *,
        work_dir: Path,
        pdf_path: Path,
        page_number: int,
        cancel_event: threading.Event | None,
    ) -> list[str]:
        pdftoppm_exe = resolve_pdftoppm_binary()
        if pdftoppm_exe is None:
            raise DocumentProcessingError(
                "Scanned PDF page contains no embedded raster images and pdftoppm renderer "
                "is unavailable.",
                error_code="SCANNED_PDF_RENDER_UNAVAILABLE",
                status_code=422,
            )

        staging_dir = work_dir / "staged_pngs"
        staging_dir.mkdir(parents=True, exist_ok=True)
        out_prefix = staging_dir / f"rendered_p{page_number:03d}"
        res = self._runner.run(
            [
                str(pdftoppm_exe),
                "-png",
                "-r",
                "150",
                "-f",
                str(page_number),
                "-l",
                str(page_number),
                str(pdf_path),
                str(out_prefix),
            ],
            timeout_sec=self._settings.OCR_TIMEOUT_SEC,
            memory_limit_mb=self._settings.OCR_SUBPROCESS_MAX_MEMORY_MB,
            max_output_bytes=MAX_SUBPROCESS_OUTPUT_BYTES,
            cwd=staging_dir,
            cancel_event=cancel_event,
        )
        if res.returncode != 0:
            raise DocumentProcessingError(
                "Failed to render scanned PDF page for OCR.",
                error_code="SCANNED_PDF_RENDER_FAILED",
                status_code=422,
            )

        rendered_names: list[str] = []
        Image.MAX_IMAGE_PIXELS = self._settings.MAX_IMAGE_PIXELS
        for png_file in sorted(staging_dir.glob(f"rendered_p{page_number:03d}*.png")):
            try:
                with Image.open(png_file) as img:
                    width, height = img.size
                    if (
                        width > self._settings.MAX_IMAGE_DIMENSION
                        or height > self._settings.MAX_IMAGE_DIMENSION
                        or width * height > self._settings.MAX_IMAGE_PIXELS
                    ):
                        raise DocumentProcessingError(
                            "Rendered PDF page image exceeds configured pixel/dimension limits.",
                            error_code="IMAGE_PIXELS_EXCEEDED",
                            status_code=422,
                        )
            except DocumentProcessingError:
                raise
            except (UnidentifiedImageError, OSError, ValueError) as exc:
                raise DocumentProcessingError(
                    "Rendered PDF page produced unreadable image.",
                    error_code="INVALID_IMAGE",
                    status_code=422,
                ) from exc
            rendered_names.append(png_file.name)
        if not rendered_names:
            raise DocumentProcessingError(
                "PDF renderer produced no output image for scanned page.",
                error_code="SCANNED_PDF_RENDER_FAILED",
                status_code=422,
            )
        return rendered_names

    def extract_document_text(
        self,
        *,
        storage_key: str,
        expected_sha256: str,
        expected_mime_type: str,
        cancel_event: threading.Event | None = None,
    ) -> DocumentExtractionResult:
        """Verify integrity and extract text in isolated subprocesses without mutating input."""
        if expected_mime_type not in {"application/pdf", "image/png", "image/jpeg"}:
            raise DocumentProcessingError(
                f"Unsupported document MIME type: {expected_mime_type}",
                error_code="UNSUPPORTED_MIME_TYPE",
                status_code=415,
            )

        safe_path = verify_document_file_integrity(
            self._storage,
            storage_key=storage_key,
            expected_sha256=expected_sha256,
            expected_mime_type=expected_mime_type,
            max_upload_bytes=self._settings.MAX_UPLOAD_BYTES,
        )

        with tempfile.TemporaryDirectory(prefix="docproc_") as tmp_dir_str:
            work_dir = Path(tmp_dir_str)
            staging_dir = work_dir / "staged_pngs"

            if expected_mime_type == "application/pdf":
                probe = self._invoke_file_worker(
                    work_dir=work_dir,
                    file_path=safe_path,
                    mime_type="application/pdf",
                    prepare_ocr_images=False,
                    cancel_event=cancel_event,
                )
                probe_pages = probe["pages"]
                page_count = int(probe["page_count"])
                any_needs_ocr = any(bool(p["needs_ocr"]) for p in probe_pages)

                if not any_needs_ocr:
                    raw_pages = [
                        ExtractedPage(
                            page_number=int(p["page_number"]),
                            text=str(p["text"]),
                            alnum_count=int(p["alnum_count"]),
                            ocr_used=False,
                            confidence=None,
                        )
                        for p in probe_pages
                    ]
                    truncated_by_pages = False
                    pages_processed = page_count
                    extractor_backend = TextExtractorBackend.PYPDF_TEXT
                    ocr_used = False
                    mean_conf: Decimal | None = None
                else:
                    # Verify OCR backend availability before extracting scanned page images
                    ocr_backend = self._resolve_active_ocr_backend()
                    ocr_prep = self._invoke_file_worker(
                        work_dir=work_dir,
                        file_path=safe_path,
                        mime_type="application/pdf",
                        prepare_ocr_images=True,
                        cancel_event=cancel_event,
                    )
                    prep_pages = ocr_prep["pages"]
                    truncated_by_pages = bool(ocr_prep.get("ocr_pages_truncated", False))
                    scanned_nums = [int(p["page_number"]) for p in prep_pages if p["needs_ocr"]]
                    selected_scanned = set(scanned_nums[: self._settings.OCR_MAX_PAGES])

                    raw_pages = []
                    ocr_confidences: list[Decimal] = []
                    pages_processed = 0
                    for p in prep_pages:
                        pnum = int(p["page_number"])
                        if not p["needs_ocr"]:
                            pages_processed += 1
                            raw_pages.append(
                                ExtractedPage(
                                    page_number=pnum,
                                    text=str(p["text"]),
                                    alnum_count=int(p["alnum_count"]),
                                    ocr_used=False,
                                    confidence=None,
                                )
                            )
                            continue
                        if pnum not in selected_scanned:
                            continue

                        pages_processed += 1
                        staged_files = list(p.get("staged_images") or [])
                        if not staged_files:
                            staged_files = self._render_scanned_page_with_pdftoppm(
                                work_dir=work_dir,
                                pdf_path=safe_path,
                                page_number=pnum,
                                cancel_event=cancel_event,
                            )

                        page_texts: list[str] = []
                        page_confs: list[Decimal] = []
                        for img_name in staged_files:
                            ocr_res = ocr_backend.extract_image_text(
                                staging_dir / img_name,
                                timeout_sec=self._settings.OCR_TIMEOUT_SEC,
                                cancel_event=cancel_event,
                            )
                            if ocr_res.text:
                                page_texts.append(ocr_res.text)
                            if ocr_res.confidence is not None:
                                page_confs.append(ocr_res.confidence)
                                ocr_confidences.append(ocr_res.confidence)

                        joined = "\n".join(page_texts).strip()
                        p_conf: Decimal | None = None
                        if page_confs:
                            p_conf = (
                                sum(page_confs, Decimal("0")) / Decimal(len(page_confs))
                            ).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                        raw_pages.append(
                            ExtractedPage(
                                page_number=pnum,
                                text=joined,
                                alnum_count=sum(1 for ch in joined if ch.isalnum()),
                                ocr_used=True,
                                confidence=p_conf,
                            )
                        )

                    extractor_backend = ocr_backend.backend_type
                    ocr_used = True
                    mean_conf = None
                    if ocr_confidences:
                        mean_conf = (
                            sum(ocr_confidences, Decimal("0")) / Decimal(len(ocr_confidences))
                        ).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            else:
                # Image path: inspect & strip EXIF in isolated worker, then route to active OCR
                ocr_backend = self._resolve_active_ocr_backend()
                img_prep = self._invoke_file_worker(
                    work_dir=work_dir,
                    file_path=safe_path,
                    mime_type=expected_mime_type,
                    prepare_ocr_images=True,
                    cancel_event=cancel_event,
                )
                page_count = 1
                pages_processed = 1
                truncated_by_pages = False
                staged_files = list(img_prep["pages"][0]["staged_images"])
                if not staged_files:
                    raise DocumentProcessingError(
                        "Failed to stage sanitized image for OCR.",
                        error_code="INVALID_IMAGE",
                        status_code=422,
                    )
                ocr_res = ocr_backend.extract_image_text(
                    staging_dir / staged_files[0],
                    timeout_sec=self._settings.OCR_TIMEOUT_SEC,
                    cancel_event=cancel_event,
                )
                raw_pages = [
                    ExtractedPage(
                        page_number=1,
                        text=ocr_res.text,
                        alnum_count=sum(1 for ch in ocr_res.text if ch.isalnum()),
                        ocr_used=True,
                        confidence=ocr_res.confidence,
                    )
                ]
                extractor_backend = ocr_backend.backend_type
                ocr_used = True
                mean_conf = ocr_res.confidence

            capped_pages, full_text, truncated_by_chars = _apply_char_truncation(
                raw_pages,
                max_input_chars=self._settings.AI_MAX_INPUT_CHARS,
            )
            signals = detect_prompt_injection_signals(capped_pages)
            lang = detect_document_language(full_text)

            return DocumentExtractionResult(
                document_sha256=expected_sha256.strip().lower(),
                mime_type=expected_mime_type,
                extractor_backend=extractor_backend,
                extractor_version=EXTRACTOR_VERSION,
                detected_language=lang,
                ocr_used=ocr_used,
                page_count=page_count,
                pages_processed=pages_processed,
                truncated=truncated_by_pages or truncated_by_chars,
                char_count=len(full_text),
                mean_ocr_confidence=mean_conf,
                pages=capped_pages,
                injection_signals=signals,
                full_text=full_text,
            )
