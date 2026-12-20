"""Shared sandbox primitives for every AI workbench tool set.

Factor, data-provider and strategy workshops all write one plugin file inside a
single user directory and run their checks in a disposable child process.  The
path validation, the structured refusal type and the subprocess plumbing live
here so the three tool sets cannot drift apart (and so the same refusal codes
reach the agent loop whichever artifact kind is active).
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import Any, Protocol, cast

from quantide.service.process_runner import (
    CANCELLED,
    FAILED,
    MEMORY,
    SUCCEEDED,
    TIMEOUT,
    run_isolated,
)

ARTIFACT_ID = re.compile(r"^[a-z][a-z0-9_]{2,63}$")


class AIToolError(RuntimeError):
    """Structured tool refusal with a stable code for the agent loop."""

    def __init__(self, code: str, message: str, data: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data or {}

    def as_dict(self) -> dict[str, Any]:
        return {"ok": False, "code": self.code, "message": self.message, **self.data}


class Worker(Protocol):
    def __call__(self, *args: Any) -> Any: ...


def prepare_isolated_worker(payload: dict[str, Any]) -> None:
    """Point a child process at the same config/data home as the web process."""
    from quantide.config.paths import set_app_config_dir_override
    from quantide.data import init_data
    from quantide.data.sqlite import db

    if payload.get("config_home"):
        set_app_config_dir_override(payload["config_home"])
    if payload.get("dependency_env"):
        import sys

        site = str(payload["dependency_env"])
        if site not in sys.path:
            sys.path.insert(0, site)
    if payload.get("data_home"):
        # Never fetch during a workbench tool run: the child must stay offline
        # and must not turn an empty data home into a network call.
        init_data(str(payload["data_home"]), init_db=False, fetch_missing=False)
    if not db._initialized:
        from quantide.config.paths import get_app_db_path

        db.init(get_app_db_path())
    from quantide.config.settings import provider_environment

    for name, value in provider_environment().items():
        os.environ.setdefault(name, value)


def run_process(
    worker: Any,
    payload: dict[str, Any],
    *,
    timeout: float,
    cancel: Any,
    budget_marker: str = "",
    runner: Any = None,
) -> Any:
    """Run one worker under the shared budget/cancel contract.

    ``budget_marker`` names the exception type a worker raises for a resource
    budget; a child that dies with it is reported as ``resource_budget`` rather
    than a generic failure, because that limit says nothing about the code.
    ``runner`` lets a caller keep its own injectable ``run_isolated`` binding.
    """
    run = run_isolated if runner is None else runner
    outcome = run(worker, payload, timeout=timeout, cancel=cancel)
    if outcome.status == CANCELLED:
        raise AIToolError("cancelled", "任务已取消。")
    if outcome.status == TIMEOUT:
        raise AIToolError("timeout", "计算超时，已终止受控子进程。")
    if outcome.status == MEMORY:
        detail = str(outcome.error or "子进程超出资源预算")
        raise AIToolError(
            "resource_budget",
            f"研究窗口超出执行/数据预算，未产生统计结论（非插件代码缺陷）：{detail}",
            {"resource": "memory", "budget_detail": detail},
        )
    if outcome.status == FAILED:
        message = str(outcome.error or "子进程计算失败")
        if budget_marker and budget_marker in message:
            raise AIToolError(
                "resource_budget",
                f"研究窗口超出执行/数据预算，未产生统计结论（非插件代码缺陷）：{message}",
                {"resource": "memory", "budget_detail": message},
            )
        raise AIToolError("worker_failed", message)
    if outcome.status != SUCCEEDED:
        raise AIToolError("worker_failed", f"未知子进程状态: {outcome.status}")
    value = outcome.value
    if isinstance(value, dict) and "__tool_error__" in value:
        error = dict(value["__tool_error__"])
        data = {key: item for key, item in error.items() if key not in {"code", "message"}}
        raise AIToolError(
            str(error.get("code") or "worker_failed"),
            str(error.get("message") or "子进程计算失败"),
            data,
        )
    return value


def artifact_root(directory: str | Path) -> Path:
    """Resolve and create the one directory a workbench may write into."""
    root = Path(directory).resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def target_path(
    root: Path,
    artifact_id: str,
    *,
    reserved: set[str] | frozenset[str] = frozenset(),
    label: str,
) -> Path:
    """Validate one ``<artifact_id>.py`` target directly under ``root``.

    Refuses a malformed id, a built-in name and any path that escapes the
    directory (``..``, absolute components, symlinks) before anything is written.
    """
    if not ARTIFACT_ID.fullmatch(artifact_id):
        raise AIToolError(f"invalid_{label}_id", f"{label}_id 必须匹配 ^[a-z][a-z0-9_]{{2,63}}$")
    if artifact_id in reserved:
        raise AIToolError("builtin_conflict", f"{artifact_id} 与内置名称重名，禁止覆盖。")
    target = root / f"{artifact_id}.py"
    resolved = target.resolve(strict=False)
    if target.is_symlink() or resolved.parent != root or resolved.name != target.name:
        raise AIToolError("path_escape", f"目标路径越出 {label}_dir 直接子级，已拒绝写入。")
    return target


def smoke_failure(stage: str, message: str) -> dict[str, Any]:
    return {"passed": False, "stage": stage, "message": message}


def run_smoke(
    worker: Any,
    args: tuple[Any, ...],
    *,
    budget_seconds: float,
) -> dict[str, Any]:
    """Run a write-time pre-check in an isolated, budgeted child process."""
    from quantide.factors.plugins import _plugin_budget

    try:
        timeout, memory_bytes = _plugin_budget()
        outcome = run_isolated(
            worker,
            *args,
            timeout=min(float(timeout), budget_seconds),
            memory_bytes=memory_bytes,
        )
    except Exception as exc:
        return smoke_failure("worker_failed", str(exc))
    if outcome.status == TIMEOUT:
        return smoke_failure("timeout", f"烟雾预检超过 {budget_seconds:g}s，疑似死循环")
    if outcome.status == MEMORY:
        return smoke_failure("memory", "烟雾预检超过内存预算")
    if outcome.status == SUCCEEDED and isinstance(outcome.value, dict):
        return outcome.value
    return smoke_failure("worker_failed", str(outcome.error or "烟雾预检子进程未返回结果"))


def write_plugin_file(target: Path, code: str, *, label: str) -> str:
    """Atomically write one plugin file (0600) and return its short source hash.

    Writing to a temp file and replacing means a crash never leaves a half
    written plugin behind, and the chmod keeps the file private on POSIX.
    """
    from quantide.core.atomic_files import atomic_path

    try:
        with atomic_path(target) as temporary:
            temporary.write_text(code, encoding="utf-8")
            if os.name != "nt":
                os.chmod(temporary, 0o600)
    except OSError as exc:
        raise AIToolError("write_failed", f"写入{label}文件失败: {exc}") from exc
    return hashlib.sha256(code.encode("utf-8")).hexdigest()[:16]


def write_result(
    *,
    id_argument: str,
    artifact_id: str,
    target: Path,
    code: str,
    smoke_check: Any,
    label: str,
) -> dict[str, Any]:
    """Write the plugin file, run its smoke check and build the tool result.

    The file must exist before the check runs (the child imports it), so the
    order is fixed here rather than left to each tool module.
    """
    source_hash = write_plugin_file(target, code, label=label)
    smoke = smoke_check()
    payload: dict[str, Any] = {
        "ok": True,
        id_argument: artifact_id,
        "path": str(target),
        "source_hash": source_hash,
        "smoke_check": smoke,
    }
    if not smoke.get("passed"):
        payload["message"] = str(smoke.get("message") or "smoke_check 未通过")
    return payload


def execute_whitelisted(
    handlers: dict[str, Any],
    cancellable: AbstractSet[str],
    name: str,
    arguments: dict[str, Any],
    *,
    cancel: Any = None,
) -> dict[str, Any]:
    """Run one whitelisted tool, turning typed refusals into result dicts."""
    handler = handlers.get(name)
    if handler is None:
        return {"ok": False, "code": "unknown_tool", "message": f"工具不在白名单: {name}"}
    try:
        if name in cancellable:
            return cast(dict[str, Any], handler(arguments, cancel=cancel))
        return cast(dict[str, Any], handler(arguments))
    except AIToolError as exc:
        return exc.as_dict()
    except Exception as exc:
        return {"ok": False, "code": "tool_failed", "message": str(exc)}


__all__ = [
    "ARTIFACT_ID",
    "AIToolError",
    "artifact_root",
    "execute_whitelisted",
    "prepare_isolated_worker",
    "run_process",
    "run_smoke",
    "smoke_failure",
    "target_path",
    "write_plugin_file",
]
