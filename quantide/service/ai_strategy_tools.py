"""Strict three-tool sandbox for the strategy AI workshop.

The tools follow 003 interfaces §7: write one strategy file into
``strategy_dir``, run the S1–S5 strategy wind tunnel and run a backtest that
still reports the badge when the verdict is not PASS.  Every tool that executes
strategy code runs in a disposable child process, and none of them offers a
shell, arbitrary path access or an arbitrary URL fetch.
"""

from __future__ import annotations

import datetime as dt
import tempfile
import threading
from pathlib import Path
from typing import Any

from quantide.config.paths import get_app_config_dir
from quantide.config.settings import get_strategy_dir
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

WIND_BUDGET_SECONDS = 180.0
BACKTEST_BUDGET_SECONDS = 180.0
SMOKE_BUDGET_SECONDS = 10.0

#: Built-in strategy ids (class names) the workshop must never overwrite.
RESERVED_STRATEGY_IDS = frozenset(
    {
        "LightGBM1DStrategy",
        "LightGBM30mStrategy",
        "LightGBM1MStrategy",
        "MonthlyMAStrategy",
        "DualMAStrategy",
        "Rule30mStrategy",
        "RuleRotationStrategy",
    }
)


def _payload_base() -> dict[str, Any]:
    from quantide.config.settings import get_data_home

    return {"config_home": str(get_app_config_dir()), "data_home": get_data_home()}


def _strategy_root() -> Path:
    from quantide.config.output_paths import external_runtime_path

    return artifact_root(external_runtime_path(get_strategy_dir()))


def _target(strategy_id: str) -> Path:
    # Class names are legal file stems too, but the tool contract takes the
    # snake_case ``strategy_id``; ``ARTIFACT_ID`` enforces that shape.
    return target_path(
        _strategy_root(), strategy_id, reserved=RESERVED_STRATEGY_IDS, label="strategy"
    )


def _smoke_worker(target: str, strategy_id: str) -> dict[str, Any]:
    """Import the written file and run S1's declaration contract on it."""
    try:
        from quantide.service.strategy_sources import load_strategy_source

        strategy_class = load_strategy_source(Path(target), strategy_id)
    except Exception as exc:
        return smoke_failure(
            str(getattr(exc, "reason", "load_error")), str(getattr(exc, "detail", exc))
        )
    from quantide.service.strategy_wind_tunnel import check_declaration, declaration_from_class

    declaration = declaration_from_class(strategy_class)
    check = check_declaration(declaration)
    if check.status.value != "PASS":
        return smoke_failure("contract", check.message)
    return {
        "passed": True,
        "strategy_id": strategy_id,
        "class_name": strategy_class.__name__,
        "bar_interval": declaration.bar_interval,
    }


def load_strategy_source(path: Path, strategy_id: str) -> type:
    """Import one strategy file from ``strategy_dir`` and return its class."""
    from quantide.service.strategy_sources import load_strategy_source as load

    return load(path, strategy_id)


def write_strategy_plugin(
    arguments: dict[str, Any] | None = None, **_kwargs: Any
) -> dict[str, Any]:
    """Atomically write one strategy file inside ``strategy_dir``."""
    args = arguments or {}
    strategy_id = str(args.get("strategy_id") or "").strip()
    code = str(args.get("code") or "")
    if not code.strip():
        raise AIToolError("empty_code", "策略代码不能为空。")
    target = _target(strategy_id)
    return write_result(
        id_argument="strategy_id",
        artifact_id=strategy_id,
        target=target,
        code=code,
        smoke_check=lambda: run_smoke(
            _smoke_worker, (str(target), strategy_id), budget_seconds=SMOKE_BUDGET_SECONDS
        ),
        label="策略",
    )


def _payload_window(payload: dict[str, Any]) -> tuple[dt.date | None, dt.date | None]:
    """Read the optional evaluation window carried by a worker payload."""
    start = dt.date.fromisoformat(payload["start"]) if payload.get("start") else None
    end = dt.date.fromisoformat(payload["end"]) if payload.get("end") else None
    return start, end


def _sample_report(
    strategy_class: type,
    strategy_id: str,
    payload: dict[str, Any],
    preset_id: str | None,
) -> tuple[Any, Any]:
    """Evaluate S1–S5 on the offline sample market for one loaded strategy."""
    from quantide.service import strategy_gate, strategy_wind_tunnel
    from quantide.service.factor_presets import resolve_preset_selection

    preset = resolve_preset_selection(preset_id) if preset_id else None
    config = strategy_gate.config_for_run(strategy_id, strategy_class, preset)
    start, end = _payload_window(payload)
    inputs, scope = strategy_wind_tunnel.real_engine_inputs(
        strategy_class, config=config, start=start, end=end, preset_id=preset_id
    )
    report = strategy_wind_tunnel.evaluate_strategy(
        declaration=strategy_gate.declaration_for_config(strategy_class, config),
        inputs=inputs,
        scope=scope,
    )
    return report, scope


