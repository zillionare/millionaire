"""Terminable subprocess execution for long factor computations."""

from __future__ import annotations

import ctypes
import io
import json
import multiprocessing
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from multiprocessing.process import BaseProcess
from typing import Any

SUCCEEDED = "succeeded"
FAILED = "failed"
CANCELLED = "cancelled"
TIMEOUT = "timeout"
MEMORY = "memory"


@dataclass(frozen=True)
class ProcessOutcome:
    status: str
    value: Any = None
    error: str = ""


def _limit_child_memory(limit: int | None) -> None:
    """Apply the platform-appropriate child memory ceiling before user code.

    Resident memory is enforced by the parent's native RSS monitor on Linux and
    Windows.  Linux deliberately receives no RLIMIT_AS/RLIMIT_DATA: numeric
    libraries reserve large anonymous address ranges and thread stacks that are
    not resident, so an address-space cap would abort healthy work.  macOS keeps
    its verified RLIMIT_DATA path.
    """
    if not limit or os.name == "nt" or sys.platform.startswith("linux"):
        return
    try:
        import resource
    except ImportError:  # pragma: no cover - non-POSIX
        return
    key = getattr(resource, "RLIMIT_DATA", None)
    if key is None:
        return
    try:
        resource.setrlimit(key, (limit, limit))
    except (OSError, ValueError):
        pass


class _ProcessMemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong),
        ("PageFaultCount", ctypes.c_ulong),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JobBasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", ctypes.c_ulong),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_ulong),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_ulong),
        ("SchedulingClass", ctypes.c_ulong),
    ]


class _JobExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobBasicLimits),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _windows_job(pid: int) -> int | None:
    """Assign the spawned process to a kill-on-close Job Object."""
    if os.name != "nt":
        return None
    try:
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        limits = _JobExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
        configured = kernel32.SetInformationJobObject(
            job, 9, ctypes.byref(limits), ctypes.sizeof(limits)
        )
        handle = kernel32.OpenProcess(0x0200 | 0x1000 | 0x0001, False, int(pid))
        assigned = bool(configured and handle and kernel32.AssignProcessToJobObject(job, handle))
        if handle:
            kernel32.CloseHandle(handle)
        if not assigned:
            kernel32.CloseHandle(job)
            return None
        return int(job)
    except Exception:  # pragma: no cover - non-Windows import
        return None


def _close_windows_job(job: int | None) -> None:
    if not job or os.name != "nt":
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle(job)
    except Exception:  # pragma: no cover
        pass


def _windows_rss_bytes(pid: int) -> int | None:
    """Read private working set through typed Win32 calls, independent of locale."""
    if os.name != "nt":
        return None
    try:
        from ctypes import wintypes

        process_query_limited_information = 0x1000
        process_vm_read = 0x0010
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        psapi = ctypes.WinDLL("psapi", use_last_error=True)  # type: ignore[attr-defined]
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_ProcessMemoryCounters),
            wintypes.DWORD,
        ]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(
            process_query_limited_information | process_vm_read, False, int(pid)
        )
        if not handle:
            return None
        counters = _ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        try:
            ok = psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb)
            return int(counters.WorkingSetSize) if ok else None
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # pragma: no cover - non-Windows import
        return None


