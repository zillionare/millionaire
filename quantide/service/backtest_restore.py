"""Restore helpers for persisted backtest run metadata."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

from quantide.config.paths import get_backtest_log_path
from quantide.core.intervals import normalize_interval

if TYPE_CHECKING:
    from quantide.core.strategy import Strategy
    from quantide.service.runtime_models import BacktestRun


def portfolio_info_config(portfolio_info: str) -> dict[str, Any] | None:
    """Extract persisted ``config`` JSON from a portfolio's ``info`` metadata."""
    if not portfolio_info or not isinstance(portfolio_info, str):
        return None
    try:
        payload = json.loads(portfolio_info)
    except (TypeError, ValueError):
        return None
    raw = payload.get("config") if isinstance(payload, dict) else None
    return dict(raw) if isinstance(raw, dict) else None


def close_variant_time(plan: Any) -> str:
    """Format a close-mode plan's resolved decision instant (D-47).

    ``auction_close`` and ``close`` now resolve to the same plan, whose
    ``decision_time`` already accounts for the ``n``-minute lead, so no separate
    settings read is needed.
    """
    hour, minute = plan.decision_time
    return f"{int(hour):02d}:{int(minute):02d}"


def _restore_legacy_config(
    strategy_name: str,
    portfolio_info: str,
    loader: Any,
) -> tuple[dict[str, Any], bool, str, type[Strategy] | None, int]:
    from quantide.service.backtest_options import resolve_trusted_execution

    strategy_cls = loader.load_from_cache().get(strategy_name)
    info_cfg = portfolio_info_config(portfolio_info)
    config = (
        info_cfg
        if info_cfg is not None
        else (dict(getattr(strategy_cls, "PARAMS", {})) if strategy_cls else {})
    )
    plan = resolve_trusted_execution(config, strategy_cls)
    cheat = plan.mode == "cheat_on_close"
    cheat_tm = close_variant_time(plan) if cheat else ""
    return config, cheat, cheat_tm, strategy_cls, plan.lead_minutes if cheat else 0


def _load_strategy_class(strategy_name: str, loader: Any) -> type[Strategy] | None:
    try:
        loaded = loader.load_from_cache()
        cls = loaded.get(strategy_name) if isinstance(loaded, dict) else None
        return cast("type[Strategy] | None", cls)
    except Exception:
        return None


def _restored_cheat_fields(
    spec: dict[str, Any],
    config: dict[str, Any],
    strategy_cls: type[Strategy] | None,
) -> tuple[bool, str, int]:
    from quantide.service.backtest_options import resolve_trusted_execution

    persisted_lead = spec.get("cheat_on_close_lead_minutes")
    exec_config = dict(config)
    if (
        "cheat_on_close_lead_minutes" not in exec_config
        and persisted_lead is not None
        and int(persisted_lead) > 0
    ):
        exec_config["cheat_on_close_lead_minutes"] = int(persisted_lead)
    plan = resolve_trusted_execution(exec_config, strategy_cls)
    persisted_cheat = spec.get("cheat_on_close")
    if persisted_cheat is False:
        return False, "", 0
    if persisted_cheat is not True and plan.mode != "cheat_on_close":
        return False, "", 0
    persisted_time = str(spec.get("cheat_on_close_time") or "").strip()
    cheat_tm = persisted_time or close_variant_time(plan)
    if persisted_lead is not None and int(persisted_lead) > 0:
        lead = int(persisted_lead)
    elif "cheat_on_close_lead_minutes" in config and plan.mode == "cheat_on_close":
        lead = plan.lead_minutes
    elif persisted_time:
        # N-10: historical specs stored HH:MM without lead_minutes; keep HH:MM intact.
        lead = 0
    else:
        lead = plan.lead_minutes if plan.mode == "cheat_on_close" else 0
    return True, cheat_tm, lead


