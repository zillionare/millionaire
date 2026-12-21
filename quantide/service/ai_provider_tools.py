"""Strict five-tool sandbox for the data-provider AI workshop.

The tools mirror the provider CLI: write one plugin file into ``provider_dir``,
run the data wind tunnel, register only a current ``PASS`` and sync the sample
window.  Every step that executes provider code runs in a disposable child
process, and no tool offers a shell, arbitrary path access or arbitrary URL
fetch.  Credentials reach the child through its environment; the model only
ever sees the variable *names* a plugin declares.
"""

from __future__ import annotations

import datetime as dt
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from quantide.config.paths import get_app_config_dir
from quantide.data.datasets.provider_envs import RESERVED_PROVIDER_IDS
from quantide.data.datasets.registry import provider_dir
from quantide.service.ai_provider_context import missing_env_names
from quantide.service.ai_tool_support import (
    ARTIFACT_ID,
    AIToolError,
    artifact_root,
    execute_whitelisted,
    prepare_isolated_worker,
    run_process,
    run_smoke,
    smoke_failure,
    target_path,
    write_plugin_file,
)

WIND_BUDGET_SECONDS = 120.0
SYNC_BUDGET_SECONDS = 150.0
SMOKE_BUDGET_SECONDS = 10.0
INSTALL_BUDGET_SECONDS = 180.0


def _validate_provider_id(provider_id: str) -> str:
    if not ARTIFACT_ID.fullmatch(provider_id):
        raise AIToolError("invalid_provider_id", "provider_id 必须匹配 ^[a-z][a-z0-9_]{2,63}$")
    if provider_id in RESERVED_PROVIDER_IDS:
        raise AIToolError("builtin_conflict", f"{provider_id} 与内置名称重名，禁止覆盖。")
    return provider_id


def _dependency_site(provider_id: str) -> Path:
    """Return the one private site-packages path used by install and child imports."""
    from quantide.data.datasets.provider_envs import private_site_target

    _validate_provider_id(provider_id)
    site = private_site_target(provider_id)
    if site is None:
        raise AIToolError("invalid_provider_id", "provider_id 不能作为私有依赖目录名")
    return site


def _payload_base(provider_id: str = "") -> dict[str, Any]:
    from quantide.config.settings import get_data_home

    payload: dict[str, Any] = {
        "config_home": str(get_app_config_dir()),
        "data_home": get_data_home(),
    }
    if provider_id:
        _validate_provider_id(provider_id)
        site = _dependency_site(provider_id)
        if site.is_dir():
            payload["dependency_env"] = str(site)
    return payload


def _provider_root() -> Path:
    return artifact_root(provider_dir())


DEPENDENCY_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9_.-]*(?:\[[A-Za-z0-9_.-]+\])?"
    r"(?:==|>=|<=|~=|!=|>|<)[A-Za-z0-9][A-Za-z0-9.*+!-]*\Z"
)


def _validate_dependencies(deps: tuple[str, ...]) -> None:
    if any(len(x) > 200 or not DEPENDENCY_PATTERN.fullmatch(x) for x in deps):
        raise AIToolError(
            "invalid_dependencies", "必须提供带版本约束的第三方依赖列表，例如 package==1.2.3。"
        )


def _install_worker(payload: dict[str, Any]) -> dict[str, Any]:
    site = artifact_root(Path(payload["site"]))
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--target",
                str(site),
                *payload["dependencies"],
            ],
            capture_output=True,
            text=True,
            timeout=float(payload.get("timeout") or INSTALL_BUDGET_SECONDS - 5),
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "returncode": -1, "message": str(exc)[:300]}
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "message": (proc.stderr or proc.stdout or "")[-300:],
    }


def install_provider_dependencies(
    arguments: dict[str, Any] | None = None,
    *,
    cancel: threading.Event | None = None,
    **_kwargs: Any,
) -> dict[str, Any]:
    """Install only the provider's declared pinned dependencies in its private site."""
    args = arguments or {}
    provider_id = _validate_provider_id(str(args.get("provider_id") or "").strip())
    deps = tuple(str(x).strip() for x in (args.get("dependencies") or ()) if str(x).strip())
    if not deps:
        raise AIToolError("invalid_dependencies", "必须提供带版本约束的第三方依赖列表。")
    _validate_dependencies(deps)
    site = _dependency_site(provider_id)
    result = run_process(
        _install_worker,
        {"site": str(site), "dependencies": list(deps)},
        timeout=INSTALL_BUDGET_SECONDS,
        cancel=cancel,
    )
    if not isinstance(result, dict) or not result.get("ok"):
        raise AIToolError(
            "dependency_install_failed", "数据源依赖安装失败，请查看依赖声明和网络权限。"
        )
    return {
        "ok": True,
        "provider_id": provider_id,
        "dependencies": list(deps),
        "environment": str(site),
    }


