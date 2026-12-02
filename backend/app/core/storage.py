"""Webroot-outside isolated document storage with atomic commit and crash reconciliation."""

from __future__ import annotations

import os
import stat
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Protocol

from app.core.exceptions import ValidationDomainError


def _is_reparse_point(path: Path) -> bool:
    """Return True if path is a symlink or a Windows NTFS reparse point (junction/symlink)."""
    if path.is_symlink():
        return True
    if os.name == "nt":
        try:
            attrs = getattr(path.lstat(), "st_file_attributes", 0)
            if bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
                return True
        except FileNotFoundError:
            return False
    return False


def _assert_no_symlink_or_reparse_point(root_dir: Path, relative_path: Path) -> None:
    """Walk every path segment from root_dir and reject symlinks or NTFS reparse points."""
    if _is_reparse_point(root_dir):
        raise ValidationDomainError(
            "Symlink or reparse point is forbidden in document storage.",
            error_code="SYMLINK_FORBIDDEN",
        )
    current = root_dir
    for part in relative_path.parts:
        if part in {"", "."}:
            continue
        current = current / part
        if _is_reparse_point(current):
            raise ValidationDomainError(
                "Symlink or reparse point is forbidden in document storage.",
                error_code="SYMLINK_FORBIDDEN",
            )


class DocumentStorage(Protocol):
    """Abstraction for isolated document persistence."""

    def create_temp_path(self) -> Path: ...

    def build_storage_key(self, ext: str, now: datetime) -> str: ...

    def resolve_safe_path(self, storage_key: str) -> Path: ...

    def commit_temp_file(self, tmp_path: Path, storage_key: str) -> Path: ...

    def delete_path(self, path: Path) -> None: ...

    def scan_storage(
        self, *, stale_temp_seconds: int = 300
    ) -> tuple[list[str], set[str]]: ...


class LocalIsolatedStorage:
    """Stores documents on local disk outside the webroot using random UUID storage keys."""

    def __init__(self, root_dir: Path | str) -> None:
        self.root_dir = Path(root_dir).resolve()
        self.tmp_dir = (self.root_dir / ".tmp").resolve()
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)

    def create_temp_path(self) -> Path:
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        return self.tmp_dir / f"{uuid.uuid4()}.part"

    def build_storage_key(self, ext: str, now: datetime) -> str:
        clean_ext = ext.lower()
        if not clean_ext.startswith("."):
            clean_ext = f".{clean_ext}"
        return f"{now.year:04d}/{now.month:02d}/{uuid.uuid4()}{clean_ext}"

    def resolve_safe_path(self, storage_key: str) -> Path:
        if (
            not storage_key
            or "\x00" in storage_key
            or "\\" in storage_key
            or storage_key.startswith("/")
            or ":" in storage_key
        ):
            raise ValidationDomainError(
                "Invalid document storage key.",
                error_code="INVALID_STORAGE_KEY",
            )
        rel_path = Path(storage_key)
        if ".." in rel_path.parts or ".tmp" in rel_path.parts:
            raise ValidationDomainError(
                "Invalid document storage key.",
                error_code="INVALID_STORAGE_KEY",
            )
        _assert_no_symlink_or_reparse_point(self.root_dir, rel_path)
        raw_path = self.root_dir / rel_path
        candidate = raw_path.resolve()
        if not candidate.is_relative_to(self.root_dir) or candidate.is_relative_to(
            self.tmp_dir
        ):
            raise ValidationDomainError(
                "Storage path escapes isolated storage root.",
                error_code="INVALID_STORAGE_KEY",
            )
        return candidate

    def commit_temp_file(self, tmp_path: Path, storage_key: str) -> Path:
        dest = self.resolve_safe_path(storage_key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmp_path, dest)
        return dest

    def delete_path(self, path: Path) -> None:
        path.unlink(missing_ok=True)

    def scan_storage(
        self, *, stale_temp_seconds: int = 300
    ) -> tuple[list[str], set[str]]:
        """Scan for stale `.tmp/*.part` files and committed storage keys on disk."""
        now_ts = time.time()
        stale_temps: list[str] = []
        committed_keys: set[str] = set()

        if self.tmp_dir.exists():
            for entry in self.tmp_dir.iterdir():
                if entry.is_file():
                    age = now_ts - entry.stat().st_mtime
                    if age >= stale_temp_seconds:
                        stale_temps.append(entry.name)

        if self.root_dir.exists():
            for path in self.root_dir.rglob("*"):
                if not path.is_file():
                    continue
                resolved = path.resolve()
                if resolved.is_relative_to(self.tmp_dir):
                    continue
                rel = resolved.relative_to(self.root_dir).as_posix()
                committed_keys.add(rel)

        return sorted(stale_temps), committed_keys
