"""Unit security tests for file uploads, magic bytes, deep PDF object graph, and isolation."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest
from app.core.config import Settings
from app.core.exceptions import (
    PayloadTooLargeError,
    UnsupportedMediaTypeError,
    ValidationDomainError,
)
from app.core.file_validation import sanitize_filename, validate_and_inspect_upload
from app.core.pdf_inspector import (
    FORBIDDEN_PDF_KEYS,
    _cli_main,
    inspect_pdf_file,
    inspect_pdf_isolated,
)
from app.core.storage import LocalIsolatedStorage
from PIL import Image
from pydantic import SecretStr
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, TextStringObject
from starlette.datastructures import UploadFile


def _settings(max_bytes: int = 1024 * 1024, max_pages: int = 5) -> Settings:
    return Settings(
        APP_ENV="test",
        JWT_SECRET_KEY=SecretStr("K9!mP4#xQ8@zL2$vN7^wR5&tY1*bC6(fD3)hJ0+s"),
        ARGON2_MEMORY_COST=1024,
        ARGON2_TIME_COST=1,
        MAX_UPLOAD_BYTES=max_bytes,
        MAX_PDF_PAGES=max_pages,
        MAX_PDF_OBJECTS=200,
        MAX_PDF_DEPTH=12,
        PDF_PARSE_TIMEOUT_SEC=5.0,
        MAX_IMAGE_PIXELS=10_000,
        MAX_IMAGE_DIMENSION=100,
    )


def _clean_pdf_bytes(pages: int = 1) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _png_bytes(width: int = 20, height: int = 20) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


def _upload(filename: str, data: bytes) -> UploadFile:
    return UploadFile(filename=filename, file=io.BytesIO(data))


def test_sanitize_filename_and_storage_path_traversal_guards(tmp_path: Path) -> None:
    safe_name, ext = sanitize_filename("../../etc/../../teklif-2026?.pdf")
    assert safe_name == "teklif-2026.pdf"
    assert ext == ".pdf"

    mid_name, mid_ext = sanitize_filename("teklif?2026.pdf")
    assert mid_name == "teklif_2026.pdf"
    assert mid_ext == ".pdf"

    with pytest.raises(UnsupportedMediaTypeError):
        sanitize_filename("malware.exe")

    storage = LocalIsolatedStorage(tmp_path / "uploads")
    for bad_key in (
        "../outside.pdf",
        "..\\outside.pdf",
        "/abs/path.pdf",
        "C:evil.pdf",
        ".tmp/secret.part",
    ):
        with pytest.raises(ValidationDomainError, match="storage"):
            storage.resolve_safe_path(bad_key)


def test_rejects_magic_byte_spoofing_empty_and_oversized_stream(tmp_path: Path) -> None:
    storage = LocalIsolatedStorage(tmp_path / "uploads")
    cfg = _settings(max_bytes=2048)

    # 1. HTML / EXE masquerading as .pdf
    tmp1 = storage.create_temp_path()
    with pytest.raises(UnsupportedMediaTypeError, match="signature"):
        validate_and_inspect_upload(
            _upload("fake.pdf", b"<html><script>alert(1)</script></html>"),
            tmp_path=tmp1,
            settings=cfg,
        )
    assert not tmp1.exists()

    # 2. Valid PNG renamed to .pdf -> extension vs magic-byte mismatch
    tmp2 = storage.create_temp_path()
    with pytest.raises(UnsupportedMediaTypeError, match="extension"):
        validate_and_inspect_upload(
            _upload("misnamed.pdf", _png_bytes()),
            tmp_path=tmp2,
            settings=cfg,
        )
    assert not tmp2.exists()

    # 3. Empty file -> 422 and temp cleaned
    tmp3 = storage.create_temp_path()
    with pytest.raises(ValidationDomainError, match="empty"):
        validate_and_inspect_upload(
            _upload("empty.pdf", b""),
            tmp_path=tmp3,
            settings=cfg,
        )
    assert not tmp3.exists()

    # 4. Oversized payload -> 413 aborted mid-stream and temp cleaned
    tmp4 = storage.create_temp_path()
    with pytest.raises(PayloadTooLargeError):
        validate_and_inspect_upload(
            _upload("huge.pdf", b"%PDF-1.7\n" + (b"A" * 5000)),
            tmp_path=tmp4,
            settings=cfg,
        )
    assert not tmp4.exists()


@pytest.mark.parametrize("forbidden_key", sorted(FORBIDDEN_PDF_KEYS))
def test_pdf_inspector_blocks_all_dangerous_pdf_keys(
    tmp_path: Path, forbidden_key: str
) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    # Inject forbidden key either in page dict or root catalog depending on key
    if forbidden_key in {"/OpenAction", "/Names", "/EmbeddedFiles", "/XFA"}:
        writer._root_object.update(
            {NameObject(forbidden_key): TextStringObject("dangerous-payload")}
        )
    else:
        page[NameObject(forbidden_key)] = DictionaryObject(
            {NameObject("/Payload"): TextStringObject("active")}
        )

    pdf_path = tmp_path / f"bad_{forbidden_key.strip('/')}.pdf"
    with pdf_path.open("wb") as f:
        writer.write(f)

    with pytest.raises(ValueError, match="Forbidden"):
        inspect_pdf_file(pdf_path, max_pages=10, max_objects=500, max_depth=20)


def test_pdf_page_encryption_object_depth_and_isolated_timeout_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = LocalIsolatedStorage(tmp_path / "uploads")
    cfg = _settings(max_pages=2)

    # 1. Clean 2-page PDF passes isolated subprocess check
    tmp_ok = storage.create_temp_path()
    info = validate_and_inspect_upload(
        _upload("quote.pdf", _clean_pdf_bytes(pages=2)),
        tmp_path=tmp_ok,
        settings=cfg,
    )
    assert info.mime_type_verified == "application/pdf"
    assert info.page_count == 2
    assert len(info.sha256_hash) == 64

    # 2. > max_pages rejected
    tmp_pages = storage.create_temp_path()
    with pytest.raises(ValidationDomainError, match="page count"):
        validate_and_inspect_upload(
            _upload("too_many.pdf", _clean_pdf_bytes(pages=3)),
            tmp_path=tmp_pages,
            settings=cfg,
        )
    assert not tmp_pages.exists()

    # 3. Encrypted PDF rejected
    writer_enc = PdfWriter()
    writer_enc.add_blank_page(width=200, height=200)
    writer_enc.encrypt("secret123")
    enc_buf = io.BytesIO()
    writer_enc.write(enc_buf)
    tmp_enc = storage.create_temp_path()
    with pytest.raises(ValidationDomainError, match="Encrypted"):
        validate_and_inspect_upload(
            _upload("encrypted.pdf", enc_buf.getvalue()),
            tmp_path=tmp_enc,
            settings=cfg,
        )

    # 4. Object depth limit rejected
    deep_arr = ArrayObject([TextStringObject("leaf")])
    for _ in range(15):
        deep_arr = ArrayObject([deep_arr])
    writer_deep = PdfWriter()
    page = writer_deep.add_blank_page(width=200, height=200)
    page[NameObject("/CustomNested")] = deep_arr
    deep_path = tmp_path / "deep.pdf"
    with deep_path.open("wb") as f:
        writer_deep.write(f)
    with pytest.raises(ValueError, match="depth"):
        inspect_pdf_file(deep_path, max_pages=10, max_objects=500, max_depth=8)

    # 5. Real child subprocess timeout kills process via proc.kill() (TerminateProcess)
    spawned: list[subprocess.Popen[str]] = []
    real_popen = subprocess.Popen

    def _sleeping_popen(
        cmd: list[str], **kwargs: object
    ) -> subprocess.Popen[str]:
        proc = real_popen(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        spawned.append(proc)
        return proc

    monkeypatch.setattr("app.core.pdf_inspector.Popen", _sleeping_popen)
    with pytest.raises(ValidationDomainError) as exc:
        inspect_pdf_isolated(
            deep_path,
            max_pages=10,
            max_objects=500,
            max_depth=20,
            timeout_sec=0.1,
        )
    assert exc.value.error_code == "PDF_PARSE_TIMEOUT"
    assert len(spawned) == 1
    # Must already be terminated by proc.kill(), NOT lingering in background
    assert spawned[0].poll() is not None


def test_image_validation_and_pixel_dimension_limits(tmp_path: Path) -> None:
    storage = LocalIsolatedStorage(tmp_path / "uploads")
    cfg = _settings()

    # Valid small PNG
    tmp_png = storage.create_temp_path()
    info = validate_and_inspect_upload(
        _upload("receipt.png", _png_bytes(40, 50)),
        tmp_path=tmp_png,
        settings=cfg,
    )
    assert info.mime_type_verified == "image/png"
    assert info.image_width == 40
    assert info.image_height == 50

    # Dimension / pixel limit exceeded (200x200 = 40,000 > 10,000 max_pixels)
    tmp_bomb = storage.create_temp_path()
    with pytest.raises(ValidationDomainError) as exc_info:
        validate_and_inspect_upload(
            _upload("bomb.png", _png_bytes(200, 200)),
            tmp_path=tmp_bomb,
            settings=cfg,
        )
    assert exc_info.value.error_code == "IMAGE_PIXELS_EXCEEDED"
    assert not tmp_bomb.exists()

    # Dimension-only limit exceeded (50x150 = 7,500 <= 10,000 pixels, > 100 max_dimension)
    tmp_tall = storage.create_temp_path()
    with pytest.raises(ValidationDomainError) as exc_tall:
        validate_and_inspect_upload(
            _upload("tall.png", _png_bytes(50, 150)),
            tmp_path=tmp_tall,
            settings=cfg,
        )
    assert exc_tall.value.error_code == "IMAGE_DIMENSIONS_EXCEEDED"
    assert not tmp_tall.exists()


def test_pdf_inspector_corrupt_empty_action_subtype_and_cli_protocol(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Corrupted / truncated PDF rejected
    bad_pdf = tmp_path / "corrupt.pdf"
    bad_pdf.write_bytes(b"%PDF-1.4\ncorrupted-xref-trailer\n%%EOF")
    with pytest.raises(ValueError, match="Invalid or corrupted PDF"):
        inspect_pdf_file(bad_pdf)

    # Zero-page PDF rejected
    zero_writer = PdfWriter()
    zero_pdf = tmp_path / "empty_pages.pdf"
    with zero_pdf.open("wb") as f:
        zero_writer.write(f)
    with pytest.raises(ValueError, match="at least 1 page"):
        inspect_pdf_file(zero_pdf)

    # Forbidden action subtype (/S /Launch)
    subtype_writer = PdfWriter()
    subtype_writer.add_blank_page(width=200, height=200)
    subtype_writer._root_object.update(
        {
            NameObject("/ActionMeta"): DictionaryObject(
                {NameObject("/S"): NameObject("/Launch")}
            )
        }
    )
    subtype_pdf = tmp_path / "subtype.pdf"
    with subtype_pdf.open("wb") as f:
        subtype_writer.write(f)
    with pytest.raises(ValueError, match="Forbidden PDF action subtype"):
        inspect_pdf_file(subtype_pdf)

    # Object limit inside ArrayObject
    arr_writer = PdfWriter()
    arr_writer.add_blank_page(width=200, height=200)
    arr_writer._root_object.update(
        {
            NameObject("/Items"): ArrayObject(
                [DictionaryObject({NameObject("/K"): TextStringObject("V")}) for _ in range(8)]
            )
        }
    )
    arr_pdf = tmp_path / "array_heavy.pdf"
    with arr_pdf.open("wb") as f:
        arr_writer.write(f)
    with pytest.raises(ValueError, match="exceeds limit"):
        inspect_pdf_file(arr_pdf, max_objects=5)

    # CLI protocol: bad arg count -> 2, corrupt -> 1, valid -> 0
    assert _cli_main(["pdf_inspector"]) == 2
    out_bad_args = json.loads(capsys.readouterr().out)
    assert out_bad_args["ok"] is False

    assert _cli_main(["pdf_inspector", str(bad_pdf), "5", "500", "16"]) == 1
    out_fail = json.loads(capsys.readouterr().out)
    assert out_fail["ok"] is False

    valid_writer = PdfWriter()
    valid_writer.add_blank_page(width=200, height=200)
    ok_pdf = tmp_path / "ok.pdf"
    with ok_pdf.open("wb") as f:
        valid_writer.write(f)
    assert _cli_main(["pdf_inspector", str(ok_pdf), "5", "500", "16"]) == 0
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["ok"] is True
    assert out_ok["page_count"] == 1
