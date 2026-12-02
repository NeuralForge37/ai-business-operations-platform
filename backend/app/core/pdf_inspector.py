"""Killable subprocess PDF inspector checking structure, object limits, and active payloads.

Production limitation note:
On Windows, running inspection in a child subprocess allows deterministic termination via
`proc.kill()` (`TerminateProcess`) on parse timeout so no runaway background thread survives.
However, strict OS-level per-process RAM cgroups/Job-Object caps and external antivirus
scanning remain production deployment requirements beyond pypdf structural validation.
"""

from __future__ import annotations

import json
import sys
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from subprocess import PIPE, Popen, TimeoutExpired  # nosec B404
from typing import Any

from pypdf import PdfReader
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, PdfObject

from app.core.exceptions import ValidationDomainError

_BACKEND_ROOT = Path(__file__).resolve().parents[2]

FORBIDDEN_PDF_KEYS = frozenset(
    {
        "/JavaScript",
        "/JS",
        "/Launch",
        "/OpenAction",
        "/AA",
        "/EmbeddedFiles",
        "/RichMedia",
        "/XFA",
        "/SubmitForm",
        "/ImportData",
        "/GoToR",
        "/GoToE",
    }
)

_FORBIDDEN_ACTION_SUBTYPES = frozenset(
    {
        "/JavaScript",
        "/Launch",
        "/SubmitForm",
        "/ImportData",
        "/GoToR",
        "/GoToE",
        "/RichMediaExecute",
        "/Movie",
        "/Sound",
    }
)


@dataclass(frozen=True)
class PdfInspectionResult:
    page_count: int
    object_count: int
    max_depth_seen: int


def inspect_pdf_file(
    path: Path,
    *,
    max_pages: int = 30,
    max_objects: int = 5000,
    max_depth: int = 32,
) -> PdfInspectionResult:
    """Parse and traverse the PDF object graph with cycle, depth, and action checks."""
    try:
        reader = PdfReader(str(path), strict=False)
    except Exception as exc:
        raise ValueError(f"Invalid or corrupted PDF: {exc}") from exc

    if reader.is_encrypted:
        raise ValueError("Encrypted or password-protected PDF files are not allowed.")

    page_count = len(reader.pages)
    if page_count <= 0:
        raise ValueError("PDF must contain at least 1 page.")
    if page_count > max_pages:
        raise ValueError(f"PDF page count {page_count} exceeds limit of {max_pages}.")

    visited_refs: set[tuple[int, int]] = set()
    queue: deque[tuple[PdfObject, int]] = deque()
    for _key, val in reader.trailer.items():
        if isinstance(val, PdfObject):
            queue.append((val, 1))

    object_count = 0
    max_depth_seen = 0

    while queue:
        obj, depth = queue.popleft()
        if depth > max_depth:
            raise ValueError(
                f"PDF object nesting depth {depth} exceeds limit of {max_depth}."
            )
        max_depth_seen = max(max_depth_seen, depth)

        if isinstance(obj, IndirectObject):
            ref_key = (obj.idnum, obj.generation)
            if ref_key in visited_refs:
                continue
            visited_refs.add(ref_key)
            object_count += 1
            if object_count > max_objects:
                raise ValueError(
                    f"PDF object count exceeds limit of {max_objects}."
                )
            try:
                resolved = obj.get_object()
            except Exception as exc:
                raise ValueError(f"Malformed indirect PDF object: {exc}") from exc
            if isinstance(resolved, PdfObject):
                queue.append((resolved, depth + 1))
            continue

        if isinstance(obj, DictionaryObject):
            object_count += 1
            if object_count > max_objects:
                raise ValueError(
                    f"PDF object count exceeds limit of {max_objects}."
                )
            for k, v in obj.items():
                key_name = str(k)
                if key_name in FORBIDDEN_PDF_KEYS:
                    raise ValueError(
                        f"Forbidden active/embedded PDF structure detected: {key_name}"
                    )
                if key_name in {"/S", "/Subtype"} and str(v) in _FORBIDDEN_ACTION_SUBTYPES:
                    raise ValueError(
                        f"Forbidden PDF action subtype detected: {v}"
                    )
                if isinstance(v, PdfObject):
                    queue.append((v, depth + 1))
            continue

        if isinstance(obj, ArrayObject):
            object_count += 1
            if object_count > max_objects:
                raise ValueError(
                    f"PDF object count exceeds limit of {max_objects}."
                )
            for item in obj:
                if isinstance(item, PdfObject):
                    queue.append((item, depth + 1))

    return PdfInspectionResult(
        page_count=page_count,
        object_count=object_count,
        max_depth_seen=max_depth_seen,
    )


def inspect_pdf_isolated(
    path: Path,
    *,
    max_pages: int,
    max_objects: int,
    max_depth: int,
    timeout_sec: float,
) -> PdfInspectionResult:
    """Inspect a PDF in a killable child Python process so timeouts terminate real work."""
    cmd = [
        sys.executable,
        "-m",
        "app.core.pdf_inspector",
        str(path),
        str(max_pages),
        str(max_objects),
        str(max_depth),
    ]
    proc = Popen(  # noqa: S603  # nosec B603
        cmd,
        stdout=PIPE,
        stderr=PIPE,
        text=True,
        cwd=str(_BACKEND_ROOT),
    )
    try:
        stdout_data, _stderr_data = proc.communicate(timeout=timeout_sec)
    except TimeoutExpired as exc:
        proc.kill()
        proc.communicate(timeout=5)
        raise ValidationDomainError(
            "PDF inspection exceeded the processing time limit.",
            error_code="PDF_PARSE_TIMEOUT",
        ) from exc

    try:
        parsed: dict[str, Any] = json.loads(stdout_data.strip() or "{}")
    except json.JSONDecodeError as exc:
        raise ValidationDomainError(
            "PDF inspection failed on malformed file.",
            error_code="UNSAFE_OR_INVALID_PDF",
        ) from exc

    if proc.returncode != 0 or not parsed.get("ok"):
        reason = str(parsed.get("error") or "Invalid or unsafe PDF structure.")
        raise ValidationDomainError(
            reason,
            error_code="UNSAFE_OR_INVALID_PDF",
        )

    return PdfInspectionResult(
        page_count=int(parsed["page_count"]),
        object_count=int(parsed["object_count"]),
        max_depth_seen=int(parsed["max_depth_seen"]),
    )


def _cli_main(argv: list[str]) -> int:
    if len(argv) != 5:
        sys.stdout.write(json.dumps({"ok": False, "error": "Invalid arguments"}))
        return 2
    file_path = Path(argv[1])
    try:
        max_pages = int(argv[2])
        max_objects = int(argv[3])
        max_depth = int(argv[4])
        res = inspect_pdf_file(
            file_path,
            max_pages=max_pages,
            max_objects=max_objects,
            max_depth=max_depth,
        )
    except Exception as exc:  # pragma: no cover
        sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}))
        return 1

    sys.stdout.write(
        json.dumps(
            {
                "ok": True,
                "page_count": res.page_count,
                "object_count": res.object_count,
                "max_depth_seen": res.max_depth_seen,
            }
        )
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_cli_main(sys.argv))
