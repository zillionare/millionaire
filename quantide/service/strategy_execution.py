"""Shared execution-plan resolution for strategy sessions."""

from __future__ import annotations

from typing import Any


def fill_timing(strategy_cls: type[Any], config: dict[str, Any] | None) -> str:
    """Return the resolved execution variant for a strategy session."""
    from quantide.service.backtest_options import resolve_execution

    return resolve_execution(config, strategy_cls).variant


def execution_plan(strategy_cls: type[Any], config: dict[str, Any] | None) -> Any:
    """Return the resolved execution plan shared by every trading path."""
    from quantide.service.backtest_options import resolve_execution

    return resolve_execution(config, strategy_cls)
