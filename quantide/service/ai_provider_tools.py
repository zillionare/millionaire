"""Strict four-tool sandbox for the data-provider AI workshop.

The tools mirror the provider CLI: write one plugin file into ``provider_dir``,
run the data wind tunnel, register only a current ``PASS`` and sync the sample
window.  Every step that executes provider code runs in a disposable child
process, and no tool offers a shell, arbitrary path access or arbitrary URL
fetch.  Credentials reach the child through its environment; the model only
ever sees the variable *names* a plugin declares.
"""

from __future__ import annotations

import datetime as dt
import threading
from pathlib import Path
from typing import Any

from quantide.config.paths import get_app_config_dir
from quantide.data.datasets.registry import provider_dir
from quantide.service.ai_tool_support import (
    AIToolError,
    artifact_root,
    execute_whitelisted,
    prepare_isolated_worker,
    run_process,
    run_smoke,
    smoke_failure,
    target_path,
    write_result,
)

WIND_BUDGET_SECONDS = 120.0
SYNC_BUDGET_SECONDS = 150.0
SMOKE_BUDGET_SECONDS = 10.0


def _payload_base() -> dict[str, Any]:
    from quantide.config.settings import get_data_home

    return {"config_home": str(get_app_config_dir()), "data_home": get_data_home()}


def _provider_root() -> Path:
    return artifact_root(provider_dir())


#: Built-in provider ids the workshop must never overwrite.
RESERVED_PROVIDER_IDS = frozenset({"tushare", "baostock"})


def _target(provider_id: str) -> Path:
    return target_path(
        _provider_root(), provider_id, reserved=RESERVED_PROVIDER_IDS, label="provider"
    )


def _smoke_worker(target: str, provider_id: str) -> dict[str, Any]:
    """Load the freshly written plugin and validate its declaration."""
    try:
        from quantide.data.datasets.discovery import load_provider
        from quantide.data.datasets.registry import source_hash_for

        provider = load_provider(Path(target), source_hash_for(Path(target)))
    except Exception as exc:
        return smoke_failure(
            str(getattr(exc, "reason", "load_error")), str(getattr(exc, "detail", exc))
        )
    if provider.provider_id != provider_id:
        return smoke_failure(
            "metadata",
            f"PROVIDER_PLUGIN.provider_id 必须是 {provider_id}，实际为 {provider.provider_id}",
        )
    return {
        "passed": True,
        "provider_id": provider.provider_id,
        "capabilities": [
            {
                "dataset": capability.dataset,
                "markets": list(capability.markets),
                "interval": capability.interval,
            }
            for capability in provider.capabilities
        ],
        "env_requirements": list(provider.env_requirements),
    }


def write_provider_plugin(
    arguments: dict[str, Any] | None = None, **_kwargs: Any
) -> dict[str, Any]:
    """Atomically write one provider file inside ``provider_dir``."""
    args = arguments or {}
    provider_id = str(args.get("provider_id") or "").strip()
    code = str(args.get("code") or "")
    if not code.strip():
        raise AIToolError("empty_code", "Provider 代码不能为空。")
    target = _target(provider_id)
    return write_result(
        id_argument="provider_id",
        artifact_id=provider_id,
        target=target,
        code=code,
        smoke_check=lambda: run_smoke(
            _smoke_worker, (str(target), provider_id), budget_seconds=SMOKE_BUDGET_SECONDS
        ),
        label=" Provider ",
    )


def _check_worker(payload: dict[str, Any]) -> dict[str, Any]:
    prepare_isolated_worker(payload)
    from quantide.service.provider_service import check_provider

    outcome = check_provider(payload["provider_id"], directory=payload["directory"], isolated=False)
    return {"exit_code": outcome.exit_code, **outcome.report.as_dict()}


def _register_worker(payload: dict[str, Any]) -> dict[str, Any]:
    prepare_isolated_worker(payload)
    from quantide.service.provider_service import register_provider

    outcome = register_provider(
        payload["provider_id"], directory=payload["directory"], isolated=False
    )
    return {
        "exit_code": outcome.exit_code,
        "registered": outcome.exit_code == 0,
        **outcome.report.as_dict(),
    }


def _sync_worker(payload: dict[str, Any]) -> dict[str, Any]:
    prepare_isolated_worker(payload)
    from quantide.service.provider_sync import sync_provider

    plan = sync_provider(
        payload["provider_id"],
        start=payload.get("start"),
        end=payload.get("end"),
        directory=payload["directory"],
    )
    return plan.as_dict()


