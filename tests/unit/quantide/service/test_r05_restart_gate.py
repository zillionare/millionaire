"""R-05: a paper runtime that starts or resumes must still hold a current PASS.

``deploy_to_paper`` gated, but a manual start (``start_strategy_runtime``) and
the restart-resume path (``_start_from_spec``) launched a persisted spec without
re-verifying, so a strategy edited after it passed could run into simulation.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from quantide.core.enums import BrokerKind
from quantide.service.strategy_runtime import StrategyRuntimeManager
from quantide.service.strategy_wind_tunnel import SimulationGateError


def _manager(monkeypatch) -> StrategyRuntimeManager:
    import quantide.service.strategy_runtime as runtime_module

    manager = StrategyRuntimeManager.__new__(StrategyRuntimeManager)
    manager._lock = threading.RLock()
    manager._strategy_runtimes = {}
    manager._runtime_specs = {}
    manager._blocked_strategies = {}
    manager._blocked_accounts = {}
    manager._risk_events = []
    manager._save_specs = lambda: None
    runner = MagicMock()
    runner.return_value = SimpleNamespace(
        readiness={}, symbols=["000001.SZ"], strategy_name="Demo", interval="1d"
    )
    manager._build_strategy = runner
    return manager


def _backtest_run():
    from quantide.service.runtime_models import BacktestRun

    return BacktestRun(
        runtime_id="backtest:bt1",
        portfolio_id="bt1",
        strategy_name="Demo",
        config={"fill_mode": "next_open"},
        interval="1d",
        start_date="2024-01-02",
        end_date="2024-03-29",
        initial_cash=1_000_000.0,
        status="finished",
    )


def test_restart_gate_refuses_when_the_pass_is_gone(monkeypatch) -> None:
    manager = _manager(monkeypatch)
    monkeypatch.setattr(manager, "get_backtest_run_or_resolve", lambda pid: _backtest_run())

    def _refuse(run, config):
        raise SimulationGateError("当前风洞状态为 STALE")

    monkeypatch.setattr(manager, "_require_simulation_gate", _refuse)

    with pytest.raises(SimulationGateError, match="STALE"):
        manager._require_restart_gate("paper", "bt1", {"fill_mode": "next_open"})
    # A refusal records a risk event so the operator sees why it did not start.
    assert any("门禁" in event.get("title", "") for event in manager._risk_events)


def test_restart_gate_passes_when_the_pass_is_current(monkeypatch) -> None:
    manager = _manager(monkeypatch)
    monkeypatch.setattr(manager, "get_backtest_run_or_resolve", lambda pid: _backtest_run())
    monkeypatch.setattr(manager, "_require_simulation_gate", lambda run, config: None)

    manager._require_restart_gate("paper", "bt1", {"fill_mode": "next_open"})
    assert manager._risk_events == []


def test_restart_gate_ignores_live_and_missing_source(monkeypatch) -> None:
    manager = _manager(monkeypatch)
    monkeypatch.setattr(manager, "_require_simulation_gate", MagicMock())

    # Live is gated earlier by require_live_trading (CE refuses it), not here.
    manager._require_restart_gate("live", "bt1", {})
    # No source backtest means nothing to re-gate (a brand-new manual runtime).
    manager._require_restart_gate("paper", "", {})
    manager._require_simulation_gate.assert_not_called()


def test_restart_gate_refuses_when_the_source_backtest_is_missing(monkeypatch) -> None:
    manager = _manager(monkeypatch)
    monkeypatch.setattr(manager, "get_backtest_run_or_resolve", lambda pid: None)
    with pytest.raises(SimulationGateError, match="找不到源回测"):
        manager._require_restart_gate("paper", "ghost", {})


def test_start_from_spec_regates_paper_before_launching(monkeypatch) -> None:
    """A resumed paper spec is re-gated before the launcher runs (R-05)."""
    import quantide.service.runtime_state as runtime_state

    manager = _manager(monkeypatch)
    manager._market_data = SimpleNamespace()
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        manager,
        "_require_restart_gate",
        lambda mode, source, config: calls.append((mode, source)),
    )
    # Stop the real launcher right after the gate by failing interval validation.
    monkeypatch.setattr(
        runtime_state,
        "_resolve_runtime_account",
        lambda self, spec: ("sim", "p1", SimpleNamespace(kind=BrokerKind.SIMULATION)),
    )
    monkeypatch.setattr(runtime_state, "_restore_paper_fees", lambda kind, broker, spec: None)
    monkeypatch.setattr(
        "quantide.service.strategy_runtime._validate_runtime_start",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("stop-after-gate")),
    )

    spec = {
        "runtime_id": "paper:p1:demo",
        "mode": "paper",
        "strategy_name": "Demo",
        "portfolio_id": "p1",
        "source_backtest_portfolio_id": "bt1",
        "account_kind": "sim",
        "interval": "1d",
        "config": {},
        "principal": 1.0,
        "strategy_id": "demo",
    }
    with pytest.raises(RuntimeError, match="stop-after-gate"):
        manager._start_from_spec(spec)

    # The gate ran with the paper mode and the source backtest, before the launch.
    assert calls == [("paper", "bt1")]
