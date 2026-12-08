"""R-05: a paper runtime that deploys, starts or resumes must hold a valid PASS.

1. Empty ``source_backtest_portfolio_id`` is refused on deploy and restart/start.
2. ``deploy_to_paper`` persists ``gate_fingerprint`` and ``gate_snapshot`` into the spec.
3. Restart / manual ``start_strategy_runtime`` re-verifies fingerprint + PASS report
   WITHOUT re-running full wind-tunnel market replay (``read_market_for``).
4. Source file edits, config changes, ``quantide.__version__`` bumps, or missing PASS
   reports refuse start and record a risk event.
5. Legacy specs missing ``gate_fingerprint`` never crash on restart; they are left
   blocked with a risk event prompting re-verification.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import quantide
from quantide.config.paths import set_app_config_dir_override
from quantide.core.enums import BrokerKind
from quantide.core.strategy import BaseStrategy
from quantide.data.datasets.wind_tunnel import Status
from quantide.data.sqlite import db
from quantide.service.strategy_gate import (
    canonical_backtest_config,
    declaration_for_config,
    scope_for_local,
)
from quantide.service.strategy_reports import record_report
from quantide.service.strategy_runtime import StrategyRuntimeManager
from quantide.service.strategy_wind_tunnel import (
    SimulationGateError,
    StrategyCheck,
    StrategyWindTunnelReport,
    scope_fingerprint,
)


@pytest.fixture
def isolated_config_dir(tmp_path: Path):
    previous = set_app_config_dir_override(tmp_path / "cfg")
    yield tmp_path / "cfg"
    set_app_config_dir_override(previous)


def _manager(tmp_path: Path | None = None) -> StrategyRuntimeManager:
    manager = StrategyRuntimeManager.__new__(StrategyRuntimeManager)
    manager._lock = threading.RLock()
    manager._account_runtimes = {}
    manager._strategy_runtimes = {}
    manager._backtest_runtimes = {}
    manager._backtest_history = {}
    manager._runtime_specs = {}
    manager._blocked_strategies = {}
    manager._blocked_accounts = {}
    manager._risk_events = []
    manager._data_missing_alarms = set()
    manager._deploy_locks = {}
    manager._runtime = SimpleNamespace(
        registry=SimpleNamespace(),
        adapters=SimpleNamespace(),
        market_data=SimpleNamespace(),
    )
    manager._registry = manager._runtime.registry
    manager._adapters = manager._runtime.adapters
    manager._market_data = manager._runtime.market_data
    manager._gateway_broker = None
    if tmp_path is not None:
        manager._state_file = lambda: tmp_path / "strategy_runtimes.json"
    else:
        manager._save_specs = lambda: None
    manager._build_strategy = MagicMock(
        return_value=SimpleNamespace(
            readiness={}, symbols=["000001.SZ"], strategy_name="Demo", interval="1d"
        )
    )
    return manager


def _load_temp_strategy(strategy_file: Path, module_name: str, body: str) -> type[BaseStrategy]:
    strategy_file.write_text(body, encoding="utf-8")
    sys.modules.pop(module_name, None)
    spec = importlib.util.spec_from_file_location(module_name, strategy_file)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module.DynamicR05Strategy


def _strategy_source(version: str = "1.0.0", factor_bias: int = 1) -> str:
    return (
        "from __future__ import annotations\n"
        "from quantide.core.strategy import BaseStrategy\n"
        "class DynamicR05Strategy(BaseStrategy):\n"
        '    STRATEGY_ID = "DynamicR05Strategy"\n'
        f'    VERSION = "{version}"\n'
        '    BAR_INTERVAL = "1d"\n'
        '    PARAMS = {"symbol": "000001.SZ", "fill_mode": "next_open"}\n'
        "    async def on_bar(self, tm):\n"
        f"        return {factor_bias}\n"
    )


def _record_pass_for(
    strategy_cls: type[BaseStrategy],
    config: dict,
    *,
    start: str = "2024-01-02",
    end: str = "2024-03-29",
    data_hash: str = "local-daily:seed-1",
    cutoffs: tuple[dt.date, ...] = (dt.date(2024, 2, 1), dt.date(2024, 3, 1)),
) -> str:
    effective = canonical_backtest_config(strategy_cls, config)
    frames = SimpleNamespace(
        snapshot=SimpleNamespace(
            window_start=dt.date.fromisoformat(start),
            end=dt.date.fromisoformat(end),
            digest=data_hash,
        )
    )
    scope = scope_for_local(
        strategy_cls, effective, frames, preset_id=None, cutoffs=cutoffs  # type: ignore[arg-type]
    )
    fp = scope_fingerprint(declaration_for_config(strategy_cls, effective), scope)
    from quantide.service.strategy_qualification import qualification_for

    qualification = qualification_for(strategy_cls, config=effective)
    record_report(
        StrategyWindTunnelReport(
            run_id="wt-r05-1",
            strategy_id="DynamicR05Strategy",
            preset_id=None,
            start=start,
            end=end,
            fingerprint=fp,
            status=Status.PASS,
            checks=(StrategyCheck("S1.contract", True, Status.PASS),),
            first_difference=None,
            generated_at=dt.datetime(2026, 11, 27, tzinfo=dt.UTC).isoformat(),
            data_hash=data_hash,
            qualification_fingerprint=qualification.fingerprint,
        )
    )
    return fp


def _backtest_run(config: dict | None = None):
    from quantide.service.runtime_models import BacktestRun

    return BacktestRun(
        runtime_id="backtest:bt1",
        portfolio_id="bt1",
        strategy_name="DynamicR05Strategy",
        config=dict(config or {"symbol": "000001.SZ", "fill_mode": "next_open"}),
        interval="1d",
        start_date="2024-01-02",
        end_date="2024-03-29",
        initial_cash=1_000_000.0,
        status="finished",
    )


def test_empty_source_backtest_refused_on_paper_deploy_and_restart(tmp_path) -> None:
    """R-05: empty source_backtest_portfolio_id cannot deploy to paper or resume."""
    db.init(tmp_path / "r05-empty.db")
    try:
        manager = _manager(tmp_path)

        with pytest.raises(SimulationGateError, match="回测"):
            manager.deploy_to_paper(
                portfolio_id="",
                principal=100_000.0,
                registry=SimpleNamespace(),
                market_data=SimpleNamespace(),
            )

        with pytest.raises(SimulationGateError, match="源回测"):
            manager._require_restart_gate("paper", "", {"fill_mode": "next_open"})
        assert any("门禁" in event.get("title", "") for event in manager._risk_events)

        # Live trading is rejected earlier by require_live_trading (CE refuses live; v0.6 gate).
        manager._risk_events.clear()
        manager._require_restart_gate("live", "bt1", {})
        assert manager._risk_events == []
    finally:
        db.close()


def test_deploy_to_paper_persists_gate_fingerprint_and_snapshot(
    tmp_path, monkeypatch, isolated_config_dir
) -> None:
    """R-05: deploy_to_paper saves gate_fingerprint and gate_snapshot into runtime spec."""
    strategy_file = tmp_path / "dyn_r05_deploy.py"
    mod_name = "test_dyn_r05_deploy_mod"
    strategy_cls = _load_temp_strategy(strategy_file, mod_name, _strategy_source())
    monkeypatch.setattr(
        "quantide.service.strategy_runtime.strategy_loader.load_from_cache",
        lambda: {"DynamicR05Strategy": strategy_cls},
    )
    monkeypatch.setattr(
        "quantide.service.discovery.strategy_loader.load_from_cache",
        lambda: {"DynamicR05Strategy": strategy_cls},
    )
    monkeypatch.setattr(threading, "Thread", type("_T", (), {"__init__": lambda *a, **k: None, "start": lambda self: None}))
    monkeypatch.setattr(
        "quantide.service.strategy_runtime.PaperBroker.create",
        classmethod(lambda cls, **kw: SimpleNamespace(avail=0)),
    )
    monkeypatch.setattr(
        "quantide.service.strategy_runtime.register_port_backed_broker",
        lambda **kw: SimpleNamespace(),
    )

    cfg = {"symbol": "000001.SZ", "fill_mode": "next_open", "initial_cash": 100_000.0}
    fp = _record_pass_for(strategy_cls, cfg)
    monkeypatch.setattr(
        "quantide.service.strategy_gate.read_market_for",
        lambda *a, **k: SimpleNamespace(
            snapshot=SimpleNamespace(
                window_start=dt.date(2024, 1, 2),
                end=dt.date(2024, 3, 29),
                digest="local-daily:seed-1",
            )
        ),
    )
    monkeypatch.setattr(
        "quantide.service.strategy_gate.local_cutoffs",
        lambda *a, **k: (dt.date(2024, 2, 1), dt.date(2024, 3, 1)),
    )

    manager = _manager(tmp_path)
    run = _backtest_run(config={"symbol": "000001.SZ", "fill_mode": "next_open"})
    manager._backtest_history["bt1"] = run

    runtime = manager.deploy_to_paper(
        portfolio_id="bt1",
        principal=100_000.0,
        registry=manager._registry,
        market_data=manager._market_data,
    )
    spec = manager._runtime_specs[runtime.runtime_id]
    assert spec["gate_fingerprint"] == fp
    assert spec["gate_snapshot"]["fingerprint"] == fp
    assert spec["gate_snapshot"]["strategy_id"] == "DynamicR05Strategy"
    assert spec["gate_snapshot"]["data_hash"] == "local-daily:seed-1"
    sys.modules.pop(mod_name, None)


def test_restart_gate_verifies_fingerprint_without_full_wind_tunnel_replay(
    tmp_path, monkeypatch, isolated_config_dir
) -> None:
    """R-05: restart re-verifies fingerprint + PASS report and skips read_market_for."""
    strategy_file = tmp_path / "dyn_r05_restart.py"
    mod_name = "test_dyn_r05_restart_mod"
    strategy_cls = _load_temp_strategy(strategy_file, mod_name, _strategy_source())
    loaded = {"DynamicR05Strategy": strategy_cls}

    monkeypatch.setattr(
        "quantide.service.discovery.strategy_loader.load_from_cache", lambda: loaded
    )
    monkeypatch.setattr(
        "quantide.service.strategy_runtime.strategy_loader.load_from_cache", lambda: loaded
    )

    cfg = {"symbol": "000001.SZ", "fill_mode": "next_open", "initial_cash": 100_000.0}
    fp = _record_pass_for(strategy_cls, cfg)
    snapshot = {
        "fingerprint": fp,
        "strategy_id": "DynamicR05Strategy",
        "preset_id": None,
        "start": "2024-01-02",
        "end": "2024-03-29",
        "data_hash": "local-daily:seed-1",
        "cutoffs": ["2024-02-01", "2024-03-01"],
    }

    def _forbid(*_a, **_kw):
        pytest.fail("restart gate must NOT run full market replay / wind tunnel")

    monkeypatch.setattr("quantide.service.strategy_gate.read_market_for", _forbid)
    monkeypatch.setattr("quantide.service.strategy_gate.evaluate_strategy", _forbid)

    manager = _manager(tmp_path)
    manager._backtest_history["bt1"] = _backtest_run()

    # Valid persisted fingerprint & report passes without market replay.
    manager._require_restart_gate(
        "paper",
        "bt1",
        cfg,
        strategy_name="DynamicR05Strategy",
        gate_fingerprint=fp,
        gate_snapshot=snapshot,
    )
    assert manager._risk_events == []

    # 1. Config drift refuses & writes risk event.
    drifted_cfg = {**cfg, "commission": 0.009}
    with pytest.raises(SimulationGateError):
        manager._require_restart_gate(
            "paper",
            "bt1",
            drifted_cfg,
            strategy_name="DynamicR05Strategy",
            gate_fingerprint=fp,
            gate_snapshot=snapshot,
        )
    assert any("门禁" in ev.get("title", "") for ev in manager._risk_events)

    # 2. Framework version change refuses & writes risk event.
    manager._risk_events.clear()
    with monkeypatch.context() as m:
        m.setattr(quantide, "__version__", "99.9.9")
        with pytest.raises(SimulationGateError):
            manager._require_restart_gate(
                "paper",
                "bt1",
                cfg,
                strategy_name="DynamicR05Strategy",
                gate_fingerprint=fp,
                gate_snapshot=snapshot,
            )
    assert any("门禁" in ev.get("title", "") for ev in manager._risk_events)

    # 3. Editing strategy source file on disk refuses & writes risk event.
    loaded["DynamicR05Strategy"] = _load_temp_strategy(
        strategy_file, mod_name, _strategy_source(factor_bias=99)
    )
    manager._risk_events.clear()
    with pytest.raises(SimulationGateError):
        manager._require_restart_gate(
            "paper",
            "bt1",
            cfg,
            strategy_name="DynamicR05Strategy",
            gate_fingerprint=fp,
            gate_snapshot=snapshot,
        )
    assert any("门禁" in ev.get("title", "") for ev in manager._risk_events)
    sys.modules.pop(mod_name, None)


def test_legacy_spec_without_gate_fingerprint_refuses_cleanly_on_restore(
    tmp_path, isolated_config_dir
) -> None:
    """R-05 backward compatibility: legacy specs missing gate_fingerprint never crash."""
    manager = _manager(tmp_path)
    manager._backtest_history["bt1"] = _backtest_run()
    runtime_id = "paper:p-legacy:demo"
    manager._runtime_specs = {
        runtime_id: {
            "runtime_id": runtime_id,
            "mode": "paper",
            "strategy_name": "DynamicR05Strategy",
            "strategy_id": "demo",
            "portfolio_id": "p-legacy",
            "source_backtest_portfolio_id": "bt1",
            "account_kind": "sim",
            "status": "running",
            "config": {"symbol": "000001.SZ", "fill_mode": "next_open"},
            "principal": 100_000.0,
            "interval": "1d",
        }
    }
    manager._registry = SimpleNamespace(
        get=lambda kind, pid: SimpleNamespace(kind=BrokerKind.SIMULATION)
    )
    manager._restore_persisted_runtimes()

    spec = manager._runtime_specs[runtime_id]
    assert runtime_id not in manager._strategy_runtimes
    assert spec["status"] == "blocked"
    assert spec["block_scope"] == "gate"
    assert any("门禁" in ev.get("title", "") for ev in manager._risk_events)