def _check_summary(report: dict[str, Any]) -> dict[str, Any]:
    diagnostics = []
    for check in report.get("checks") or []:
        if not isinstance(check, dict) or check.get("status") not in {"FAIL", "INCONCLUSIVE"}:
            continue
        diagnostics.append(
            {
                "code": check.get("check_id"),
                "message": check.get("message"),
                "dataset": check.get("dataset"),
                "details": check.get("details") or {},
            }
        )
    return {
        "ok": report.get("status") == "PASS",
        "provider_id": report.get("provider_id"),
        "status": report.get("status"),
        "fingerprint": report.get("fingerprint"),
        "sample_version": report.get("sample_version"),
        "first_difference": report.get("first_difference"),
        "coverage": report.get("coverage") or {},
        "diagnostics": diagnostics,
        "report": report,
    }


def run_provider_wind_tunnel(
    arguments: dict[str, Any] | None = None,
    *,
    cancel: threading.Event | None = None,
    **_kwargs: Any,
) -> dict[str, Any]:
    """Run L1/L2/L3 for one provider inside an isolated subprocess."""
    args = arguments or {}
    provider_id = str(args.get("provider_id") or "").strip()
    target = _target(provider_id)
    if not target.is_file():
        raise AIToolError("provider_missing", f"Provider 文件不存在: {provider_id}.py")
    result = run_process(
        _check_worker,
        {**_payload_base(), "provider_id": provider_id, "directory": str(target.parent)},
        timeout=WIND_BUDGET_SECONDS,
        cancel=cancel,
    )
    if not isinstance(result, dict):
        raise AIToolError("worker_failed", "风洞子进程没有返回结构化结果。")
    return _check_summary(result)


def register_provider(
    arguments: dict[str, Any] | None = None,
    *,
    cancel: threading.Event | None = None,
    **_kwargs: Any,
) -> dict[str, Any]:
    """Register one provider only when its current fingerprint is PASS."""
    args = arguments or {}
    provider_id = str(args.get("provider_id") or "").strip()
    target = _target(provider_id)
    if not target.is_file():
        raise AIToolError("provider_missing", f"Provider 文件不存在: {provider_id}.py")
    result = run_process(
        _register_worker,
        {**_payload_base(), "provider_id": provider_id, "directory": str(target.parent)},
        timeout=WIND_BUDGET_SECONDS,
        cancel=cancel,
    )
    if not isinstance(result, dict):
        raise AIToolError("worker_failed", "注册子进程没有返回结构化结果。")
    summary = _check_summary(result)
    summary["registered"] = bool(result.get("registered"))
    if not summary["registered"]:
        summary["message"] = (
            f"当前风洞状态为 {summary['status']}，只有当前指纹 PASS 可注册；"
            "请先修正 Provider 并重新运行 run_provider_wind_tunnel。"
        )
    return summary


def sync_provider_sample(
    arguments: dict[str, Any] | None = None,
    *,
    cancel: threading.Event | None = None,
    **_kwargs: Any,
) -> dict[str, Any]:
    """Write the enabled (dataset, market) slices into the local standard store."""
    args = arguments or {}
    provider_id = str(args.get("provider_id") or "").strip()
    target = _target(provider_id)
    if not target.is_file():
        raise AIToolError("provider_missing", f"Provider 文件不存在: {provider_id}.py")
    start, end = _window(args)
    result = run_process(
        _sync_worker,
        {
            **_payload_base(),
            "provider_id": provider_id,
            "directory": str(target.parent),
            "start": start.isoformat(),
            "end": end.isoformat(),
        },
        timeout=SYNC_BUDGET_SECONDS,
        cancel=cancel,
    )
    if not isinstance(result, dict):
        raise AIToolError("worker_failed", "同步子进程没有返回结构化结果。")
    refused = list(result.get("refused") or [])
    failed_slices = list(result.get("failed_slices") or [])
    results = list(result.get("results") or [])
    all_not_writable = bool(results) and all(
        "not_writable" in (item.get("skipped") or []) for item in results if isinstance(item, dict)
    )
    diagnostics = [*refused, *failed_slices]
    if all_not_writable:
        diagnostics.append(
            {
                "code": "not_writable",
                "message": "目标数据集仅用于验证与转发，未写入本地存储（not_writable）",
            }
        )
    return {
        "ok": not refused and not failed_slices and not all_not_writable,
        "provider_id": provider_id,
        "start": start.isoformat(),
        "end": end.isoformat(),
        **result,
        "diagnostics": diagnostics,
    }


def _parse_enable_args(
    arguments: dict[str, Any] | None,
) -> tuple[str, Path, Any, str, str | None]:
    from quantide.data.datasets.schema import ALL_DATASETS

    args = arguments or {}
    provider_id = str(args.get("provider_id") or "").strip()
    target = _target(provider_id)
    if not target.is_file():
        raise AIToolError("provider_missing", f"Provider 文件不存在: {provider_id}.py")
    raw_dataset = str(args.get("dataset") or "").strip()
    dataset = next((item for item in ALL_DATASETS if item == raw_dataset), None)
    market = str(args.get("market") or "").strip()
    raw_interval = args.get("interval")
    interval = str(raw_interval).strip() if raw_interval not in (None, "") else None
    if dataset is None or not market:
        raise AIToolError("invalid_request", "enable_provider 需要合法的 dataset 与 market。")
    return provider_id, target.parent, dataset, market, interval