def _target(provider_id: str) -> Path:
    return target_path(
        _provider_root(), provider_id, reserved=RESERVED_PROVIDER_IDS, label="provider"
    )


def _smoke_worker(target: str, provider_id: str, dependency_env: str = "") -> dict[str, Any]:
    """Load the freshly written plugin and validate its declaration."""
    if dependency_env and dependency_env not in sys.path:
        sys.path.insert(0, dependency_env)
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
        "dependencies": list(provider.dependencies),
    }


def _plugin_call(code: str) -> object | None:
    import ast

    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    for node in tree.body:
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        names = [t.id for t in node.targets if isinstance(t, ast.Name)]
        if "PROVIDER_PLUGIN" in names:
            return node.value
    return None


def _declared_dependencies(code: str) -> tuple[str, ...]:
    """Read only explicit ProviderPlugin(dependencies=(...)) literals, never imports."""
    import ast

    call = _plugin_call(code)
    if not isinstance(call, ast.Call):
        return ()
    for keyword in call.keywords:
        if keyword.arg != "dependencies" or not isinstance(keyword.value, (ast.Tuple, ast.List)):
            continue
        try:
            return tuple(str(ast.literal_eval(item)) for item in keyword.value.elts)
        except (ValueError, SyntaxError, TypeError):
            return ()
    return ()


def _module_name(message: str) -> str | None:
    match = re.search(r"No module named ['\"]([^'\"]+)", message)
    if not match:
        return None
    return match.group(1).split(".")[0].strip() or None


def _declared_for_module(code: str, module: str) -> str | None:
    def normalize(name: str) -> str:
        return name.lower().replace("_", "-")

    wanted = normalize(module)
    for dep in _declared_dependencies(code):
        base = re.split(r"[\[=<>!~ ]", dep, maxsplit=1)[0].strip()
        if base and normalize(base) == wanted:
            return dep
    return None


def write_provider_plugin(
    arguments: dict[str, Any] | None = None, **_kwargs: Any
) -> dict[str, Any]:
    """Write one provider and run its load smoke check with any installed private deps."""
    args = arguments or {}
    provider_id = str(args.get("provider_id") or "").strip()
    code = str(args.get("code") or "")
    if not code.strip():
        raise AIToolError("empty_code", "Provider 代码不能为空。")
    target = _target(provider_id)
    deps = _declared_dependencies(code)
    _validate_dependencies(deps)
    source_hash = write_plugin_file(target, code, label=" Provider ")
    site = _dependency_site(provider_id)
    smoke = run_smoke(
        _smoke_worker,
        (str(target), provider_id, str(site) if site.is_dir() else ""),
        budget_seconds=SMOKE_BUDGET_SECONDS,
    )
    return {
        "ok": True,
        "provider_id": provider_id,
        "path": str(target),
        "source_hash": source_hash,
        "dependencies": {"ok": True, "dependencies": list(deps)},
        "smoke_check": smoke,
        "message": str(smoke.get("message") or "")
        if not smoke.get("passed")
        else "Provider 已写入并完成加载检查。",
    }


def _apply_declared_environment(payload: dict[str, Any]) -> None:
    """Inject only the credentials the target provider declared in its contract."""
    from quantide.config.settings import provider_environment
    from quantide.data.datasets.discovery import discover_providers
    from quantide.data.datasets.provider_env import apply_environment

    provider_id = str(payload.get("provider_id") or "")
    provider = discover_providers(payload.get("directory")).get(provider_id)
    if provider is None:
        return
    required = tuple(getattr(provider, "env_requirements", ()) or ())
    apply_environment(provider_environment(required), allowed=required)


def _check_worker(payload: dict[str, Any]) -> dict[str, Any]:
    prepare_isolated_worker(payload)
    _apply_declared_environment(payload)
    from quantide.data.datasets.discovery import discover_providers
    from quantide.data.datasets.registry import ProviderRegistryError
    from quantide.service.provider_service import check_provider

    try:
        outcome = check_provider(
            payload["provider_id"], directory=payload["directory"], isolated=False
        )
    except ProviderRegistryError as exc:
        skipped = discover_providers(payload["directory"]).skipped
        detail = next(
            (item.detail for item in skipped if Path(item.path).stem == payload["provider_id"]),
            str(exc),
        )
        return {"__tool_error__": {"code": "provider_load_failed", "message": detail}}
    return {"exit_code": outcome.exit_code, **outcome.report.as_dict()}


