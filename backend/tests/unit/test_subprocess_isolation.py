"""Unit tests for isolated subprocess execution, Windows Job Objects, and tree cleanup."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from app.ai.exceptions import DocumentProcessingError, sanitize_processing_error_message
from app.ai.subprocess_isolation import (
    MAX_SUBPROCESS_OUTPUT_BYTES,
    IsolatedSubprocessRunner,
    WindowsJobObject,
    build_isolated_subprocess_env,
    terminate_process_tree,
    validate_safe_command_args,
)


def _is_windows_pid_alive(pid: int) -> bool:
    """Return True if a Win32 process PID is still running (STILL_ACTIVE == 259)."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    process_query_limited_info = 0x1000
    handle = int(k32.OpenProcess(process_query_limited_info, False, pid) or 0)
    if handle == 0:
        return False
    try:
        exit_code = wintypes.DWORD(0)
        if not bool(k32.GetExitCodeProcess(handle, ctypes.byref(exit_code))):
            return False
        return exit_code.value == 259
    finally:
        k32.CloseHandle(handle)


def test_validate_safe_command_args_and_isolated_env_redacts_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JWT_SECRET_KEY", "super-secret-jwt-value")
    monkeypatch.setenv("AI_API_KEY", "sk-proj-test-secret-value-123456")
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost/db")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:8888")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8888")

    env = build_isolated_subprocess_env({"CUSTOM_FLAG": "1"})
    assert "JWT_SECRET_KEY" not in env
    assert "AI_API_KEY" not in env
    assert "DATABASE_URL" not in env
    assert "HTTP_PROXY" not in env
    assert "HTTPS_PROXY" not in env
    assert env["PYTHONNOUSERSITE"] == "1"
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert env["OMP_THREAD_LIMIT"] == "1"
    assert env["CUSTOM_FLAG"] == "1"

    for bad_cmd in (
        [],
        ["   "],
        [sys.executable, "arg\x00evil"],
        [sys.executable, "line1\nline2"],
        [sys.executable, "line1\rline2"],
    ):
        with pytest.raises(DocumentProcessingError) as exc:
            validate_safe_command_args(bad_cmd)
        assert exc.value.error_code == "INVALID_SUBPROCESS_COMMAND"

    runner = IsolatedSubprocessRunner(max_concurrent=1)
    # Metacharacters passed as an argument must never be interpreted by a shell
    payload = "safe & echo INJECTED | whoami"
    child_script = (
        "import os, sys; print(sys.argv[1]); "
        "print('HAS_SECRET=' + str('JWT_SECRET_KEY' in os.environ))"
    )
    res = runner.run(
        [
            sys.executable,
            "-c",
            child_script,
            payload,
        ],
        timeout_sec=5.0,
    )
    out = res.stdout.decode("utf-8")
    assert payload in out
    assert "HAS_SECRET=False" in out
    assert res.returncode == 0
    if os.name == "nt":
        assert res.memory_limit_mb == 512


def test_subprocess_timeout_kills_entire_process_tree(tmp_path: Path) -> None:
    pid_file = tmp_path / "pids.txt"
    helper_script = tmp_path / "spawn_tree.py"
    helper_script.write_text(
        "import os, pathlib, subprocess, sys, time\n"
        "pfile = pathlib.Path(sys.argv[1])\n"
        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "pfile.write_text(f'{os.getpid()},{gc.pid}', encoding='utf-8')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    runner = IsolatedSubprocessRunner(max_concurrent=1)
    with pytest.raises(DocumentProcessingError) as exc:
        runner.run([sys.executable, str(helper_script), str(pid_file)], timeout_sec=0.5)

    assert exc.value.error_code == "OCR_TIMEOUT"
    assert exc.value.status_code == 504
    assert exc.value.retryable is True

    # Verify both child and grandchild PIDs were terminated
    assert pid_file.is_file()
    child_pid_str, grandchild_pid_str = pid_file.read_text(encoding="utf-8").split(",")
    child_pid = int(child_pid_str)
    grandchild_pid = int(grandchild_pid_str)
    time.sleep(0.15)
    if os.name == "nt":
        assert not _is_windows_pid_alive(child_pid)
        assert not _is_windows_pid_alive(grandchild_pid)


def test_subprocess_cancel_output_limit_and_concurrency_caps() -> None:
    runner = IsolatedSubprocessRunner(max_concurrent=1, acquire_timeout_sec=0.15)

    # 1. Cancel event aborts running subprocess cleanly
    cancel_ev = threading.Event()
    timer = threading.Timer(0.2, cancel_ev.set)
    timer.start()
    try:
        with pytest.raises(DocumentProcessingError) as cancel_exc:
            runner.run(
                [sys.executable, "-c", "import time; time.sleep(15)"],
                timeout_sec=5.0,
                cancel_event=cancel_ev,
            )
        assert cancel_exc.value.error_code == "SUBPROCESS_CANCELLED"
        assert cancel_exc.value.status_code == 409
    finally:
        timer.cancel()

    # 2. Exceeding stdout/stderr cap kills noisy child without unbounded RAM buffering
    assert MAX_SUBPROCESS_OUTPUT_BYTES == 2 * 1024 * 1024
    with pytest.raises(DocumentProcessingError) as out_exc:
        runner.run(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.write('X' * (512 * 1024)); sys.stdout.flush()",
            ],
            timeout_sec=5.0,
            max_output_bytes=64 * 1024,
        )
    assert out_exc.value.error_code == "SUBPROCESS_OUTPUT_LIMIT_EXCEEDED"

    # 3. Single-slot concurrency limit rejects overlapping worker call cleanly
    started = threading.Event()

    def _hold_slot() -> int:
        res = runner.run(
            [
                sys.executable,
                "-c",
                "import sys, time; sys.stdout.write('ok\\n'); sys.stdout.flush(); time.sleep(0.6)",
            ],
            timeout_sec=5.0,
        )
        return res.returncode

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_hold_slot)
        time.sleep(0.15)
        started.set()
        with pytest.raises(DocumentProcessingError) as busy_exc:
            runner.run(
                [sys.executable, "-c", "print('ok')"],
                timeout_sec=2.0,
            )
        assert busy_exc.value.error_code == "OCR_CONCURRENCY_BUSY"
        assert busy_exc.value.status_code == 503
        assert busy_exc.value.retryable is True
        assert f1.result() == 0

    # 4. Missing binary classified cleanly
    with pytest.raises(DocumentProcessingError) as missing_exc:
        runner.run(["nonexistent_binary_phase5_xyz_9999"], timeout_sec=2.0)
    assert missing_exc.value.error_code == "SUBPROCESS_BINARY_NOT_FOUND"
    assert missing_exc.value.status_code == 503


