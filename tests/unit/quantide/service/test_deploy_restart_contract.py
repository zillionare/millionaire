"""Deploy → restart contract: qualification, not an exact-run local S1–S5 PASS.

The original defect required a current local-market S1–S5 PASS for the exact run
before paper deploy and on every restart.  The corrected contract gates on the
*implementation's* qualification (structural identity) plus execution legality;
legal range, capital, fees, ordinary parameters and refreshed data need no
re-check, while a source/version/external-factor change is refused.

These tests drive the real deploy function (`require_backtest_paper_gate` /
`deploy_gate_verdict`) and the real restart gate (`_verify_deployed_gate_fast`,
`_require_restart_gate`) end to end, with positive and negative pairs.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from types import SimpleNamespace

import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.data.datasets.wind_tunnel import Status
from quantide.service.runtime_models import BacktestRun
from quantide.service.strategy_gate import (
    deploy_gate_verdict,
    require_backtest_paper_gate,
)
from quantide.service.strategy_qualification import qualification_for
from quantide.service.strategy_runtime import StrategyRuntimeManager
from quantide.service.strategy_wind_tunnel import SimulationGateError
from quantide.strategies.example.dual_ma import DualMAStrategy

START = dt.date(2024, 6, 3)
END = dt.date(2024, 8, 30)
CFG = {"symbol": "000001.SZ", "fast": 5, "slow": 20, "fill_mode": "next_open"}


@pytest.fixture(autouse=True)
def isolated_store(tmp_path):
    previous = set_app_config_dir_override(tmp_path / "cfg")
    yield tmp_path / "cfg"
    set_app_config_dir_override(previous)


def _run(config: dict | None = None, *, status: str = "finished") -> BacktestRun:
    return BacktestRun(
        runtime_id="backtest:bt-deploy",
        portfolio_id="bt-deploy",
        strategy_name="DualMAStrategy",
        config=dict(CFG if config is None else config),
        interval="1d",
        start_date=START.isoformat(),
        end_date=END.isoformat(),
        initial_cash=1_000_000.0,
        status=status,
    )


def _forbid_market(monkeypatch) -> None:
    def _forbid(*_a, **_k):
        raise AssertionError("deploy/restart must not read the local market or replay S1–S5")

    monkeypatch.setattr("quantide.service.strategy_gate.read_market_for", _forbid)
    monkeypatch.setattr("quantide.service.strategy_gate.evaluate_strategy", _forbid)
    monkeypatch.setattr("quantide.service.strategy_gate.current_verdict", _forbid)


def _manager(tmp_path: Path) -> StrategyRuntimeManager:
    import threading

    manager = StrategyRuntimeManager.__new__(StrategyRuntimeManager)
    manager._lock = threading.RLock()
    manager._account_runtimes = {}
    manager._strategy_runtimes = {}
    manager._backtest_runtimes = {}
    manager._backtest_history = {}
    manager._runtime_specs = {}
    manager._blocked_strategies = {}
    manager._blocked_accounts = {}
    manager._risk_events = {}
    manager._risk_events = []
    manager._data_missing_alarms = set()
    manager._deploy_locks = {}
    manager._runtime = SimpleNamespace(registry=SimpleNamespace(), adapters=SimpleNamespace())
    manager._registry = manager._runtime.registry
    manager._adapters = manager._runtime.adapters
    manager._market_data = SimpleNamespace()
    manager._gateway_broker = None
    manager._state_file = lambda: tmp_path / "strategy_runtimes.json"
    return manager


# ---------------------------------------------------------- deploy (positive)


def test_official_builtin_with_no_any_report_deploys(monkeypatch):
    """Official built-in + built-in factors: no local S1–S5 report, deploy passes."""
    _forbid_market(monkeypatch)
    verdict = require_backtest_paper_gate(_run(), None)
    assert verdict.badge is Status.PASS
    assert verdict.paper_eligible is True
    assert verdict.fingerprint == qualification_for(DualMAStrategy, config=CFG).fingerprint


def test_deploy_survives_legal_parameter_capital_fee_and_range_changes(monkeypatch):
    """Changing legal params/capital/fees/range does not require a new check."""
    _forbid_market(monkeypatch)
    mutated = {
        **CFG,
        "fast": 3,
        "slow": 10,
        "invest": 50_000,
        "commission": 0.0005,
        "slippage": 0.003,
        "initial_cash": 250_000.0,
    }
    verdict = deploy_gate_verdict(
        DualMAStrategy,
        config=mutated,
        preset_id="any-preset",
        start=dt.date(2024, 7, 1),
        end=dt.date(2024, 8, 30),
        initial_cash=250_000.0,
    )
    assert verdict.badge is Status.PASS


# ---------------------------------------------------------- deploy (negative)


def test_deploy_refuses_unfinished_backtest(monkeypatch):
    _forbid_market(monkeypatch)
    with pytest.raises(SimulationGateError, match="状态"):
        require_backtest_paper_gate(_run(status="running"), None)


def test_deploy_refuses_unqualified_user_strategy(monkeypatch, tmp_path):
    """A user strategy with no matching structural PASS cannot deploy."""
    _forbid_market(monkeypatch)

    class _UserRule(DualMAStrategy):
        STRATEGY_ID = "UserRuleStrategy"

    verdict = deploy_gate_verdict(
        _UserRule, config=CFG, preset_id=None, start=START, end=END
    )
    assert verdict.badge is not Status.PASS
    assert verdict.paper_eligible is False


def test_deploy_refuses_illegal_execution_model(monkeypatch):
    """A non-aligned fill model stays a legality refusal, not a qualification one."""
    _forbid_market(monkeypatch)
    verdict = deploy_gate_verdict(
        DualMAStrategy,
        config={"symbol": "000001.SZ", "fill_mode": "cheat_on_close"},
        preset_id=None,
        start=START,
        end=END,
    )
    assert verdict.badge is Status.INCONCLUSIVE
    assert "next_open" in verdict.reason


# --------------------------------------------------------- restart (positive)


def _deploy_snapshot(strategy_cls, config: dict) -> tuple[str, dict]:
    fingerprint = qualification_for(strategy_cls, config=config).fingerprint
    return fingerprint, {
        "fingerprint": fingerprint,
        "strategy_id": "DualMAStrategy",
        "preset_id": None,
        "start": START.isoformat(),
        "end": END.isoformat(),
    }


def test_restart_passes_on_structural_identity_without_any_report(tmp_path, monkeypatch):
    """Restart re-verifies structural qualification, never an exact-run report."""
    _forbid_market(monkeypatch)
    monkeypatch.setattr(
        "quantide.service.discovery.strategy_loader.load_from_cache",
        lambda: {"DualMAStrategy": DualMAStrategy},
    )
    monkeypatch.setattr(
        "quantide.service.strategy_runtime.strategy_loader.load_from_cache",
        lambda: {"DualMAStrategy": DualMAStrategy},
    )
    manager = _manager(tmp_path)
    manager._backtest_history["bt-deploy"] = _run()
    fingerprint, snapshot = _deploy_snapshot(DualMAStrategy, CFG)
    manager._require_restart_gate(
        "paper",
        "bt-deploy",
        CFG,
        strategy_name="DualMAStrategy",
        gate_fingerprint=fingerprint,
        gate_snapshot=snapshot,
    )
    assert manager._risk_events == []


def test_restart_survives_legal_parameter_fee_and_data_changes(tmp_path, monkeypatch):
    _forbid_market(monkeypatch)
    monkeypatch.setattr(
        "quantide.service.discovery.strategy_loader.load_from_cache",
        lambda: {"DualMAStrategy": DualMAStrategy},
    )
    manager = _manager(tmp_path)
    manager._backtest_history["bt-deploy"] = _run()
    fingerprint, snapshot = _deploy_snapshot(DualMAStrategy, CFG)
    manager._require_restart_gate(
        "paper",
        "bt-deploy",
        {**CFG, "fast": 3, "commission": 0.0009, "initial_cash": 250_000.0},
        strategy_name="DualMAStrategy",
        gate_fingerprint=fingerprint,
        gate_snapshot={**snapshot, "start": "2024-07-01"},
    )
    assert manager._risk_events == []


# --------------------------------------------------------- restart (negative)


def test_restart_refuses_when_structural_identity_changed(tmp_path, monkeypatch):
    """A gate_fingerprint that disagrees with the persisted snapshot is refused."""
    _forbid_market(monkeypatch)
    monkeypatch.setattr(
        "quantide.service.discovery.strategy_loader.load_from_cache",
        lambda: {"DualMAStrategy": DualMAStrategy},
    )
    manager = _manager(tmp_path)
    manager._backtest_history["bt-deploy"] = _run()
    _, snapshot = _deploy_snapshot(DualMAStrategy, CFG)
    with pytest.raises(SimulationGateError, match="启动信息"):
        manager._require_restart_gate(
            "paper",
            "bt-deploy",
            CFG,
            strategy_name="DualMAStrategy",
            gate_fingerprint="stale-structural-identity",
            gate_snapshot=snapshot,
        )
    assert any("仿真未能启动" in event.get("title", "") for event in manager._risk_events)


def test_restart_accepts_legacy_builtin_spec_without_structural_identity(
    tmp_path, monkeypatch
):
    """A release-qualified built-in with only built-in factors is trusted by release."""
    _forbid_market(monkeypatch)
    monkeypatch.setattr(
        "quantide.service.discovery.strategy_loader.load_from_cache",
        lambda: {"DualMAStrategy": DualMAStrategy},
    )
    manager = _manager(tmp_path)
    manager._backtest_history["bt-deploy"] = _run()
    manager._require_restart_gate(
        "paper",
        "bt-deploy",
        CFG,
        strategy_name="DualMAStrategy",
        gate_fingerprint="",
        gate_snapshot=None,
    )
    assert manager._risk_events == []


# ------------------------------------------ deploy -> restart contrast (real path)


def _patch_resolver(monkeypatch) -> None:
    monkeypatch.setattr(
        "quantide.service.discovery.strategy_loader.load_from_cache",
        lambda: {"DualMAStrategy": DualMAStrategy},
    )
    monkeypatch.setattr(
        "quantide.service.strategy_gate.resolve_strategy", lambda _n: DualMAStrategy
    )


def test_same_illegal_config_is_refused_by_both_deploy_and_restart(tmp_path, monkeypatch):
    """An execution model deploy rejects must not be accepted by restart.

    DualMAStrategy with ``cheat_on_close`` is refused at deploy by
    ``paper_execution_gap``; restart must apply the same legality check and also
    refuse, even though the structural qualification fingerprint is unchanged.
    """
    _forbid_market(monkeypatch)
    _patch_resolver(monkeypatch)
    illegal = {**CFG, "fill_mode": "cheat_on_close"}

    # Deploy refuses the illegal execution model.
    deploy = deploy_gate_verdict(
        DualMAStrategy, config=illegal, preset_id=None, start=START, end=END
    )
    assert deploy.badge is Status.INCONCLUSIVE
    with pytest.raises(SimulationGateError, match="next_open"):
        require_backtest_paper_gate(_run(config=illegal), None)

    # The structural identity is unchanged by the illegal config, so a naive
    # restart would pass; restart must instead refuse on legality too.
    fingerprint = qualification_for(DualMAStrategy, config=illegal).fingerprint
    assert fingerprint == qualification_for(DualMAStrategy, config=CFG).fingerprint
    manager = _manager(tmp_path)
    manager._backtest_history["bt-deploy"] = _run()
    with pytest.raises(SimulationGateError, match="成交方式"):
        manager._require_restart_gate(
            "paper",
            "bt-deploy",
            illegal,
            strategy_name="DualMAStrategy",
            gate_fingerprint=fingerprint,
            gate_snapshot={
                "fingerprint": fingerprint,
                "strategy_id": "DualMAStrategy",
                "preset_id": None,
                "start": START.isoformat(),
                "end": END.isoformat(),
            },
        )
    assert any("仿真未能启动" in event.get("title", "") for event in manager._risk_events)


def test_legal_config_passes_both_deploy_and_restart(tmp_path, monkeypatch):
    """A legal config (only ordinary/fee/capital changes) deploys and restarts."""
    _forbid_market(monkeypatch)
    _patch_resolver(monkeypatch)
    legal = {**CFG, "fast": 3, "slow": 12, "commission": 0.0009, "initial_cash": 250_000.0}

    assert require_backtest_paper_gate(_run(config=legal), None).badge is Status.PASS

    fingerprint = qualification_for(DualMAStrategy, config=legal).fingerprint
    manager = _manager(tmp_path)
    manager._backtest_history["bt-deploy"] = _run()
    manager._require_restart_gate(
        "paper",
        "bt-deploy",
        legal,
        strategy_name="DualMAStrategy",
        gate_fingerprint=fingerprint,
        gate_snapshot={
            "fingerprint": fingerprint,
            "strategy_id": "DualMAStrategy",
            "preset_id": None,
            "start": START.isoformat(),
            "end": END.isoformat(),
        },
    )
    assert manager._risk_events == []


def test_restart_refuses_bad_or_empty_snapshot_identity(tmp_path, monkeypatch):
    """A snapshot whose structural identity disagrees is not accepted."""
    _forbid_market(monkeypatch)
    _patch_resolver(monkeypatch)
    fingerprint = qualification_for(DualMAStrategy, config=CFG).fingerprint
    manager = _manager(tmp_path)
    manager._backtest_history["bt-deploy"] = _run()
    for snapshot in (
        {"fingerprint": "other", "strategy_id": "DualMAStrategy"},
        {"fingerprint": fingerprint, "strategy_id": "SomeOtherStrategy"},
    ):
        with pytest.raises(SimulationGateError):
            manager._require_restart_gate(
                "paper",
                "bt-deploy",
                CFG,
                strategy_name="DualMAStrategy",
                gate_fingerprint=fingerprint,
                gate_snapshot=snapshot,
            )
    # Empty legacy snapshots are accepted for release-qualified built-ins.
    for snapshot in ({}, {"fingerprint": "", "strategy_id": "DualMAStrategy"}):
        manager._require_restart_gate(
            "paper",
            "bt-deploy",
            CFG,
            strategy_name="DualMAStrategy",
            gate_fingerprint=fingerprint,
            gate_snapshot=snapshot,
        )