def _register_worker(payload: dict[str, Any]) -> dict[str, Any]:
    prepare_isolated_worker(payload)
    _apply_declared_environment(payload)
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
    _apply_declared_environment(payload)
    from quantide.service.provider_sync import sync_provider

    plan = sync_provider(
        payload["provider_id"],
        start=payload.get("start"),
        end=payload.get("end"),
        assets=payload.get("assets") or None,
        directory=payload["directory"],
    )
    return plan.as_dict()


def _merge_field_bucket(target: dict[str, Any], bucket: dict[str, Any]) -> None:
    target["count"] += int(bucket.get("count") or 0)
    for key in ("max_abs_diff", "max_rel_diff"):
        value = bucket.get(key)
        if value is not None and (target[key] is None or value > target[key]):
            target[key] = value


def _merge_summary_fields(fields: dict[str, dict[str, Any]], items: list[dict[str, Any]]) -> None:
    for item in items:
        for name, bucket in (item.get("fields") or {}).items():
            if not isinstance(bucket, dict):
                continue
            target = fields.setdefault(
                str(name), {"count": 0, "max_abs_diff": None, "max_rel_diff": None}
            )
            _merge_field_bucket(target, bucket)


def _collect_summary_samples(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    samples: list[dict[str, Any]] = []
    for item in items:
        for sample in item.get("samples") or []:
            if len(samples) < 5 and isinstance(sample, dict):
                samples.append(dict(sample))
    return samples


def _merge_difference_summaries(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge per-dataset L2 summaries into one bounded report-level view."""
    fields: dict[str, dict[str, Any]] = {}
    _merge_summary_fields(fields, items)
    diff_count = sum(int(item.get("diff_count") or 0) for item in items)
    rows_compared = max((int(item.get("rows_compared") or 0) for item in items), default=0)
    return {
        "rows_compared": rows_compared,
        "diff_count": diff_count,
        "diff_ratio": (diff_count / rows_compared) if rows_compared else 0.0,
        "fields": fields,
        "samples": _collect_summary_samples(items),
    }


def _check_unresolved(check: dict[str, Any]) -> bool:
    status = check.get("status")
    if status not in {"PASS", "FAIL"}:
        return True
    if not check.get("required"):
        return False
    layer = check.get("layer")
    if layer in {"L1", "L3"}:
        return bool(status != "PASS")
    return False


def _has_missing_l2_evidence(l2_fail: list[dict[str, Any]]) -> bool:
    markers = ("未返回", "缺少关键 case", "交集")
    for check in l2_fail:
        message = str(check.get("message") or "")
        if any(marker in message for marker in markers):
            return True
    return False


def _minor_only_summary(report: dict[str, Any]) -> tuple[bool, dict[str, Any] | None]:
    """Return (minor_only, summary) when only minor L2 volume/amount diffs remain."""
    checks = [item for item in report.get("checks") or [] if isinstance(item, dict)]
    l2_fail = [
        check for check in checks if check.get("layer") == "L2" and check.get("status") == "FAIL"
    ]
    summaries = [
        dict((check.get("details") or {}).get("difference_summary") or {}) for check in l2_fail
    ]
    merged = _merge_difference_summaries(summaries) if summaries else None
    if not l2_fail or not all(item.get("minor_only") is True for item in summaries):
        return False, merged
    unresolved = any(_check_unresolved(check) for check in checks)
    minor = (
        not unresolved and not _has_missing_l2_evidence(l2_fail) and report.get("status") == "FAIL"
    )
    return minor, merged


def _diagnostic_code(diagnostics: list[dict[str, Any]]) -> str:
    for item in diagnostics:
        details = item.get("details")
        if isinstance(details, dict) and details.get("code"):
            return str(details["code"])
    return ""


def _check_summary(report: dict[str, Any]) -> dict[str, Any]:
    diagnostics = []
    warnings = []
    for check in report.get("checks") or []:
        if not isinstance(check, dict):
            continue
        item = {
            "code": check.get("check_id"),
            "message": check.get("message"),
            "dataset": check.get("dataset"),
            "details": check.get("details") or {},
        }
        if check.get("status") in {"FAIL", "INCONCLUSIVE"}:
            diagnostics.append(item)
        elif check.get("status") == "WARN":
            warnings.append(item)
    minor_only, difference_summary = _minor_only_summary(report)
    error_code = _diagnostic_code(diagnostics)
    return {
        "ok": report.get("status") == "PASS",
        "provider_id": report.get("provider_id"),
        "status": report.get("status"),
        "code": error_code,
        "message": str(diagnostics[0]["message"]) if diagnostics else "",
        "fingerprint": report.get("fingerprint"),
        "sample_version": report.get("sample_version"),
        "first_difference": report.get("first_difference"),
        "coverage": report.get("coverage") or {},
        "minor_only": minor_only,
        "difference_summary": difference_summary,
        "diagnostics": diagnostics,
        "missing_env": missing_env_names({"diagnostics": diagnostics}),
        "warnings": warnings,
        "report": report,
    }


def _wind_result(payload: dict[str, Any], cancel: threading.Event | None) -> dict[str, Any]:
    result = run_process(_check_worker, payload, timeout=WIND_BUDGET_SECONDS, cancel=cancel)
    if not isinstance(result, dict):
        raise AIToolError("worker_failed", "风洞子进程没有返回结构化结果。")
    return result


def run_provider_wind_tunnel(
    arguments: dict[str, Any] | None = None,
    *,
    cancel: threading.Event | None = None,
    **_kwargs: Any,
) -> dict[str, Any]:
    """Run L1/L2/L3, auto-installing only a missing declared dependency once."""
    args = arguments or {}
    provider_id = str(args.get("provider_id") or "").strip()
    target = _target(provider_id)
    if not target.is_file():
        raise AIToolError("provider_missing", f"Provider 文件不存在: {provider_id}.py")
    payload = {
        **_payload_base(provider_id),
        "provider_id": provider_id,
        "directory": str(target.parent),
    }
    try:
        result = _wind_result(payload, cancel)
    except AIToolError as exc:
        code_text = target.read_text(encoding="utf-8")
        missing = _module_name(str(exc))
        declared = _declared_for_module(code_text, missing) if missing else None
        if missing and not declared:
            raise AIToolError(
                "dependency_undeclared", f"该数据源依赖未声明，无法自动安装：{missing}"
            ) from exc
        if not declared:
            raise
        install_provider_dependencies(
            {"provider_id": provider_id, "dependencies": [declared]}, cancel=cancel
        )
        payload["dependency_env"] = str(_dependency_site(provider_id))
        result = _wind_result(payload, cancel)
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
        {**_payload_base(provider_id), "provider_id": provider_id, "directory": str(target.parent)},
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


def _asset_filter(args: dict[str, Any]) -> list[str] | None:
    raw = args.get("assets")
    if not isinstance(raw, (list, tuple)):
        return None
    assets = [str(item).strip() for item in raw if str(item).strip()]
    return assets or None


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
            **_payload_base(provider_id),
            "provider_id": provider_id,
            "directory": str(target.parent),
            "start": start.isoformat(),
            "end": end.isoformat(),
            "assets": _asset_filter(args),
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
            "name": "install_provider_dependencies",
            "description": (
                "在该 provider 的私有隔离环境安装带版本约束的依赖；"
                "不修改 millionaire 核心发行环境。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "provider_id": {"type": "string"},
                    "dependencies": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["provider_id", "dependencies"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_provider_plugin",
            "description": (
                "只在 provider_dir 直接子级写入合法 provider_id.py 数据源插件。"
                "插件可声明 dependencies，依赖由独立工具安装，不进入 millionaire 发行包。"
            ),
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
            "description": (
                "仅当当前指纹风洞 PASS 时注册 Provider 并记录指纹；"
                "注册后由页面询问用户是否立即接入，不要自行启用或同步。"
            ),
            "parameters": {
                "type": "object",
                "properties": {"provider_id": {"type": "string"}},
                "required": ["provider_id"],
            },
        },
    },
]

TOOL_HANDLERS: dict[str, Any] = {
    "install_provider_dependencies": install_provider_dependencies,
    "write_provider_plugin": write_provider_plugin,
    "run_provider_wind_tunnel": run_provider_wind_tunnel,
    "register_provider": register_provider,
}

_CANCELLABLE = {
    "install_provider_dependencies",
    "run_provider_wind_tunnel",
    "register_provider",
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
    "install_provider_dependencies",
    "register_provider",
    "run_provider_wind_tunnel",
    "sync_provider_sample",
    "write_provider_plugin",
]
