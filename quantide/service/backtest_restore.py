"""Restore helpers for persisted backtest run metadata."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from quantide.core.intervals import normalize_interval

if TYPE_CHECKING:
    from quantide.core.strategy import Strategy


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


__all__ = ["persisted_backtest_interval"]