def _wind_worker(payload: dict[str, Any]) -> dict[str, Any]:
    prepare_isolated_worker(payload)
    from quantide.service.strategy_gate import PRODUCTION_DATA_GAP
    from quantide.service.strategy_reports import record_report
    from quantide.service.strategy_wind_tunnel import badge_label

    strategy_class = load_strategy_source(Path(payload["path"]), payload["strategy_id"])
    try:
        report, _scope = _sample_report(
            strategy_class, payload["strategy_id"], payload, payload.get("preset_id") or None
        )
    except ValueError as exc:
        return {"__tool_error__": {"code": "preset_invalid", "message": str(exc)}}
    except Exception as exc:
        return {
            "__tool_error__": {
                "code": "engine_unavailable",
                "message": f"离线市场不可用：{type(exc).__name__}: {exc}",
            }
        }
    record_report(report)
    return {
        **report.as_dict(),
        "badge": badge_label(report.status),
        "evidence": "offline_sample",
        "paper_eligible": False,
        "paper_gate": PRODUCTION_DATA_GAP,
    }


def _sample_market_backtest(strategy_class: type, strategy_id: str, scope: Any) -> dict[str, Any]:
    """Run one backtest against the committed sample market, offline."""
    from quantide.service.research_cli import backtest_run_payload
    from quantide.service.strategy_engine import build_bundle, market_for
    from quantide.service.strategy_gate import config_for_run
    from quantide.service.strategy_market import coverage_bypassed, offline_market

    config = config_for_run(strategy_id, strategy_class)
    bundle = build_bundle(
        strategy_class, config=config, start=scope.start.isoformat(), end=scope.end.isoformat()
    )
    scratch = Path(tempfile.mkdtemp(prefix="quantide-workbench-backtest-"))
    try:
        market = market_for(bundle.request, scratch)
        with coverage_bypassed(), offline_market(*market, scratch):
            return backtest_run_payload(
                strategy_id,
                start=bundle.start,
                end=bundle.end,
                initial_cash=config["initial_cash"],
                # This run uses the committed sample market, not the user's data
                # home, so the local-coverage gate does not apply here.
                require_datasets=False,
            )
    finally:
        import shutil

        shutil.rmtree(scratch, ignore_errors=True)


def _backtest_worker(payload: dict[str, Any]) -> dict[str, Any]:
    """Run the current tunnel verdict and one backtest in the same child.

    The badge has to be the verdict for *this* strategy source and range, so it
    is recomputed here rather than read from a stored report that may belong to
    an older fingerprint.  The backtest runs against the same offline sample
    market the tunnel uses, so the workshop works with no downloaded data.
    """
    from pathlib import Path

    from quantide.service.strategy_gate import PRODUCTION_DATA_GAP
    from quantide.service.strategy_wind_tunnel import badge_label

    prepare_isolated_worker(payload)
    strategy_class = load_strategy_source(Path(payload["path"]), payload["strategy_id"])
    report, scope = _sample_report(strategy_class, payload["strategy_id"], payload, None)
    data = _sample_market_backtest(strategy_class, payload["strategy_id"], scope)
    return {
        "backtest": data,
        "start": scope.start.isoformat(),
        "end": scope.end.isoformat(),
        "badge_status": report.status.value,
        "badge": badge_label(report.status),
        "evidence": "offline_sample",
        "paper_eligible": False,
        "paper_gate": PRODUCTION_DATA_GAP,
        "fingerprint": report.fingerprint,
    }


def run_strategy_wind_tunnel(
    arguments: dict[str, Any] | None = None,
    *,
    cancel: threading.Event | None = None,
    **_kwargs: Any,
) -> dict[str, Any]:
    """Run S1–S5 for one workshop strategy inside an isolated subprocess."""
    args = arguments or {}
    strategy_id = str(args.get("strategy_id") or "").strip()
    target = _target(strategy_id)
    if not target.is_file():
        raise AIToolError("strategy_missing", f"策略文件不存在: {strategy_id}.py")
    start, end = _window(args)
    result = run_process(
        _wind_worker,
        {
            **_payload_base(),
            "strategy_id": strategy_id,
            "path": str(target),
            "preset_id": args.get("preset_id"),
            "start": start,
            "end": end,
        },
        timeout=WIND_BUDGET_SECONDS,
        cancel=cancel,
    )
    if not isinstance(result, dict):
        raise AIToolError("worker_failed", "风洞子进程没有返回结构化结果。")
    diagnostics = [
        {
            "code": check.get("check_id"),
            "message": check.get("message"),
            "first_difference": check.get("first_difference"),
            "details": check.get("details") or {},
        }
        for check in result.get("checks") or []
        if isinstance(check, dict) and check.get("status") in {"FAIL", "INCONCLUSIVE"}
    ]
    return {
        "ok": result.get("status") == "PASS",
        "strategy_id": result.get("strategy_id") or strategy_id,
        "status": result.get("status"),
        "badge": result.get("badge"),
        "fingerprint": result.get("fingerprint"),
        "first_difference": result.get("first_difference"),
        "diagnostics": diagnostics,
        "paper_eligible": result.get("paper_eligible"),
        "checks": result.get("checks") or [],
        "report": result,
    }


