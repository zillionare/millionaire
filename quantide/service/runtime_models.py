"""Strategy and backtest runtime state models."""

from __future__ import annotations

import datetime
import threading
from dataclasses import dataclass, field
from typing import Any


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
    return {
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
