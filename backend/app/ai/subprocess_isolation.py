"""Isolated child subprocess execution with Win32 Job Objects, Unix groups, and caps."""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as wintypes
import os
import shutil
import signal
import subprocess  # nosec B404
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.ai.exceptions import DocumentProcessingError

MAX_SUBPROCESS_OUTPUT_BYTES: int = 2 * 1024 * 1024  # 2 MiB combined stdout + stderr
DEFAULT_SUBPROCESS_MEMORY_MB: int = 512

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
_JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

_POLL_INTERVAL_SEC = 0.02


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


@dataclass(frozen=True)
class SubprocessResult:
    """Captured bounded result from an isolated child subprocess."""

    returncode: int
    stdout: bytes
    stderr: bytes
    duration_ms: int
    output_bytes: int
    memory_limit_mb: int
    job_object_applied: bool


def validate_safe_command_args(args: Sequence[str]) -> list[str]:
    """Validate argv list against empty tokens, NUL bytes, and newline injection."""
    if not args:
        raise DocumentProcessingError(
            "Subprocess command cannot be empty.",
            error_code="INVALID_SUBPROCESS_COMMAND",
        )
    cleaned: list[str] = []
    for idx, token in enumerate(args):
        if not isinstance(token, str):
            raise DocumentProcessingError(
                "Subprocess arguments must be strings.",
                error_code="INVALID_SUBPROCESS_COMMAND",
            )
        if "\x00" in token or "\r" in token or "\n" in token:
            raise DocumentProcessingError(
                "Subprocess argument contains forbidden control characters.",
                error_code="INVALID_SUBPROCESS_COMMAND",
            )
        if idx == 0 and not token.strip():
            raise DocumentProcessingError(
                "Subprocess executable path cannot be empty.",
                error_code="INVALID_SUBPROCESS_COMMAND",
            )
        cleaned.append(token)
    return cleaned