def restored_backtest_config(
    spec: dict[str, Any] | None,
    strategy_name: str,
    *,
    portfolio_info: str = "",
    loader: Any | None = None,
) -> tuple[dict[str, Any], bool, str, type[Strategy] | None, int]:
    """Restore persisted config and execution flags for ``_resolve_backtest_run`` (N-3, N-10)."""
    from quantide.service.discovery import strategy_loader

    effective_loader = loader or strategy_loader
    if spec is None:
        return _restore_legacy_config(
            strategy_name,
            portfolio_info,
            effective_loader,
        )
    config = dict(spec.get("config") or {})
    strategy_cls = _load_strategy_class(strategy_name, effective_loader)
    cheat, cheat_tm, cheat_lead = _restored_cheat_fields(spec, config, strategy_cls)
    return config, cheat, cheat_tm, strategy_cls, cheat_lead


def persisted_backtest_interval(
    strategy_name: str, spec: dict[str, Any] | None, strategy_cls: type[Strategy] | None
) -> str:
    """Validate period declarations before restoring a saved backtest."""
    if spec is not None:
        if "interval" not in spec or not str(spec.get("interval") or "").strip():
            raise RuntimeError("无法验证持久化策略周期：记录缺少 interval")
        resolved_interval = normalize_interval(spec["interval"])
    elif strategy_cls is not None:
        try:
            from quantide.service.runner import BacktestRunner

            resolved_interval = BacktestRunner.strategy_interval(strategy_cls)
        except Exception as exc:
            raise RuntimeError(f"无法验证策略 {strategy_name!r} 的周期声明") from exc
    else:
        raise RuntimeError(f"无法验证策略 {strategy_name!r} 的周期声明")
    if resolved_interval not in {"1d", "30m", "1M"}:
        raise RuntimeError(f"无法验证持久化策略周期: {resolved_interval!r}")
    return resolved_interval


def backtest_execution(config: dict[str, Any], strategy_name: str) -> tuple[bool, str, int]:
    """Resolve the cheat-on-close metadata for a new backtest run (D-47).

    Returns ``(cheat, decision_time, lead_minutes)`` so the persisted record
    carries both ``n`` and the instant it resolved to.
    """
    from quantide.service.backtest_options import resolve_trusted_execution
    from quantide.service.discovery import strategy_loader

    strategy_cls = None
    try:
        strategy_cls = strategy_loader.load_from_cache().get(strategy_name)
    except Exception:
        strategy_cls = None
    plan = resolve_trusted_execution(config, strategy_cls)
    if plan.mode != "cheat_on_close":
        return False, "", 0
    return True, f"{plan.decision_time[0]:02d}:{plan.decision_time[1]:02d}", plan.lead_minutes


def new_backtest_run(
    portfolio_id: str,
    strategy_name: str,
    config: dict[str, Any],
    interval: str,
    start_date: str,
    end_date: str,
    initial_cash: float,
    *,
    save_logs: bool,
    benchmark: str,
    preset_id: str,
) -> BacktestRun:
    """Build the persisted identity of a freshly submitted backtest."""
    from quantide.service.benchmarks import normalize_benchmark
    from quantide.service.runtime_models import BacktestRun

    cheat, cheat_tm, cheat_lead = backtest_execution(config, strategy_name)
    return BacktestRun(
        runtime_id=f"backtest:{portfolio_id}",
        portfolio_id=portfolio_id,
        strategy_name=strategy_name,
        config=config,
        interval=interval,
        start_date=start_date,
        end_date=end_date,
        initial_cash=initial_cash,
        status="running",
        save_logs=save_logs,
        log_path=str(get_backtest_log_path(portfolio_id)),
        cheat_on_close=cheat,
        cheat_on_close_time=cheat_tm,
        cheat_on_close_lead_minutes=cheat_lead,
        benchmark=normalize_benchmark(benchmark),
        preset_id=str(preset_id or ""),
    )


__all__ = [
    "backtest_execution",
    "close_variant_time",
    "new_backtest_run",
    "persisted_backtest_interval",
    "portfolio_info_config",
    "restored_backtest_config",
]
