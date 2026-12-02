"""Child subprocess entrypoint for network-disabled PDF/image parsing and safe PNG staging."""

from __future__ import annotations

import io
import json
import socket
import sys
from pathlib import Path
from typing import Any

from PIL import Image, UnidentifiedImageError
from pypdf import PdfReader

from app.ai.exceptions import sanitize_processing_error_message
from app.core.pdf_inspector import inspect_pdf_file


class _BlockedWorkerSocket:
    """Stub replacing socket.socket inside the isolated document worker subprocess."""

    def __init__(self, *_args: object, **_kwargs: object) -> None:
        raise PermissionError("Network access is disabled inside isolated document worker.")


def _blocked_create_connection(*_args: object, **_kwargs: object) -> object:
    raise PermissionError("Network access is disabled inside isolated document worker.")


def disable_network_sockets() -> None:
    """Best-effort in-process network lockout prior to touching untrusted document bytes."""
    socket.socket = _BlockedWorkerSocket  # type: ignore[misc,assignment]
    socket.create_connection = _blocked_create_connection  # type: ignore[assignment]


def _classify_pdf_error(reason: str) -> str:
    lowered = reason.lower()
    if "encrypted" in lowered or "password" in lowered:
        return "PDF_ENCRYPTED"
    if "forbidden" in lowered:
        return "UNSAFE_PDF_STRUCTURE"
    if "page count" in lowered and "exceeds limit" in lowered:
        return "PDF_PAGE_LIMIT_EXCEEDED"
    if "object count" in lowered or "depth" in lowered:
        return "PDF_LIMIT_EXCEEDED"
    return "CORRUPT_PDF"


class _StructuredWorkerError(Exception):
    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code


def _save_sanitized_png(
    img: Image.Image,
    dest_path: Path,
    *,
    max_pixels: int,
    max_dimension: int,
) -> tuple[int, int]:
    width, height = img.size
    if width <= 0 or height <= 0:
        raise _StructuredWorkerError("INVALID_IMAGE", "Image dimensions must be positive.")
    if width > max_dimension or height > max_dimension:
        raise _StructuredWorkerError(
            "IMAGE_DIMENSIONS_EXCEEDED",
            f"Image dimensions exceed {max_dimension}px limit.",
        )
    if width * height > max_pixels:
        raise _StructuredWorkerError(
            "IMAGE_PIXELS_EXCEEDED",
            f"Image pixel count exceeds {max_pixels} limit.",
        )
    img.load()

    if img.mode in {"RGBA", "LA"} or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.split()[3])
        clean_img = background
    elif img.mode == "L":
        clean_img = img.copy()
    else:
        clean_img = img.convert("RGB")

    # Encoding fresh RGB/L pixels into PNG drops EXIF/XMP/comment metadata chunks
    clean_img.save(dest_path, format="PNG")
    return width, height


def _process_pdf(manifest: dict[str, Any]) -> dict[str, Any]:
    input_path = Path(str(manifest["input_path"]))
    max_pages = int(manifest["max_pages"])
    max_objects = int(manifest["max_objects"])
    max_depth = int(manifest["max_depth"])
    max_pixels = int(manifest["max_image_pixels"])
    max_dimension = int(manifest["max_image_dimension"])
    ocr_max_pages = int(manifest["ocr_max_pages"])
    min_alnum = int(manifest.get("min_digital_alnum_chars", 40))
    prepare_ocr_images = bool(manifest.get("prepare_ocr_images", False))
    staging_dir = Path(str(manifest["staging_dir"]))

    try:
        pdf_meta = inspect_pdf_file(
            input_path,
            max_pages=max_pages,
            max_objects=max_objects,
            max_depth=max_depth,
        )
    except ValueError as exc:
        msg = str(exc)
        raise _StructuredWorkerError(_classify_pdf_error(msg), msg) from exc

    Image.MAX_IMAGE_PIXELS = max_pixels
    try:
        reader = PdfReader(str(input_path), strict=False)
    except Exception as exc:
        raise _StructuredWorkerError("CORRUPT_PDF", f"Failed to read PDF: {exc}") from exc

    pages_out: list[dict[str, Any]] = []
    scanned_page_nums: list[int] = []

    for page_num, page in enumerate(reader.pages, start=1):
        try:
            raw_text = page.extract_text() or ""
        except Exception:
            raw_text = ""
        alnum_count = sum(1 for ch in raw_text if ch.isalnum())
        needs_ocr = alnum_count < min_alnum
        if needs_ocr:
            scanned_page_nums.append(page_num)
        pages_out.append(
            {
                "page_number": page_num,
                "text": raw_text,
                "alnum_count": alnum_count,
                "needs_ocr": needs_ocr,
                "staged_images": [],
            }
        )

    selected_scanned = scanned_page_nums[:ocr_max_pages]
    ocr_pages_truncated = len(scanned_page_nums) > ocr_max_pages
    needs_render_fallback_pages: list[int] = []

    if prepare_ocr_images and selected_scanned:
        staging_dir.mkdir(parents=True, exist_ok=True)
        selected_set = set(selected_scanned)
        for page_num, page_entry in enumerate(pages_out, start=1):
            if page_num not in selected_set:
                continue
            page_obj = reader.pages[page_num - 1]
            try:
                embedded_images = list(page_obj.images)
            except Image.DecompressionBombError as exc:
                raise _StructuredWorkerError(
                    "IMAGE_PIXELS_EXCEEDED", "Embedded PDF image decompression bomb."
                ) from exc
            except Exception as exc:
                raise _StructuredWorkerError(
                    "CORRUPT_PDF_IMAGE", f"Failed to extract embedded PDF image: {exc}"
                ) from exc

            staged_names: list[str] = []
            for img_idx, image_file in enumerate(embedded_images, start=1):
                try:
                    raw_bytes = image_file.data
                    with Image.open(io.BytesIO(raw_bytes)) as img:
                        img.verify()
                    with Image.open(io.BytesIO(raw_bytes)) as img:
                        out_name = f"page_{page_num:03d}_img_{img_idx:02d}.png"
                        _save_sanitized_png(
                            img,
                            staging_dir / out_name,
                            max_pixels=max_pixels,
                            max_dimension=max_dimension,
                        )
                        staged_names.append(out_name)
                except _StructuredWorkerError:
                    raise
                except Image.DecompressionBombError as exc:
                    raise _StructuredWorkerError(
                        "IMAGE_PIXELS_EXCEEDED", "Embedded PDF image decompression bomb."
                    ) from exc
                except (UnidentifiedImageError, OSError, SyntaxError, ValueError, EOFError) as exc:
                    raise _StructuredWorkerError(
                        "CORRUPT_PDF_IMAGE", f"Corrupted embedded PDF image: {exc}"
                    ) from exc

            page_entry["staged_images"] = staged_names
            if not staged_names:
                needs_render_fallback_pages.append(page_num)

    return {
        "ok": True,
        "mime_type": "application/pdf",
        "page_count": pdf_meta.page_count,
        "object_count": pdf_meta.object_count,
        "max_depth_seen": pdf_meta.max_depth_seen,
        "image_width": None,
        "image_height": None,
        "ocr_pages_truncated": ocr_pages_truncated,
        "needs_render_fallback_pages": needs_render_fallback_pages,
        "pages": pages_out,
    }