def run_strategy_backtest(
    arguments: dict[str, Any] | None = None,
    *,
    cancel: threading.Event | None = None,
    **_kwargs: Any,
) -> dict[str, Any]:
    """Run one backtest; a non-PASS badge is reported, never hidden."""
    args = arguments or {}
    strategy_id = str(args.get("strategy_id") or "").strip()
    target = _target(strategy_id)
    if not target.is_file():
        raise AIToolError("strategy_missing", f"策略文件不存在: {strategy_id}.py")
    start, end = _window(args)
    result = run_process(
        _backtest_worker,
        {
            **_payload_base(),
            "strategy_id": strategy_id,
            "path": str(target),
            "start": start,
            "end": end,
        },
        timeout=BACKTEST_BUDGET_SECONDS,
        cancel=cancel,
    )
    if not isinstance(result, dict):
        raise AIToolError("worker_failed", "回测子进程没有返回结构化结果。")
    return {
        "ok": True,
        "strategy_id": strategy_id,
        "start": result.get("start") or start,
        "end": result.get("end") or end,
        "badge_status": result.get("badge_status"),
        "badge": result.get("badge"),
        "paper_eligible": result.get("paper_eligible"),
        "fingerprint": result.get("fingerprint"),
        "backtest": result.get("backtest") or {},
    }


def _window(arguments: dict[str, Any]) -> tuple[str | None, str | None]:
    """Validate the optional window; ``None`` means "the sample tail".

    The default range is resolved inside the child from the strategy's own
    interval, so the tunnel and the backtest always cover the same window.
    """
    raw_start = str(arguments.get("start") or "").strip()
    raw_end = str(arguments.get("end") or "").strip()
    try:
        start = dt.date.fromisoformat(raw_start) if raw_start else None
        end = dt.date.fromisoformat(raw_end) if raw_end else None
    except ValueError as exc:
        raise AIToolError("invalid_window", "start/end 必须是 YYYY-MM-DD。") from exc
    if start is not None and end is not None and start > end:
        raise AIToolError("invalid_window", "start 不能晚于 end。")
    return (start.isoformat() if start else None, end.isoformat() if end else None)


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "write_strategy_plugin",
            "description": "只在 strategy_dir 直接子级写入合法 strategy_id.py 策略插件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "strategy_id": {"type": "string"},
                    "code": {"type": "string"},
                },
                "required": ["strategy_id", "code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_strategy_wind_tunnel",
            "description": "在受控子进程运行策略风洞 S1–S5，返回状态、徽章与首个差异。",
            "parameters": {
                "type": "object",
                "properties": {
                    "strategy_id": {"type": "string"},
                    "preset_id": {"type": ["string", "null"]},
                    "start": {"type": ["string", "null"]},
                    "end": {"type": ["string", "null"]},
                },
                "required": ["strategy_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_strategy_backtest",
            "description": "运行一次回测；非 PASS 徽章会如实标注，不阻断回测。",
            "parameters": {
                "type": "object",
                "properties": {
                    "strategy_id": {"type": "string"},
                    "start": {"type": ["string", "null"]},
                    "end": {"type": ["string", "null"]},
                },
                "required": ["strategy_id"],
            },
        },
    },
]

TOOL_HANDLERS: dict[str, Any] = {
    "write_strategy_plugin": write_strategy_plugin,
    "run_strategy_wind_tunnel": run_strategy_wind_tunnel,
    "run_strategy_backtest": run_strategy_backtest,
}

_CANCELLABLE = {"run_strategy_wind_tunnel", "run_strategy_backtest"}


def execute_tool(
    name: str,
    arguments: dict[str, Any],
    *,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    """Execute one whitelisted strategy tool or return a structured refusal."""
    return execute_whitelisted(TOOL_HANDLERS, _CANCELLABLE, name, arguments, cancel=cancel)


__all__ = [
    "RESERVED_STRATEGY_IDS",
    "TOOL_HANDLERS",
    "TOOL_SCHEMAS",
    "execute_tool",
    "load_strategy_source",
    "run_strategy_backtest",
    "run_strategy_wind_tunnel",
    "write_strategy_plugin",
]