@pytest.mark.skipif(os.name != "nt", reason="Win32 Job Object only runs on Windows hosts.")
def test_windows_job_object_enforces_real_memory_cap_and_closes_cleanly() -> None:
    # Default 512 MiB Job Object lifecycle check
    with WindowsJobObject.create(memory_limit_mb=512) as job:
        assert not job.is_closed
        assert job.memory_limit_mb == 512
    assert job.is_closed

    # Tight 64 MiB Job Object must cause a 160 MiB child allocation to fail with MemoryError
    runner = IsolatedSubprocessRunner(max_concurrent=1)
    res = runner.run(
        [
            sys.executable,
            "-c",
            "import time; time.sleep(0.05); buf = bytearray(160 * 1024 * 1024); print(len(buf))",
        ],
        timeout_sec=5.0,
        memory_limit_mb=64,
    )
    assert res.returncode != 0
    assert b"MemoryError" in res.stderr


def test_error_sanitization_and_posix_fallback_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = (
        r"Failed reading C:\Users\victim\secret\quote.pdf and /var/data/uploads/doc.pdf "
        r"with Authorization: Bearer mySecretJwt123456 email alice@corp.example "
        + ("z" * 300)
    )
    safe = sanitize_processing_error_message(raw, max_len=120)
    assert len(safe) <= 120
    assert r"C:\Users\victim" not in safe
    assert "/var/data/uploads" not in safe
    assert "mySecretJwt123456" not in safe
    assert "alice@corp.example" not in safe

    # Exercise POSIX process group kill helper cleanly even on Windows host
    killpg_calls: list[tuple[int, int]] = []

    class _FakeProc:
        pid = 99999

        def poll(self) -> int | None:
            return None

        def kill(self) -> None:
            pass

        def wait(self, timeout: float = 1.0) -> int:
            return -9

    monkeypatch.setattr("app.ai.subprocess_isolation.os.name", "posix")
    monkeypatch.setattr(
        "app.ai.subprocess_isolation.os.killpg",
        lambda pid, sig: killpg_calls.append((pid, sig)),
        raising=False,
    )
    terminate_process_tree(_FakeProc())  # type: ignore[arg-type]
    assert len(killpg_calls) == 1
    assert killpg_calls[0][0] == 99999
    monkeypatch.undo()

    # Parameter validation guards
    with pytest.raises(ValueError, match="max_concurrent"):
        IsolatedSubprocessRunner(max_concurrent=0)
    with pytest.raises(ValueError, match="acquire_timeout_sec"):
        IsolatedSubprocessRunner(acquire_timeout_sec=0)
    with pytest.raises(DocumentProcessingError) as env_exc:
        build_isolated_subprocess_env({"BAD": "val\ninjected"})
    assert env_exc.value.error_code == "INVALID_SUBPROCESS_COMMAND"
    with pytest.raises(ValueError, match="memory_limit_mb"):
        WindowsJobObject.create(memory_limit_mb=0)

    runner = IsolatedSubprocessRunner()
    for bad_kw in (
        {"timeout_sec": 0},
        {"timeout_sec": 1.0, "memory_limit_mb": 0},
        {"timeout_sec": 1.0, "max_output_bytes": 0},
    ):
        with pytest.raises(ValueError):
            runner.run([sys.executable, "-c", "pass"], **bad_kw)  # type: ignore[arg-type]

    with pytest.raises(DocumentProcessingError) as type_exc:
        validate_safe_command_args([sys.executable, 123])  # type: ignore[list-item]
    assert type_exc.value.error_code == "INVALID_SUBPROCESS_COMMAND"

    from app.ai.subprocess_isolation import _make_posix_memory_preexec

    monkeypatch.setattr("app.ai.subprocess_isolation.os.name", "posix")
    posix_env = build_isolated_subprocess_env()
    assert posix_env["PYTHONNOUSERSITE"] == "1"
    with pytest.raises(OSError, match="only supported on Windows"):
        WindowsJobObject.create(memory_limit_mb=128)
    assert callable(_make_posix_memory_preexec(128))
    monkeypatch.undo()

    if os.name == "nt":
        job = WindowsJobObject.create(memory_limit_mb=128)
        import subprocess

        done_proc = subprocess.Popen(
            [sys.executable, "-c", "pass"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        done_proc.wait(timeout=5)
        assert job.assign_process(done_proc) is False
        done_proc.stdout.close()  # type: ignore[union-attr]
        done_proc.stderr.close()  # type: ignore[union-attr]
        job.close()
        job.close()
        with pytest.raises(RuntimeError, match="already closed"):
            job.assign_process(_FakeProc())  # type: ignore[arg-type]