def _process_image(manifest: dict[str, Any]) -> dict[str, Any]:
    input_path = Path(str(manifest["input_path"]))
    mime_type = str(manifest["mime_type"])
    expected_format = "PNG" if mime_type == "image/png" else "JPEG"
    max_pixels = int(manifest["max_image_pixels"])
    max_dimension = int(manifest["max_image_dimension"])
    prepare_ocr_images = bool(manifest.get("prepare_ocr_images", True))
    staging_dir = Path(str(manifest["staging_dir"]))

    Image.MAX_IMAGE_PIXELS = max_pixels
    try:
        with Image.open(input_path) as img:
            img.verify()
        with Image.open(input_path) as img:
            if img.format != expected_format:
                raise _StructuredWorkerError(
                    "INVALID_IMAGE_FORMAT",
                    "Image structure does not match expected format.",
                )
            width, height = img.size
            if width <= 0 or height <= 0:
                raise _StructuredWorkerError(
                    "INVALID_IMAGE", "Image dimensions must be positive."
                )
            if width > max_dimension or height > max_dimension:
                raise _StructuredWorkerError(
                    "IMAGE_DIMENSIONS_EXCEEDED",
                    f"Image dimensions exceed {max_dimension}px limit.",
                )
            if width * height > max_pixels:
                raise _StructuredWorkerError(
                    "IMAGE_PIXELS_EXCEEDED",
                    f"Image pixel count exceeds {max_pixels} limit.",
                )
            img.load()
            staged_names: list[str] = []
            if prepare_ocr_images:
                staging_dir.mkdir(parents=True, exist_ok=True)
                out_name = "page_001.png"
                _save_sanitized_png(
                    img,
                    staging_dir / out_name,
                    max_pixels=max_pixels,
                    max_dimension=max_dimension,
                )
                staged_names.append(out_name)
    except _StructuredWorkerError:
        raise
    except Image.DecompressionBombError as exc:
        raise _StructuredWorkerError(
            "IMAGE_PIXELS_EXCEEDED", "Image decompression bomb detected."
        ) from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, EOFError) as exc:
        raise _StructuredWorkerError(
            "INVALID_IMAGE", f"Corrupted or unreadable image file: {exc}"
        ) from exc

    return {
        "ok": True,
        "mime_type": mime_type,
        "page_count": 1,
        "object_count": 0,
        "max_depth_seen": 0,
        "image_width": width,
        "image_height": height,
        "ocr_pages_truncated": False,
        "needs_render_fallback_pages": [],
        "pages": [
            {
                "page_number": 1,
                "text": "",
                "alnum_count": 0,
                "needs_ocr": True,
                "staged_images": staged_names,
            }
        ],
    }


def _worker_main(argv: list[str]) -> int:
    disable_network_sockets()
    if len(argv) != 2:
        sys.stdout.write(
            json.dumps(
                {
                    "ok": False,
                    "error_code": "INVALID_WORKER_ARGS",
                    "error": "Expected manifest path argument.",
                }
            )
        )
        return 2

    manifest_path = Path(argv[1])
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        mime_type = str(manifest.get("mime_type") or "")
        if mime_type == "application/pdf":
            payload = _process_pdf(manifest)
        elif mime_type in {"image/png", "image/jpeg"}:
            payload = _process_image(manifest)
        else:
            raise _StructuredWorkerError(
                "UNSUPPORTED_MIME_TYPE", f"Unsupported MIME type: {mime_type}"
            )
    except _StructuredWorkerError as exc:
        sys.stdout.write(
            json.dumps(
                {
                    "ok": False,
                    "error_code": exc.error_code,
                    "error": sanitize_processing_error_message(str(exc)),
                },
                ensure_ascii=False,
            )
        )
        return 1
    except Exception as exc:  # pragma: no cover
        sys.stdout.write(
            json.dumps(
                {
                    "ok": False,
                    "error_code": "WORKER_INTERNAL_ERROR",
                    "error": sanitize_processing_error_message(str(exc)),
                },
                ensure_ascii=False,
            )
        )
        return 1

    sys.stdout.write(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_worker_main(sys.argv))
