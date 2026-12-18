"""Strict six-tool sandbox used by the Web AI factor studio."""

from __future__ import annotations

import datetime as dt
import threading
from pathlib import Path
from typing import Any

from quantide.config.paths import (
    get_app_config_dir,
    normalize_factor_dir,
)
from quantide.config.settings import get_factor_dir
from quantide.factors.alpha import FEATURE_COLS
from quantide.factors.registry import all_factor_ids, factor_metadata
from quantide.service.ai_tool_support import (
    ARTIFACT_ID,
    AIToolError,
    execute_whitelisted,
    prepare_isolated_worker,
    run_process,
    run_smoke,
    smoke_failure,
    target_path,
    write_result,
)
from quantide.service.process_runner import run_isolated

_FACTOR_ID = ARTIFACT_ID
# Includes market loading, cold/warm perturbations and the peer comparison.
# The individual plugin worker timeout still bounds each execution.
_WIND_BUDGET = 300.0
_STUDY_BUDGET = 150.0


def _prepare_isolated_worker(payload: dict[str, Any]) -> None:
    prepare_isolated_worker(payload)


def _wind_tunnel_worker(payload: dict[str, Any]) -> dict[str, Any]:
    _prepare_isolated_worker(payload)
    from quantide.factors.plugins import _load_plugin
    from quantide.service.factor_wind_tunnel import (
        load_wind_tunnel_inputs,
        run_factor_wind_tunnel,
    )

    factor_id = str(payload["factor_id"])
    source = Path(payload["factor_dir"]) / f"{factor_id}.py"
    plugin = _load_plugin(source)
    inputs = load_wind_tunnel_inputs(
        dt.date.fromisoformat(payload["start"]),
        dt.date.fromisoformat(payload["end"]),
        interval=plugin.bar_interval,
        price_adjustment=plugin.price_adjustment,
    )
    result = run_factor_wind_tunnel(
        factor_id,
        frame=inputs.frame,
        source_daily=inputs.source_daily,
        plugin=plugin,
        interval=plugin.bar_interval,
        save=True,
    )
    return result.as_dict()


def _study_worker(payload: dict[str, Any]) -> dict[str, Any]:
    _prepare_isolated_worker(payload)
    from quantide.factors.plugins import PluginBudgetError
    from quantide.service.factor_study import run_custom_study

    try:
        study = run_custom_study(
            str(payload["factor_id"]),
            dt.date.fromisoformat(payload["start"]),
            dt.date.fromisoformat(payload["end"]),
            [int(value) for value in payload["holdings"]],
            "open",
        )
    except PluginBudgetError as exc:
        # The target factor itself hit a resource budget.  Report it as such
        # instead of letting the panel fall through to "missing factor".
        return {
            "__tool_error__": {
                "code": "resource_budget",
                "message": (f"研究窗口超出执行/数据预算，未产生统计结论（非因子代码缺陷）：{exc}"),
                "resource": exc.resource,
                "factor_id": str(payload["factor_id"]),
            }
        }
    return study.as_dict()


def _payload_base() -> dict[str, Any]:
    from quantide.config.settings import get_data_home

    return {
        "config_home": str(get_app_config_dir()),
        "data_home": get_data_home(),
        "factor_dir": normalize_factor_dir(get_factor_dir()),
    }


def _run_process(worker: Any, payload: dict[str, Any], *, timeout: float, cancel: Any) -> Any:
    # ``run_isolated`` stays a module attribute so existing callers (and tests
    # that replace it) keep working through the shared implementation.
    return run_process(
        worker,
        payload,
        timeout=timeout,
        cancel=cancel,
        budget_marker="PluginBudgetError",
        runner=run_isolated,
    )