def enable_provider(
    arguments: dict[str, Any] | None = None,
    *,
    cancel: threading.Event | None = None,
    **_kwargs: Any,
) -> dict[str, Any]:
    """Enable one checked provider slice and report D-42 consistency when bar data exists."""
    from quantide.data.datasets.errors import ProviderError
    from quantide.service.provider_service import enable_with_consistency

    _ = cancel
    provider_id, directory, dataset, market, interval = _parse_enable_args(arguments)
    try:
        key, consistency = enable_with_consistency(
            provider_id,
            dataset=dataset,
            market=market,
            interval=interval,
            directory=directory,
        )
    except (ProviderError, ValueError, KeyError) as exc:
        raise AIToolError("enable_refused", str(exc)) from exc
    return {
        "ok": True,
        "provider_id": provider_id,
        "key": key,
        "consistency": consistency,
    }


def _window(arguments: dict[str, Any]) -> tuple[dt.date, dt.date]:
    """Resolve the sync window, defaulting to the sample set's recent layer."""
    from quantide.data.datasets.samples import load_manifest

    manifest = load_manifest()
    entry = manifest.datasets.get("bars:1d") or manifest.datasets.get("st_status")
    default_end = dt.date.fromisoformat(entry.end) if entry and entry.end else dt.date.today()
    default_start = dt.date.fromisoformat(entry.start) if entry and entry.start else default_end
    raw_start = str(arguments.get("start") or "").strip()
    raw_end = str(arguments.get("end") or "").strip()
    try:
        start = dt.date.fromisoformat(raw_start) if raw_start else default_start
        end = dt.date.fromisoformat(raw_end) if raw_end else default_end
    except ValueError as exc:
        raise AIToolError("invalid_window", "start/end 必须是 YYYY-MM-DD。") from exc
    if start > end:
        raise AIToolError("invalid_window", "start 不能晚于 end。")
    return start, end


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "write_provider_plugin",
            "description": "只在 provider_dir 直接子级写入合法 provider_id.py 数据源插件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "provider_id": {"type": "string"},
                    "code": {"type": "string"},
                },
                "required": ["provider_id", "code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_provider_wind_tunnel",
            "description": "在受控子进程运行数据风洞 L1/L2/L3，返回状态与首个差异。",
            "parameters": {
                "type": "object",
                "properties": {"provider_id": {"type": "string"}},
                "required": ["provider_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "register_provider",
            "description": "仅当当前指纹风洞 PASS 时注册 Provider 并记录指纹。",
            "parameters": {
                "type": "object",
                "properties": {"provider_id": {"type": "string"}},
                "required": ["provider_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "enable_provider",
            "description": (
                "启用已通过当前风洞的 Provider 切片，并在存在 1d/30m 数据时返回一致性检查结果。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "provider_id": {"type": "string"},
                    "dataset": {"type": "string"},
                    "market": {"type": "string"},
                    "interval": {"type": ["string", "null"]},
                },
                "required": ["provider_id", "dataset", "market"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sync_provider_sample",
            "description": "把已启用（数据集, 市场）的样本窗口写入本地标准存储。",
            "parameters": {
                "type": "object",
                "properties": {
                    "provider_id": {"type": "string"},
                    "start": {"type": ["string", "null"]},
                    "end": {"type": ["string", "null"]},
                },
                "required": ["provider_id"],
            },
        },
    },
]

TOOL_HANDLERS: dict[str, Any] = {
    "write_provider_plugin": write_provider_plugin,
    "run_provider_wind_tunnel": run_provider_wind_tunnel,
    "register_provider": register_provider,
    "enable_provider": enable_provider,
    "sync_provider_sample": sync_provider_sample,
}

_CANCELLABLE = {
    "run_provider_wind_tunnel",
    "register_provider",
    "enable_provider",
    "sync_provider_sample",
}


def execute_tool(
    name: str,
    arguments: dict[str, Any],
    *,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    """Execute one whitelisted provider tool or return a structured refusal."""
    return execute_whitelisted(TOOL_HANDLERS, _CANCELLABLE, name, arguments, cancel=cancel)


__all__ = [
    "TOOL_HANDLERS",
    "TOOL_SCHEMAS",
    "enable_provider",
    "execute_tool",
    "register_provider",
    "run_provider_wind_tunnel",
    "sync_provider_sample",
    "write_provider_plugin",
]