def build_isolated_subprocess_env(
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Construct a minimal subprocess env stripping secrets, API keys, and proxy vars."""
    allowed_keys: tuple[str, ...]
    if os.name == "nt":
        allowed_keys = ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "PATH", "TEMP", "TMP")
    else:
        allowed_keys = ("PATH", "LANG", "LC_ALL", "TMPDIR")

    env: dict[str, str] = {}
    for key in allowed_keys:
        val = os.environ.get(key)
        if val:
            env[key] = val

    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["OMP_THREAD_LIMIT"] = "1"

    if extra_env:
        for k, v in extra_env.items():
            if "\x00" in k or "\x00" in v or "\r" in v or "\n" in v:
                raise DocumentProcessingError(
                    "Invalid environment variable value for isolated subprocess.",
                    error_code="INVALID_SUBPROCESS_COMMAND",
                )
            env[k] = v
    return env


def _get_win32_last_error() -> int:
    if sys.platform == "win32":
        return ctypes.get_last_error()
    return 0


def _load_kernel32() -> Any:
    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        raise OSError("Win32 kernel32 is unavailable on this platform.")
    k32 = win_dll("kernel32", use_last_error=True)
    k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    k32.SetInformationJobObject.restype = wintypes.BOOL
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.AssignProcessToJobObject.restype = wintypes.BOOL
    k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateJobObject.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


class WindowsJobObject:
    """Win32 Job Object enforcing hard memory cap and automatic tree kill on close."""

    def __init__(self, *, handle: int, memory_limit_mb: int, kernel32: Any) -> None:
        self._handle: int | None = handle
        self.memory_limit_mb = memory_limit_mb
        self._k32 = kernel32

    @classmethod
    def create(cls, *, memory_limit_mb: int = DEFAULT_SUBPROCESS_MEMORY_MB) -> WindowsJobObject:
        if memory_limit_mb <= 0:
            raise ValueError("memory_limit_mb must be positive.")
        if os.name != "nt":
            raise OSError("WindowsJobObject is only supported on Windows.")

        k32 = _load_kernel32()
        handle = int(k32.CreateJobObjectW(None, None) or 0)
        if handle == 0:
            err = _get_win32_last_error()
            raise OSError(f"CreateJobObjectW failed (winerror={err}).")

        limit_bytes = memory_limit_mb * 1024 * 1024
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = (
            _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | _JOB_OBJECT_LIMIT_PROCESS_MEMORY
            | _JOB_OBJECT_LIMIT_JOB_MEMORY
        )
        info.ProcessMemoryLimit = limit_bytes
        info.JobMemoryLimit = limit_bytes

        ok = bool(
            k32.SetInformationJobObject(
                handle,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
        )
        if not ok:
            err = _get_win32_last_error()
            k32.CloseHandle(handle)
            raise OSError(f"SetInformationJobObject failed (winerror={err}).")

        return cls(handle=handle, memory_limit_mb=memory_limit_mb, kernel32=k32)

    @property
    def is_closed(self) -> bool:
        return self._handle is None

    def assign_process(self, proc: subprocess.Popen[bytes]) -> bool:
        """Assign live child process handle into this Job Object."""
        if self._handle is None:
            raise RuntimeError("WindowsJobObject is already closed.")
        proc_handle = getattr(proc, "_handle", None)
        if proc_handle is None:
            if proc.poll() is not None:
                return False
            raise OSError("Subprocess handle is unavailable for Job Object assignment.")

        ok = bool(self._k32.AssignProcessToJobObject(self._handle, int(proc_handle)))
        if ok:
            return True
        err = _get_win32_last_error()
        # A fast short-lived process can exit before assignment returns; don't error if dead
        if proc.poll() is not None:
            return False
        raise OSError(f"AssignProcessToJobObject failed (winerror={err}).")

    def terminate(self, exit_code: int = 1) -> None:
        if self._handle is not None:
            self._k32.TerminateJobObject(self._handle, int(exit_code))

    def close(self) -> None:
        if self._handle is not None:
            handle = self._handle
            self._handle = None
            self._k32.CloseHandle(handle)

    def __enter__(self) -> WindowsJobObject:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _resolve_taskkill_exe() -> str | None:
    system_root = os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR")
    if system_root:
        candidate = Path(system_root) / "System32" / "taskkill.exe"
        if candidate.is_file():
            return str(candidate)
    return shutil.which("taskkill")


def terminate_process_tree(
    proc: subprocess.Popen[bytes],
    job: WindowsJobObject | None = None,
) -> None:
    """Deterministically terminate the subprocess and all descendants on Windows or Unix."""
    if os.name == "nt":
        if job is not None and not job.is_closed:
            with contextlib.suppress(OSError):
                job.terminate(1)
        if proc.poll() is None:
            taskkill = _resolve_taskkill_exe()
            if taskkill:
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    subprocess.run(  # noqa: S603  # nosec B603
                        [taskkill, "/F", "/T", "/PID", str(proc.pid)],
                        shell=False,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=3.0,
                        check=False,
                    )
    else:
        killpg = getattr(os, "killpg", None)
        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        if killpg is not None:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                killpg(proc.pid, sigkill)

    if proc.poll() is None:
        with contextlib.suppress(OSError):
            proc.kill()
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        proc.wait(timeout=3.0)


def _make_posix_memory_preexec(memory_limit_mb: int) -> Callable[[], None] | None:
    if os.name == "nt":
        return None
    limit_bytes = memory_limit_mb * 1024 * 1024

    def _apply_rlimit() -> None:  # pragma: no cover - exercised on POSIX hosts
        try:
            import resource

            setrlimit_fn = getattr(resource, "setrlimit", None)
            rlimit_as = getattr(resource, "RLIMIT_AS", None)
            if setrlimit_fn is not None and rlimit_as is not None:
                setrlimit_fn(rlimit_as, (limit_bytes, limit_bytes))
        except (ImportError, OSError, ValueError):
            pass

    return _apply_rlimit


def _drain_stream_bounded(
    stream: Any,
    target: bytearray,
    *,
    counter: list[int],
    max_bytes: int,
    lock: threading.Lock,
    overflow_event: threading.Event,
) -> None:
    """Read stream in 16 KiB chunks and signal overflow immediately if limit exceeded."""
    try:
        while not overflow_event.is_set():
            chunk = stream.read(16384)
            if not chunk:
                break
            with lock:
                counter[0] += len(chunk)
                if counter[0] > max_bytes:
                    overflow_event.set()
                    break
                target.extend(chunk)
    except (OSError, ValueError):
        return


class IsolatedSubprocessRunner:
    """Concurrency-bounded, memory-capped, timeout/cancel-safe subprocess executor."""

    def __init__(
        self,
        *,
        max_concurrent: int = 1,
        acquire_timeout_sec: float = 1.0,
    ) -> None:
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be >= 1.")
        if acquire_timeout_sec <= 0:
            raise ValueError("acquire_timeout_sec must be > 0.")
        self.max_concurrent = max_concurrent
        self.acquire_timeout_sec = acquire_timeout_sec
        self._semaphore = threading.BoundedSemaphore(max_concurrent)

    def run(
        self,
        args: Sequence[str],
        *,
        timeout_sec: float,
        memory_limit_mb: int = DEFAULT_SUBPROCESS_MEMORY_MB,
        max_output_bytes: int = MAX_SUBPROCESS_OUTPUT_BYTES,
        cwd: Path | str | None = None,
        cancel_event: threading.Event | None = None,
        extra_env: Mapping[str, str] | None = None,
    ) -> SubprocessResult:
        if timeout_sec <= 0:
            raise ValueError("timeout_sec must be > 0.")
        if memory_limit_mb <= 0:
            raise ValueError("memory_limit_mb must be > 0.")
        if max_output_bytes <= 0:
            raise ValueError("max_output_bytes must be > 0.")

        safe_args = validate_safe_command_args(args)
        isolated_env = build_isolated_subprocess_env(extra_env)

        acquired = self._semaphore.acquire(timeout=self.acquire_timeout_sec)
        if not acquired:
            raise DocumentProcessingError(
                "Document/OCR subprocess worker slots are busy; retry shortly.",
                error_code="OCR_CONCURRENCY_BUSY",
                status_code=503,
                retryable=True,
            )

        job: WindowsJobObject | None = None
        proc: subprocess.Popen[bytes] | None = None
        out_thread: threading.Thread | None = None
        err_thread: threading.Thread | None = None
        try:
            if os.name == "nt":
                try:
                    job = WindowsJobObject.create(memory_limit_mb=memory_limit_mb)
                except OSError as exc:
                    raise DocumentProcessingError(
                        f"Failed to initialize Windows Job Object isolation: {exc}",
                        error_code="SUBPROCESS_ISOLATION_FAILED",
                        status_code=500,
                    ) from exc

            popen_kwargs: dict[str, Any] = {
                "shell": False,
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "cwd": str(cwd) if cwd is not None else None,
                "env": isolated_env,
            }
            if os.name == "nt":
                create_new_group = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200))
                create_no_window = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
                popen_kwargs["creationflags"] = create_new_group | create_no_window
            else:
                popen_kwargs["start_new_session"] = True
                preexec = _make_posix_memory_preexec(memory_limit_mb)
                if preexec is not None:
                    popen_kwargs["preexec_fn"] = preexec

            start_mono = time.monotonic()
            try:
                proc = subprocess.Popen(safe_args, **popen_kwargs)  # noqa: S603  # nosec B603
            except FileNotFoundError as exc:
                raise DocumentProcessingError(
                    "Subprocess executable not found.",
                    error_code="SUBPROCESS_BINARY_NOT_FOUND",
                    status_code=503,
                ) from exc
            except OSError as exc:
                raise DocumentProcessingError(
                    f"Failed to launch isolated subprocess: {exc}",
                    error_code="SUBPROCESS_LAUNCH_FAILED",
                    status_code=500,
                ) from exc

            job_applied = False
            if job is not None:
                try:
                    job_applied = job.assign_process(proc)
                except OSError as exc:
                    terminate_process_tree(proc, job)
                    raise DocumentProcessingError(
                        f"Failed to bind child subprocess to Job Object: {exc}",
                        error_code="SUBPROCESS_ISOLATION_FAILED",
                        status_code=500,
                    ) from exc

            stdout_buf = bytearray()
            stderr_buf = bytearray()
            output_counter = [0]
            output_lock = threading.Lock()
            overflow_event = threading.Event()

            out_thread = threading.Thread(
                target=_drain_stream_bounded,
                args=(proc.stdout, stdout_buf),
                kwargs={
                    "counter": output_counter,
                    "max_bytes": max_output_bytes,
                    "lock": output_lock,
                    "overflow_event": overflow_event,
                },
                daemon=True,
            )
            err_thread = threading.Thread(
                target=_drain_stream_bounded,
                args=(proc.stderr, stderr_buf),
                kwargs={
                    "counter": output_counter,
                    "max_bytes": max_output_bytes,
                    "lock": output_lock,
                    "overflow_event": overflow_event,
                },
                daemon=True,
            )
            out_thread.start()
            err_thread.start()

            deadline = start_mono + timeout_sec
            while True:
                if overflow_event.is_set():
                    terminate_process_tree(proc, job)
                    raise DocumentProcessingError(
                        f"Subprocess output exceeded {max_output_bytes} byte limit.",
                        error_code="SUBPROCESS_OUTPUT_LIMIT_EXCEEDED",
                        status_code=422,
                    )
                if cancel_event is not None and cancel_event.is_set():
                    terminate_process_tree(proc, job)
                    raise DocumentProcessingError(
                        "Document processing subprocess was cancelled.",
                        error_code="SUBPROCESS_CANCELLED",
                        status_code=409,
                    )
                returncode = proc.poll()
                if returncode is not None:
                    break
                if time.monotonic() >= deadline:
                    terminate_process_tree(proc, job)
                    raise DocumentProcessingError(
                        "Document/OCR subprocess exceeded processing timeout.",
                        error_code="OCR_TIMEOUT",
                        status_code=504,
                        retryable=True,
                    )
                time.sleep(_POLL_INTERVAL_SEC)

            out_thread.join(timeout=2.0)
            err_thread.join(timeout=2.0)
            if overflow_event.is_set():
                raise DocumentProcessingError(
                    f"Subprocess output exceeded {max_output_bytes} byte limit.",
                    error_code="SUBPROCESS_OUTPUT_LIMIT_EXCEEDED",
                    status_code=422,
                )

            duration_ms = max(0, int((time.monotonic() - start_mono) * 1000))
            return SubprocessResult(
                returncode=returncode,
                stdout=bytes(stdout_buf),
                stderr=bytes(stderr_buf),
                duration_ms=duration_ms,
                output_bytes=output_counter[0],
                memory_limit_mb=memory_limit_mb,
                job_object_applied=job_applied,
            )
        finally:
            if proc is not None and proc.poll() is None:
                terminate_process_tree(proc, job)
            if proc is not None:
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        with contextlib.suppress(OSError):
                            stream.close()
            if out_thread is not None and out_thread.is_alive():
                out_thread.join(timeout=0.5)
            if err_thread is not None and err_thread.is_alive():
                err_thread.join(timeout=0.5)
            if job is not None:
                job.close()
            self._semaphore.release()