def _coverage_window() -> tuple[dt.date, dt.date]:
    from quantide.service.research_cli import data_status

    coverage = data_status().get("coverage") or {}
    try:
        start = dt.date.fromisoformat(str(coverage["start"]))
        end = dt.date.fromisoformat(str(coverage["end"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise AIToolError("no_market_data", "当前数据源没有可用日线覆盖。") from exc
    return start, end


def inspect_market_schema(
    _arguments: dict[str, Any] | None = None, **_kwargs: Any
) -> dict[str, Any]:
    """Read active market mode, datasets, schema and coverage without mutation."""
    from quantide.service.research_cli import data_status

    try:
        status = data_status()
    except Exception as exc:
        raise AIToolError("market_schema_failed", f"读取行情 schema 失败: {exc}") from exc
    return {"ok": True, **status, "adjustment": "daily bars expose raw and hfq adjustment"}


def search_registered_factors(
    arguments: dict[str, Any] | None = None, **_kwargs: Any
) -> dict[str, Any]:
    """Search built-in and external factors by id/name/group."""
    args = arguments or {}
    query = str(args.get("query") or "").strip().lower()
    group = str(args.get("group") or "").strip()
    try:
        metadata = factor_metadata()
    except Exception as exc:
        raise AIToolError("factor_search_failed", f"因子目录读取失败: {exc}") from exc
    items = []
    for factor_id in all_factor_ids():
        definition = metadata.get(factor_id)
        if definition is None:
            continue
        haystack = f"{factor_id} {definition.display_name} {definition.group}".lower()
        if query and query not in haystack:
            continue
        if group and definition.group != group:
            continue
        items.append(
            {
                "factor_id": factor_id,
                "display_name": definition.display_name,
                "group": definition.group,
                "principle": definition.principle,
                "formula": definition.formula,
                "warmup_bars": (definition.parameters[0] if definition.parameters else ""),
            }
        )
    return {"ok": True, "query": query, "count": len(items), "factors": items[:30]}


def _factor_root() -> Path:
    root = Path(normalize_factor_dir(get_factor_dir())).resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def _target_path(factor_id: str) -> Path:
    return target_path(_factor_root(), factor_id, reserved=frozenset(FEATURE_COLS), label="factor")


_SMOKE_ASSETS = ("000001.SZ", "600000.SH")
_SMOKE_DAYS = 30

_smoke_failure = smoke_failure


def _smoke_panel(columns: tuple[str, ...]) -> Any:
    """Build a tiny deterministic 2-asset x 30-day panel for a smoke run."""
    import datetime as dt

    import polars as pl

    rows: list[dict[str, Any]] = []
    for asset_index, asset in enumerate(_SMOKE_ASSETS):
        price = 10.0 + asset_index
        for offset in range(_SMOKE_DAYS):
            day = dt.date(2024, 1, 1) + dt.timedelta(days=offset)
            price *= 1.004 if offset % 3 else 0.997
            row: dict[str, Any] = {
                "date": day,
                "dt": dt.datetime.combine(day, dt.time()),
                "asset": asset,
                "open": price * 0.998,
                "high": price * 1.01,
                "low": price * 0.99,
                "close": price,
                "volume": 1_000_000.0 + offset,
                "amount": price * (1_000_000.0 + offset),
                "adjust": 1.0,
            }
            for column in columns:
                row.setdefault(column, 1.0 + (offset % 5) * 0.1)
            rows.append(row)
    return pl.DataFrame(rows)


def _smoke_warmup_leaks(frame: Any, factor_id: str, warmup: int) -> bool:
    """Return True when any asset has a non-null value inside its warmup window."""
    if warmup <= 0:
        return False
    import polars as pl

    warm = frame.filter(pl.int_range(0, pl.len()).over("asset") < warmup)
    return bool(warm[factor_id].is_not_null().any())


def _smoke_cross_asset_leaks(plugin: Any, frame: Any) -> bool:
    """Recompute each asset alone; a time-series factor must not change."""
    import polars as pl

    from quantide.factors.plugins import compute_plugin

    panel = _smoke_panel(plugin.required_columns)
    date_col = "date" if plugin.bar_interval == "1d" else "dt"
    keys = ["asset", date_col]
    for asset in _SMOKE_ASSETS:
        single = compute_plugin(panel.filter(pl.col("asset") == asset), plugin).sort(date_col)
        merged = (
            frame.filter(pl.col("asset") == asset)
            .sort(date_col)
            .join(single, on=keys, how="left", suffix="_single")
        )
        if merged.height != single.height:
            return True
        aligned = pl.col(plugin.factor_id)
        isolated = pl.col(f"{plugin.factor_id}_single")
        same = (aligned == isolated).fill_null(False) | (aligned.is_null() & isolated.is_null())
        if merged.filter(~same).height:
            return True
    return False


_SMOKE_BUDGET_SECONDS = 10.0


def _smoke_worker(target: str, factor_id: str) -> dict[str, Any]:
    """Run the smoke pre-check inside a disposable child process.

    User/AI plugin code is executed here only, never in the Web or agent
    process, so a hang, ``sys.exit()`` or runaway allocation cannot take the
    service down (cancellation and OS-level termination report it instead).
    """
    try:
        return _smoke_execute(Path(target), factor_id)
    except BaseException as exc:
        return _smoke_failure("plugin_error", f"{type(exc).__name__}: {exc}")


def _smoke_execute(target: Path, factor_id: str) -> dict[str, Any]:
    from quantide.factors.plugins import _load_plugin, compute_plugin

    try:
        plugin = _load_plugin(target)
    except Exception as exc:
        return _smoke_failure(
            str(getattr(exc, "reason", "load_error")), str(getattr(exc, "detail", exc))
        )
    if plugin.factor_id != factor_id:
        return _smoke_failure(
            "metadata", f"FACTOR_PLUGIN.factor_id 必须是 {factor_id}，实际为 {plugin.factor_id}"
        )
    if not isinstance(plugin.required_columns, tuple):
        return _smoke_failure(
            "required_columns",
            'required_columns 必须是字符串 tuple（如 ("close", "volume")），不能是 list',
        )
    try:
        frame = compute_plugin(_smoke_panel(plugin.required_columns), plugin)
    except Exception as exc:
        stage = "nan_inf" if "NaN" in str(exc) or "Inf" in str(exc) else "compute"
        return _smoke_failure(stage, str(exc))
    if plugin.scope == "time_series" and _smoke_cross_asset_leaks(plugin, frame):
        return _smoke_failure(
            "cross_section",
            'time_series 因子结果随其他证券变化，疑似缺少 .over("asset") 分组计算',
        )
    if _smoke_warmup_leaks(frame, factor_id, int(plugin.warmup_bars)):
        return _smoke_failure(
            "warmup",
            f"warmup_bars={plugin.warmup_bars}：每个 asset 的前 {plugin.warmup_bars} 行必须为 null",
        )
    return {"passed": True}


def _smoke_check(target: Path, factor_id: str) -> dict[str, Any]:
    """Pre-check a freshly written plugin in an isolated, budgeted subprocess."""
    return run_smoke(_smoke_worker, (str(target), factor_id), budget_seconds=_SMOKE_BUDGET_SECONDS)


def write_factor_plugin(arguments: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
    """Atomically write one validated single-file factor inside ``factor_dir``."""
    args = arguments or {}
    factor_id = str(args.get("factor_id") or "").strip()
    code = str(args.get("code") or "")
    if not code.strip():
        raise AIToolError("empty_code", "因子代码不能为空。")
    target = _target_path(factor_id)
    return write_result(
        id_argument="factor_id",
        artifact_id=factor_id,
        target=target,
        code=code,
        smoke_check=lambda: _smoke_check(target, factor_id),
        label="因子",
    )


def _wind_payload(factor_id: str, arguments: dict[str, Any]) -> dict[str, Any]:
    start, end = _coverage_window()
    cutoff = str(arguments.get("cutoff") or "").strip()
    if cutoff:
        try:
            end = min(end, dt.date.fromisoformat(cutoff))
        except ValueError as exc:
            raise AIToolError("invalid_cutoff", "cutoff 必须是 YYYY-MM-DD。") from exc
    return {
        **_payload_base(),
        "factor_id": factor_id,
        "start": start.isoformat(),
        "end": end.isoformat(),
    }


def _wind_summary(result: dict[str, Any], factor_id: str) -> dict[str, Any]:
    report = result.get("report") or {}
    diagnostics = []
    budget_checks: list[str] = []
    failing_checks: list[str] = []
    for check in report.get("checks") or []:
        if not isinstance(check, dict):
            continue
        status = check.get("status")
        if status not in {"FAIL", "INCONCLUSIVE"}:
            continue
        details = check.get("details") or {}
        limited = details.get("category") == "resource_budget"
        check_id = str(check.get("check_id") or "")
        if limited:
            budget_checks.append(check_id)
        else:
            failing_checks.append(check_id)
        diagnostics.append(
            {
                "code": check_id,
                "message": check.get("message"),
                "first_difference": check.get("first_difference"),
                "details": details,
            }
        )
    # Only a report whose *every* unresolved check is a budget shortfall is a
    # pure budget problem.  A real FAIL next to one budget check must still be
    # repaired, otherwise the budget note hides a genuine defect.
    budget_limited = bool(budget_checks) and not failing_checks
    return {
        "ok": result.get("status") == "PASS",
        "factor_id": factor_id,
        "status": result.get("status"),
        "first_difference": report.get("first_difference"),
        "diagnostics": diagnostics,
        "budget_limited": budget_limited,
        "budget_checks": budget_checks,
        "failing_checks": failing_checks,
        "orthogonality": result.get("orthogonality") or {},
        "report": report,
    }


def run_factor_wind_tunnel(
    arguments: dict[str, Any] | None = None,
    *,
    cancel: threading.Event | None = None,
    **_kwargs: Any,
) -> dict[str, Any]:
    """Run the deterministic wind tunnel in an isolated subprocess."""
    args = arguments or {}
    factor_id = str(args.get("factor_id") or "").strip()
    target = _target_path(factor_id)
    if not target.is_file():
        raise AIToolError("factor_missing", f"因子文件不存在: {factor_id}.py")
    result = _run_process(
        _wind_tunnel_worker,
        _wind_payload(factor_id, args),
        timeout=_WIND_BUDGET,
        cancel=cancel,
    )
    if not isinstance(result, dict):
        raise AIToolError("worker_failed", "风洞子进程没有返回结构化结果。")
    return _wind_summary(result, factor_id)


def _require_pass(factor_id: str) -> None:
    from quantide.service.factor_audit import factor_wind_tunnel_badge

    badge = factor_wind_tunnel_badge(factor_id)
    if badge.badge_status != "PASS":
        raise AIToolError(
            "wind_tunnel_not_passed",
            f"因子 {factor_id} 当前风洞状态为 {badge.badge_status}，禁止生成统计结论。",
            {"badge_status": badge.badge_status, "message": badge.message},
        )


def _study_summary(result: dict[str, Any]) -> dict[str, Any]:
    rows = []
    for item in result.get("results") or []:
        diagnostics = item.get("diagnostics") or {}
        rows.append(
            {
                "holding_days": item.get("holding_days"),
                "as_of_date": diagnostics.get("as_of_date"),
                "rank_ic": item.get("rank_ic"),
                "pearson_ic": item.get("pearson_ic"),
                "deciles": item.get("deciles"),
            }
        )
    return {
        "study_id": result.get("study_id"),
        "factor_id": result.get("factor_id"),
        "data_cutoff": result.get("data_cutoff"),
        "results": rows,
        "common_cohort": result.get("common_cohort"),
        "universe_filter": result.get("universe_filter"),
        "universe": _universe_digest(result.get("universe_diagnostics")),
    }


def _universe_digest(diagnostics: Any) -> dict[str, Any] | None:
    """Summarize PIT eligibility so the model sees downgrades without full members."""
    if not isinstance(diagnostics, dict):
        return None
    by_date = diagnostics.get("by_date") or {}
    warnings: set[str] = set()
    size_bases: set[str] = set()
    counts: dict[str, int] = {}
    effective = 0
    capped = False
    for entry in by_date.values():
        if not isinstance(entry, dict):
            continue
        warnings.update(str(item) for item in entry.get("warnings") or ())
        size_bases.add(str(entry.get("size_basis") or "none"))
        for key, value in (entry.get("exclusion_counts") or {}).items():
            counts[key] = counts.get(key, 0) + int(value)
        effective += int(entry.get("asset_count", len(entry.get("assets") or ())))
        capped = capped or bool(entry.get("capped"))
    return {
        "applied": diagnostics.get("applied"),
        "config": diagnostics.get("config"),
        "dates": len(by_date),
        "effective_rows": effective,
        "warnings": sorted(warnings),
        "size_bases": sorted(size_bases),
        "exclusion_counts": counts,
        "capped": capped,
    }


def run_factor_ic_study(
    arguments: dict[str, Any] | None = None,
    *,
    cancel: threading.Event | None = None,
    **_kwargs: Any,
) -> dict[str, Any]:
    """Run RankIC/decile research only after the current fingerprint is PASS."""
    args = arguments or {}
    factor_id = str(args.get("factor_id") or "").strip()
    if not _FACTOR_ID.fullmatch(factor_id):
        raise AIToolError("invalid_factor_id", "factor_id 格式非法。")
    _require_pass(factor_id)
    start, end = _coverage_window()
    lookback = str(args.get("lookback") or "1y")
    days = 1095 if lookback == "3y" else 365
    start = max(start, end - dt.timedelta(days=days))
    holdings = args.get("holdings") or [1, 3, 5]
    try:
        holdings = [int(value) for value in holdings]
    except (TypeError, ValueError) as exc:
        raise AIToolError("invalid_holdings", "holdings 必须是整数列表。") from exc
    result = _run_process(
        _study_worker,
        {
            **_payload_base(),
            "factor_id": factor_id,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "holdings": holdings,
        },
        timeout=_STUDY_BUDGET,
        cancel=cancel,
    )
    if not isinstance(result, dict):
        raise AIToolError("worker_failed", "检验子进程没有返回结构化结果。")
    return {"ok": True, **_study_summary(result)}


def _preset_source(arguments: dict[str, Any], factor_id: str) -> tuple[str, list[str], str]:
    from quantide.service.factor_presets import load_preset

    baseline_id = str(arguments.get("baseline_preset_id") or "").strip()
    if not baseline_id:
        features = [value for value in all_factor_ids() if value != factor_id][:10]
        return "", features, "LightGBM1DStrategy"
    baseline = load_preset(baseline_id)
    return baseline_id, list(baseline.features), baseline.strategy_id


def _preset_window(arguments: dict[str, Any]) -> tuple[dt.date, dt.date]:
    start, end = _coverage_window()
    start = max(start, end - dt.timedelta(days=365))
    raw_start = str(arguments.get("start") or "").strip()
    raw_end = str(arguments.get("end") or "").strip()
    if not raw_start and not raw_end:
        return start, end
    try:
        requested_start = dt.date.fromisoformat(raw_start) if raw_start else start
        requested_end = dt.date.fromisoformat(raw_end) if raw_end else end
    except ValueError as exc:
        raise AIToolError("invalid_window", "start/end 必须是 YYYY-MM-DD。") from exc
    if requested_start > requested_end:
        raise AIToolError("invalid_window", "start 不能晚于 end。")
    return max(start, requested_start), min(end, requested_end)


def _preset_ablation(
    baseline_id: str,
    strategy_id: str,
    preset_id: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    from quantide.service.research_backtest import AblationStudySpec, run_ablation

    start, end = _preset_window(arguments)
    spec = AblationStudySpec(
        baseline_preset_id=baseline_id,
        variant_preset_ids=(preset_id,),
        start=start,
        end=end,
        strategy_id=strategy_id,
    )
    try:
        return {"ablation": run_ablation(spec)}
    except Exception as exc:
        return {"ablation": None, "ablation_error": str(exc)}


def save_preset_and_run_ablation(
    arguments: dict[str, Any] | None = None, **_kwargs: Any
) -> dict[str, Any]:
    """Save a preset containing the new factor and optionally run an ablation."""
    from quantide.service.factor_presets import save_preset

    args = arguments or {}
    factor_id = str(args.get("add_factor_id") or args.get("factor_id") or "").strip()
    if not _FACTOR_ID.fullmatch(factor_id):
        raise AIToolError("invalid_factor_id", "add_factor_id 格式非法。")
    _require_pass(factor_id)
    baseline_id, features, strategy_id = _preset_source(args, factor_id)
    if factor_id not in features:
        features.append(factor_id)
    preset = save_preset(
        str(args.get("preset_id") or f"ai_{factor_id}")[:64],
        str(args.get("name") or f"AI 因子 {factor_id}"),
        features,
        strategy_id=strategy_id,
        label_kind=str(args.get("label_kind") or "raw_return"),
    )
    payload: dict[str, Any] = {"ok": True, "preset": preset.as_dict(), "ablation": None}
    if baseline_id:
        payload.update(_preset_ablation(baseline_id, strategy_id, preset.preset_id, args))
        if payload.get("ablation_error"):
            payload["ok"] = False
            payload["code"] = "ablation_failed"
            payload["message"] = f"消融回测失败：{payload['ablation_error']}"
    return payload


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "inspect_market_schema",
            "description": "读取当前行情模式、数据集字段、覆盖区间与复权约定。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_registered_factors",
            "description": "检索已注册内置与外部因子的 ID、分组、原理与公式摘要。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "group": {"type": ["string", "null"]},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_factor_plugin",
            "description": "只在 factor_dir 直接子级写入合法 factor_id.py 因子插件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "factor_id": {"type": "string"},
                    "code": {"type": "string"},
                },
                "required": ["factor_id", "code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_factor_wind_tunnel",
            "description": "在受控子进程运行风洞与正交性检查，返回 PASS/FAIL/INCONCLUSIVE。",
            "parameters": {
                "type": "object",
                "properties": {
                    "factor_id": {"type": "string"},
                    "cutoff": {"type": ["string", "null"]},
                },
                "required": ["factor_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_factor_ic_study",
            "description": "仅对当前指纹 PASS 的因子运行 RankIC、ICIR 与十分位收益检验。",
            "parameters": {
                "type": "object",
                "properties": {
                    "factor_id": {"type": "string"},
                    "lookback": {"type": "string", "enum": ["1y", "3y"]},
                    "holdings": {"type": "array", "items": {"type": "integer"}},
                },
                "required": ["factor_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_preset_and_run_ablation",
            "description": "保存包含新因子的 FactorPreset，并按需运行固定条件消融回测。",
            "parameters": {
                "type": "object",
                "properties": {
                    "preset_id": {"type": "string"},
                    "name": {"type": "string"},
                    "baseline_preset_id": {"type": ["string", "null"]},
                    "add_factor_id": {"type": "string"},
                    "label_kind": {
                        "type": "string",
                        "enum": ["raw_return", "excess_mean", "cs_rank"],
                    },
                    "start": {"type": ["string", "null"]},
                    "end": {"type": ["string", "null"]},
                },
                "required": ["preset_id", "name", "add_factor_id"],
            },
        },
    },
]

#: Tools that accept a cancellation event.
_CANCELLABLE_TOOLS = frozenset({"run_factor_wind_tunnel", "run_factor_ic_study"})

TOOL_HANDLERS: dict[str, Any] = {
    "inspect_market_schema": inspect_market_schema,
    "search_registered_factors": search_registered_factors,
    "write_factor_plugin": write_factor_plugin,
    "run_factor_wind_tunnel": run_factor_wind_tunnel,
    "run_factor_ic_study": run_factor_ic_study,
    "save_preset_and_run_ablation": save_preset_and_run_ablation,
}


def execute_tool(
    name: str,
    arguments: dict[str, Any],
    *,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    """Execute one whitelisted tool or return a structured refusal."""
    return execute_whitelisted(TOOL_HANDLERS, _CANCELLABLE_TOOLS, name, arguments, cancel=cancel)


__all__ = [
    "AIToolError",
    "TOOL_HANDLERS",
    "TOOL_SCHEMAS",
    "execute_tool",
    "inspect_market_schema",
    "run_factor_ic_study",
    "run_factor_wind_tunnel",
    "save_preset_and_run_ablation",
    "search_registered_factors",
    "write_factor_plugin",
]