def _rss_bytes(pid: int) -> int | None:
    """Read resident memory without adding a psutil dependency."""
    if os.name == "nt":
        return _windows_rss_bytes(pid)
    try:
        output = subprocess.run(
            ["ps", "-o", "rss=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=1,
            check=False,
        ).stdout.strip()
        return int(output.split()[0]) * 1024 if output else None
    except (OSError, ValueError, subprocess.SubprocessError, IndexError):
        return None


#: Worker results are UTF-8 JSON, never pickle (R-02).  A payload that is a
#: Polars DataFrame or raw bytes is written to a sidecar file and the JSON
#: envelope only names it, so unpickling untrusted data is impossible.
_RESULT_ENCODING = "json"
#: Refuse to load a result larger than this; a runaway worker is a failure, not
#: a parent-side memory spike.
_MAX_RESULT_BYTES = 64 * 1024 * 1024


class ResultTooLarge(RuntimeError):
    """A worker wrote a result beyond the size budget."""


class ResultNotReadable(RuntimeError):
    """A worker result is malformed, non-JSON or otherwise unusable."""


def _write_result(path: str, ok: bool, payload: Any) -> None:
    """Write ``(ok, payload)`` as JSON plus an optional binary sidecar.

    Only plain data (dict/list/str/int/float/bool/None) is accepted inline; a
    ``pl.DataFrame`` or ``bytes`` is spooled to ``<path>.data`` (IPC / raw).  A
    value that is none of these is rejected before it can reach the parent, so a
    Provider returning an object with ``__reduce__`` cannot execute in the parent.
    """
    envelope, sidecar = _encode_payload(path, ok, payload)
    del sidecar
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(envelope, handle, allow_nan=False, default=_json_default)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _encode_payload(path: str, ok: bool, payload: Any) -> tuple[dict[str, Any], bool]:
    """Return the JSON envelope and whether a binary sidecar was written."""
    import polars as pl

    if not ok:
        return {"ok": False, "error": str(payload)}, False
    if isinstance(payload, pl.DataFrame):
        payload.write_ipc(f"{path}.data")
        return {"ok": True, "kind": "frame", "data": f"{path}.data"}, True
    if isinstance(payload, (bytes, bytearray)):
        with open(f"{path}.data", "wb") as handle:
            handle.write(bytes(payload))
        return {"ok": True, "kind": "bytes", "data": f"{path}.data"}, True
    if not _is_plain_json(payload):
        # Refuse rather than fall back to pickle: a non-plain object is exactly
        # the arbitrary-code vector this transport exists to close (R-02).
        return {
            "ok": False,
            "error": f"worker returned a non-JSON type: {type(payload).__name__}",
        }, False
    return {"ok": True, "kind": "json", "value": payload}, False


def _is_plain_json(value: Any) -> bool:
    """Whether ``value`` round-trips through strict JSON (no NaN/Inf, no objects).

    ``date``/``datetime``/``Enum`` are framework-produced scalars with an
    unambiguous text form; they are coerced to strings rather than rejected.
    Any other object is refused, so a user object with ``__reduce__`` can never
    be reconstructed in the parent.
    """
    import datetime as dt
    from enum import Enum

    def _reject(obj: Any) -> Any:
        if isinstance(obj, (dt.date, dt.datetime)):
            return obj.isoformat()
        if isinstance(obj, Enum):
            return obj.value
        raise TypeError(f"non-JSON type: {type(obj).__name__}")

    try:
        json.dumps(value, allow_nan=False, default=_reject)
    except (TypeError, ValueError):
        return False
    return True


def _json_default(obj: Any) -> Any:
    """Serialise the framework scalars that legitimately appear in worker output."""
    import datetime as dt
    from enum import Enum

    if isinstance(obj, (dt.date, dt.datetime)):
        return obj.isoformat()
    if isinstance(obj, Enum):
        return obj.value
    raise TypeError(f"non-JSON type: {type(obj).__name__}")


def _read_bounded_regular_file(path: str, limit: int, label: str = "worker result") -> bytes:
    """Safely read a regular, non-symlink file up to ``limit`` bytes."""
    if not path:
        raise ResultNotReadable(f"{label} path is missing")
    lst = os.lstat(path)
    if not stat.S_ISREG(lst.st_mode):
        raise ResultNotReadable(f"{label} is not a regular file")
    if lst.st_size > limit:
        raise ResultTooLarge(f"{label} is {lst.st_size} bytes (limit {limit})")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        with os.fdopen(fd, "rb") as handle:
            fst = os.fstat(handle.fileno())
            if not stat.S_ISREG(fst.st_mode) or (fst.st_dev, fst.st_ino) != (
                lst.st_dev,
                lst.st_ino,
            ):
                raise ResultNotReadable(f"{label} changed during read")
            if fst.st_size > limit:
                raise ResultTooLarge(f"{label} is {fst.st_size} bytes (limit {limit})")
            raw = handle.read(limit + 1)
    except OSError as exc:
        raise ResultNotReadable(f"{label} cannot be read: {exc}") from exc
    if len(raw) > limit:
        raise ResultTooLarge(f"{label} exceeded {limit} bytes")
    return raw


def _validated_sidecar_path(reported: Any, expected: str) -> str:
    if not isinstance(reported, str) or not reported:
        raise ResultNotReadable("worker sidecar path is missing")
    if os.path.normpath(os.path.abspath(reported)) != os.path.normpath(os.path.abspath(expected)):
        raise ResultNotReadable("worker sidecar path does not match parent path")
    return expected


def _read_result(
    path: str, *, expected_sidecar: str | None = None, frame_limit: int = 0
) -> tuple[bool, Any]:
    """Read a worker result from JSON (and its sidecar), never unpickling."""
    raw = _read_bounded_regular_file(path, _MAX_RESULT_BYTES, "worker result")
    envelope = json.loads(raw.decode("utf-8"))
    if not isinstance(envelope, dict) or "ok" not in envelope:
        raise ResultNotReadable("worker result is not a JSON envelope")
    if not envelope["ok"]:
        return False, str(envelope.get("error") or "")
    kind = envelope.get("kind")
    if kind == "json":
        return True, envelope.get("value")
    sidecar_target = expected_sidecar if expected_sidecar is not None else f"{path}.data"
    if kind == "frame":
        sidecar = _validated_sidecar_path(envelope.get("data"), sidecar_target)
        # Only the parent can grant a larger allowance for a known input panel.
        limit = max(_MAX_RESULT_BYTES, min(frame_limit, 512 * 1024 * 1024))
        return True, _read_frame_sidecar(sidecar, limit)
    if kind == "bytes":
        sidecar = _validated_sidecar_path(envelope.get("data"), sidecar_target)
        return True, _read_bounded_regular_file(sidecar, _MAX_RESULT_BYTES, "worker bytes sidecar")
    raise ResultNotReadable(f"unknown worker result kind: {kind!r}")


def _read_frame_sidecar(path: str, limit: int) -> Any:
    import polars as pl

    raw = _read_bounded_regular_file(path, limit, "worker frame sidecar")
    return pl.read_ipc(io.BytesIO(raw), memory_map=False)


#: A crashed worker's stderr is diagnostic evidence; keep only its tail so a
#: noisy log cannot flood the parent's error string or memory.
_STDERR_TAIL_BYTES = 4096
_STDERR_SUMMARY_LIMIT = 400
_STDERR_SUMMARY_LINES = 4


def _redirect_stderr(path: str) -> None:
    """Send the child's stderr to ``path`` so native crashes keep their diagnostics."""
    if not path:
        return
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
        handle = os.open(path, flags, 0o600)
    except OSError:
        return
    try:
        os.dup2(handle, 2)
    except OSError:
        pass
    finally:
        try:
            os.close(handle)
        except OSError:
            pass


def _child(
    target: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    result_path: str,
    memory_bytes: int | None,
    stderr_path: str = "",
) -> None:
    _redirect_stderr(stderr_path)
    if os.name != "nt":
        if not os.environ.get("QUANTIDE_OWNED_WORKER"):
            try:
                os.setsid()
            except OSError:
                pass
        os.environ["QUANTIDE_OWNED_WORKER"] = "1"
    _limit_child_memory(memory_bytes)
    try:
        _write_result(result_path, True, target(*args, **kwargs))
    except BaseException as exc:
        try:
            _write_result(result_path, False, f"{type(exc).__name__}: {exc}")
        except BaseException:
            pass


def _descendant_pids(root_pid: int) -> list[int]:
    if os.name == "nt":
        return []
    try:
        output = subprocess.run(
            ["ps", "-eo", "pid=,ppid="], capture_output=True, text=True, timeout=2, check=False
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    children: dict[int, list[int]] = {}
    for line in output.splitlines():
        parts = line.split()
        if len(parts) != 2 or not all(part.isdigit() for part in parts):
            continue
        pid, parent = int(parts[0]), int(parts[1])
        children.setdefault(parent, []).append(pid)
    found: list[int] = []
    stack = [root_pid]
    while stack:
        parent = stack.pop()
        for child in children.get(parent, []):
            found.append(child)
            stack.append(child)
    return found


def _signal_group(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except (OSError, ProcessLookupError):
        pass


def _owns_process_group(pid: int, *, exited_hint: bool = False) -> bool:
    try:
        return os.getpgid(pid) == pid
    except ProcessLookupError:
        return exited_hint
    except OSError:
        return False


def _signal_children(pids: list[int], sig: int) -> None:
    for child in reversed(pids):
        try:
            os.kill(child, sig)
        except (OSError, ProcessLookupError):
            pass


def _terminate(process: BaseProcess, owned_group_hint: bool | None = None) -> None:
    pid = process.pid
    if pid is None:
        process.join(timeout=2)
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            timeout=3,
            check=False,
        )
        if process.is_alive():
            process.terminate()
        process.join(timeout=2)
        if process.is_alive():
            process.kill()
            process.join(timeout=2)
        return
    owned_group = _owns_process_group(pid, exited_hint=bool(owned_group_hint))
    descendants = [] if owned_group else _descendant_pids(pid)
    if owned_group:
        _signal_group(pid, signal.SIGTERM)
    else:
        _signal_children(descendants, signal.SIGTERM)
    if process.is_alive():
        process.terminate()
    process.join(timeout=2)
    if owned_group:
        _signal_group(pid, signal.SIGKILL)
    else:
        _signal_children(descendants, signal.SIGKILL)
    if process.is_alive():
        process.kill()
        process.join(timeout=2)


def _budget_outcome(
    process: BaseProcess,
    deadline: float | None,
    cancel: threading.Event | None,
) -> ProcessOutcome | None:
    if cancel is not None and cancel.is_set():
        return ProcessOutcome(CANCELLED)
    if deadline is not None and time.monotonic() >= deadline:
        return ProcessOutcome(TIMEOUT, error="computation exceeded its time budget")
    return None


def _memory_outcome(
    pid: int | None, memory_bytes: int | None, failures: int
) -> tuple[ProcessOutcome | None, int]:
    if memory_bytes is None or pid is None:
        return None, 0
    rss = _rss_bytes(pid)
    if rss is None:
        failures += 1
        if failures >= 20:
            return ProcessOutcome(FAILED, error="memory budget could not be measured"), failures
        return None, failures
    if rss > memory_bytes:
        return (
            ProcessOutcome(
                MEMORY,
                error=f"computation exceeded its memory budget ({rss} > {memory_bytes})",
            ),
            0,
        )
    return None, 0


def _ready_result(
    process: BaseProcess, result_path: str, frame_limit: int
) -> ProcessOutcome | None:
    if not os.path.exists(result_path):
        return None
    try:
        ok, payload = _read_result(result_path, frame_limit=frame_limit)
    except ResultTooLarge as exc:
        return ProcessOutcome(FAILED, error=str(exc))
    except (EOFError, OSError, ValueError, ResultNotReadable):
        if process.is_alive():
            return None
        return ProcessOutcome(FAILED, error="worker result was not readable")
    # Keep the worker unreaped until _terminate can inspect its process group;
    # an exited leader must still be able to kill descendants in that group.
    if ok:
        return ProcessOutcome(SUCCEEDED, payload)
    return ProcessOutcome(FAILED, error=str(payload))


def _exit_status_text(exitcode: int) -> str:
    """Describe how a worker ended without turning a negative code into a signal number."""
    if exitcode < 0:
        number = -exitcode
        try:
            name = signal.Signals(number).name
        except ValueError:
            name = ""
        return f"signal {name} (-{number})" if name else f"signal {-number}"
    return f"exit code {exitcode}"


def _stderr_summary(path: str) -> str:
    """Return a bounded tail of the worker's stderr, keeping the last meaningful lines."""
    if not path:
        return ""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - _STDERR_TAIL_BYTES))
            raw = handle.read(_STDERR_TAIL_BYTES)
    except OSError:
        return ""
    text = raw[-_STDERR_TAIL_BYTES:].decode("utf-8", errors="replace")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    summary = " | ".join(lines[-_STDERR_SUMMARY_LINES:])
    if len(summary) > _STDERR_SUMMARY_LIMIT:
        summary = summary[-_STDERR_SUMMARY_LIMIT:]
    return summary


