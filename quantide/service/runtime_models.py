"""Strategy and backtest runtime state models."""

from __future__ import annotations

import datetime
import threading
from dataclasses import dataclass, field
from typing import Any, cast

from quantide.core.strategy import BaseStrategy, RiskStrategy, Strategy


@dataclass
class StrategyRuntime:
    runtime_id: str
    mode: str
    strategy_name: str
    strategy_id: str
    portfolio_id: str
    account_kind: str
    status: str
    config: dict[str, Any]
    interval: str = "1d"
    source_backtest_portfolio_id: str = ""
    symbols: list[str] = field(default_factory=list)
    principal: float = 0.0
    started_at: datetime.datetime = field(default_factory=datetime.datetime.now)
    updated_at: datetime.datetime = field(default_factory=datetime.datetime.now)
    error: str = ""
    stop_event: threading.Event | None = None
    thread: threading.Thread | None = None
    broker: Any = None
    #: The one validated execution plan this runtime was started with.  Paper
    #: runtimes use it for strategy construction, session timing and scheduler
    #: tasks so all ends read the same contract; ``None`` keeps the public
    #: resolver path.
    execution_plan: Any = None


@dataclass
class BacktestRun:
    runtime_id: str
    portfolio_id: str
    strategy_name: str
    config: dict[str, Any]
    interval: str
    start_date: str
    end_date: str
    initial_cash: float
    status: str
    save_logs: bool = False
    log_path: str = ""
    cheat_on_close: bool = False
    cheat_on_close_time: str = ""
    cheat_on_close_lead_minutes: int = 0
    benchmark: str = ""
    created_at: datetime.datetime = field(default_factory=datetime.datetime.now)
    updated_at: datetime.datetime = field(default_factory=datetime.datetime.now)
    error: str = ""
    preset_id: str = ""


def build_backtest_spec(run: BacktestRun, feature_audit: dict[str, Any]) -> dict[str, Any]:
    """Serialize one backtest runtime into its persisted spec record."""
    from quantide.service.backtest_identity import backtest_metadata

    return {
        **backtest_metadata(run.strategy_name, run.config),
        "created_at": run.created_at.isoformat(),
        "start_date": run.start_date,
        "end_date": run.end_date,
        "save_logs": run.save_logs,
        "runtime_id": run.runtime_id,
        "mode": "backtest",
        "strategy_name": run.strategy_name,
        "strategy_id": "",
        "preset_id": run.preset_id,
        "portfolio_id": run.portfolio_id,
        "source_backtest_portfolio_id": "",
        "account_kind": "bt",
        "status": run.status,
        "config": dict(run.config or {}),
        "symbols": [],
        "principal": run.initial_cash,
        "interval": run.interval,
        "cheat_on_close": run.cheat_on_close,
        "cheat_on_close_time": run.cheat_on_close_time,
        "cheat_on_close_lead_minutes": run.cheat_on_close_lead_minutes,
        "benchmark": run.benchmark,
        "feature_audit": feature_audit,
    }


def independent_strategy(strategy_cls: type[Strategy]) -> type[BaseStrategy]:
    """Only independent strategies have the on-bar lifecycle used by a runtime."""
    if isinstance(strategy_cls, type) and issubclass(strategy_cls, RiskStrategy):
        raise ValueError("风控策略不能作为独立策略运行")
    # Discovery admits independent BaseStrategy classes and risk classes;
    # callable test/extension factories are also supported at this boundary.
    return cast(type[BaseStrategy], strategy_cls)


def runtime_block_reason(
    account_block: dict[str, Any] | None,
    block_reason: str,
    blocked_scope: str,
    strategy_block: dict[str, Any] | None,
) -> tuple[str, str]:
    """Resolve the effective block scope and reason for one runtime row."""
    if account_block is not None:
        blocked_scope = "account"
        block_reason = str(account_block.get("reason") or "")
    elif strategy_block is not None:
        blocked_scope = "strategy"
        block_reason = str(strategy_block.get("reason") or "")
    return block_reason, blocked_scope


def runtime_account_totals(portfolio_id: str, store: Any) -> tuple[float, float, float, int, int]:
    """Read one runtime row's account numbers, defaulting to zero on any gap."""
    cash = mv = total = 0.0
    positions = orders = 0
    try:
        asset = store.get_asset(portfolio_id=portfolio_id)
        if asset is not None:
            cash = float(asset.cash)
            mv = float(asset.market_value)
            total = float(asset.total)
    except Exception:
        pass
    try:
        positions = store.get_positions(portfolio_id=portfolio_id).height
    except Exception:
        positions = 0
    try:
        orders = store.get_orders(portfolio_id=portfolio_id).height
    except Exception:
        orders = 0
    return cash, mv, total, positions, orders