def _worker_crash_error(process: BaseProcess, stderr_path: str) -> str:
    """Keep the stable prefix tests/plugins rely on, then append the real cause."""
    error = "worker exited without a result"
    # ``is_alive()`` already polls the child, so exitcode is normally set; the
    # short join covers a platform or fake process that has not reported it yet.
    if process.exitcode is None:
        process.join(timeout=0.5)
    if process.exitcode is not None:
        error = f"{error} ({_exit_status_text(process.exitcode)})"
    summary = _stderr_summary(stderr_path)
    if summary:
        error = f"{error}; stderr: {summary}"
    return error


def _await_result(
    process: BaseProcess,
    result_path: str,
    deadline: float | None,
    cancel: threading.Event | None,
    memory_bytes: int | None,
    frame_limit: int,
    stderr_path: str = "",
) -> ProcessOutcome:
    rss_failures = 0
    while True:
        budget = _budget_outcome(process, deadline, cancel)
        if budget is not None:
            return budget
        memory_outcome, rss_failures = _memory_outcome(process.pid, memory_bytes, rss_failures)
        if memory_outcome is not None:
            return memory_outcome
        ready = _ready_result(process, result_path, frame_limit)
        if ready is not None:
            return ready
        if not process.is_alive():
            return ProcessOutcome(FAILED, error=_worker_crash_error(process, stderr_path))
        time.sleep(0.05)


def run_isolated(
    target: Callable[..., Any],
    *args: Any,
    timeout: float | None = None,
    memory_bytes: int | None = None,
    cancel: threading.Event | None = None,
    frame_limit: int = 0,
    kwargs: dict[str, Any] | None = None,
) -> ProcessOutcome:
    """Run one picklable target in a child process and terminate it on budget expiry."""
    context = multiprocessing.get_context("spawn")
    work_dir = tempfile.mkdtemp(prefix="quantide-worker-")
    result_path = os.path.join(work_dir, "result")
    stderr_path = os.path.join(work_dir, "stderr.log")
    owned_group_hint = not os.environ.get("QUANTIDE_OWNED_WORKER")
    process = context.Process(
        target=_child,
        args=(target, args, kwargs or {}, result_path, memory_bytes, stderr_path),
        daemon=False,
    )
    process.start()
    job = _windows_job(process.pid) if process.pid is not None else None
    deadline = None if timeout is None else time.monotonic() + timeout
    try:
        return _await_result(
            process, result_path, deadline, cancel, memory_bytes, frame_limit, stderr_path
        )
    finally:
        _terminate(process, owned_group_hint)
        _close_windows_job(job)
        shutil.rmtree(work_dir, ignore_errors=True)


@contextmanager
def isolated_cwd(prefix: str = "quantide-provider-cwd-") -> Iterator[str]:
    """Run inside a fresh scratch directory and restore cwd before cleanup.

    Windows refuses to remove a directory while it is still the process's
    current working directory (``WinError 32``), so the previous directory must
    be restored before ``TemporaryDirectory`` exits.
    """
    previous = os.getcwd()
    with tempfile.TemporaryDirectory(prefix=prefix) as scratch:
        os.chdir(scratch)
        try:
            yield scratch
        finally:
            os.chdir(previous)
