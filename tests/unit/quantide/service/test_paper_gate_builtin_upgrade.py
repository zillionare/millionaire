"""Built-in strategy upgrade must not block a deployed paper simulation.

Covers the release-qualified exception added to ``_verify_deployed_gate_fast``
and the plain-language messages shown to the user.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import sys
import textwrap
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.core.enums import BrokerKind
from quantide.data.datasets.wind_tunnel import Status
from quantide.service import strategy_qualification
from quantide.service.factor_presets import BUILTIN_STRATEGY_MODULES
from quantide.service.strategy_gate import canonical_backtest_config, scope_for_local
from quantide.service.strategy_qualification import qualification_for
from quantide.service.strategy_reports import record_report
from quantide.service.strategy_runtime import StrategyRuntimeManager
from quantide.service.strategy_wind_tunnel import (
    SimulationGateError,
    StrategyCheck,
    StrategyWindTunnelReport,
    scope_fingerprint,
)

FORBIDDEN = ("指纹", "门禁", "快照", "fingerprint", "source_hash", "风洞")


@pytest.fixture(autouse=True)
def isolated_store(tmp_path):
    previous = set_app_config_dir_override(tmp_path / "cfg")
    yield tmp_path / "cfg"
    set_app_config_dir_override(previous)


def _manager() -> StrategyRuntimeManager:
    manager = StrategyRuntimeManager.__new__(StrategyRuntimeManager)
    manager._lock = threading.RLock()
    manager._account_runtimes = {}
    manager._strategy_runtimes = {}
    manager._backtest_runtimes = {}
    manager._backtest_history = {}
    manager._runtime_specs = {}
    manager._blocked_accounts = {}
    manager._blocked_strategies = {}
    manager._risk_events = []
    manager._data_missing_alarms = set()
    manager._deploy_locks = {}
    manager._runtime = SimpleNamespace(
        registry=SimpleNamespace(), adapters=SimpleNamespace(), market_data=SimpleNamespace()
    )
    manager._registry = manager._runtime.registry
    manager._market_data = manager._runtime.market_data
    manager._gateway_broker = None
    manager._save_specs = lambda: None
    return manager


def _old_framework_snapshot(monkeypatch, strategy_cls, config):
    """Compute the deploy-time fingerprint as an older framework would."""
    from quantide.service import strategy_gate as sg

    with monkeypatch.context() as patch:
        patch.setattr(strategy_qualification, "_framework_version", lambda: "framework:0.5.0")
        verdict = qualification_for(strategy_cls, config=config)
    return verdict.fingerprint, {
        "fingerprint": verdict.fingerprint,
        "strategy_id": sg._strategy_id(strategy_cls),
        "preset_id": None,
        "start": "2024-01-02",
        "end": "2024-03-29",
    }


def _record_pass(strategy_cls, config, *, fingerprint: str) -> None:
    effective = canonical_backtest_config(strategy_cls, config)
    frames = SimpleNamespace(
        snapshot=SimpleNamespace(
            window_start=dt.date(2024, 1, 2),
            end=dt.date(2024, 3, 29),
            digest="local-daily:seed",
        )
    )
    scope = scope_for_local(
        strategy_cls,
        effective,
        frames,  # type: ignore[arg-type]
        preset_id=None,
        cutoffs=(dt.date(2024, 2, 1),),
    )
    from quantide.service.strategy_gate import declaration_for_config

    fp = scope_fingerprint(declaration_for_config(strategy_cls, effective), scope)
    record_report(
        StrategyWindTunnelReport(
            run_id="wt-builtin-upgrade",
            strategy_id=strategy_cls.STRATEGY_ID,
            preset_id=None,
            start="2024-01-02",
            end="2024-03-29",
            fingerprint=fp,
            status=Status.PASS,
            checks=(StrategyCheck("S1.contract", True, Status.PASS),),
            first_difference=None,
            generated_at=dt.datetime(2026, 11, 27, tzinfo=dt.UTC).isoformat(),
            data_hash="local-daily:seed",
            qualification_fingerprint=fingerprint,
        )
    )


@pytest.mark.parametrize("name", sorted(BUILTIN_STRATEGY_MODULES))
def test_builtin_upgrade_restart_is_not_blocked(tmp_path, monkeypatch, name) -> None:
    """All seven built-ins survive a framework upgrade without re-verification."""
    from quantide.service import strategy_gate as sg

    strategy_cls = sg.resolve_strategy(name)
    cfg = {"fill_mode": "next_open"}
    old_fp, snapshot = _old_framework_snapshot(monkeypatch, strategy_cls, cfg)
    assert old_fp != qualification_for(strategy_cls, config=cfg).fingerprint
    monkeypatch.setattr(sg, "resolve_strategy", lambda _n: strategy_cls)
    manager = _manager()
    manager._require_restart_gate(
        "paper",
        "bt-builtin",
        cfg,
        strategy_name=name,
        gate_fingerprint=old_fp,
        gate_snapshot=snapshot,
    )
    assert manager._risk_events == []


def test_builtin_upgrade_still_checks_paper_execution_gap(monkeypatch) -> None:
    from quantide.service import strategy_gate as sg
    from quantide.strategies.example.dual_ma import DualMAStrategy

    illegal = {"symbol": "000001.SZ", "fill_mode": "cheat_on_close"}
    old_fp, snapshot = _old_framework_snapshot(monkeypatch, DualMAStrategy, illegal)
    monkeypatch.setattr(sg, "resolve_strategy", lambda _n: DualMAStrategy)
    manager = _manager()
    with pytest.raises(SimulationGateError, match="成交方式"):
        manager._require_restart_gate(
            "paper",
            "bt-builtin",
            illegal,
            strategy_name="DualMAStrategy",
            gate_fingerprint=old_fp,
            gate_snapshot=snapshot,
        )


def test_legacy_builtin_spec_without_gate_fields_is_allowed(monkeypatch) -> None:
    from quantide.service import strategy_gate as sg
    from quantide.strategies.example.dual_ma import DualMAStrategy

    monkeypatch.setattr(sg, "resolve_strategy", lambda _n: DualMAStrategy)
    manager = _manager()
    cfg = {"symbol": "000001.SZ", "fill_mode": "next_open"}
    manager._require_restart_gate(
        "paper",
        "bt-legacy",
        cfg,
        strategy_name="DualMAStrategy",
        gate_fingerprint="",
        gate_snapshot=None,
    )
    assert manager._risk_events == []


def _load_user_strategy(tmp_path: Path) -> type:
    path = tmp_path / "user_gate_strategy.py"
    path.write_text(
        textwrap.dedent(
            """
            from __future__ import annotations
            from quantide.core.strategy import BaseStrategy

            class UserGateStrategy(BaseStrategy):
                STRATEGY_ID = "UserGateStrategy"
                VERSION = "1.0.0"
                BAR_INTERVAL = "1d"
                PARAMS = {"symbol": "000001.SZ", "fill_mode": "next_open"}

                async def on_bar(self, tm):
                    return 1
            """
        ),
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("test_user_gate_mod", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["test_user_gate_mod"] = module
    spec.loader.exec_module(module)
    return module.UserGateStrategy


def test_user_strategy_with_changed_source_is_still_blocked(tmp_path, monkeypatch) -> None:
    from quantide.service import strategy_gate as sg

    cls = _load_user_strategy(tmp_path)
    cfg = {"symbol": "000001.SZ", "fill_mode": "next_open"}
    verdict = qualification_for(cls, config=cfg)
    _record_pass(cls, cfg, fingerprint=verdict.fingerprint)
    snapshot = {
        "fingerprint": verdict.fingerprint,
        "strategy_id": "UserGateStrategy",
        "start": "2024-01-02",
        "end": "2024-03-29",
    }
    # Same source hash cannot be changed in-process safely without rewriting the
    # module file; the qualification fingerprint stays current while the recorded
    # deployment identity is stale, which is the restart mismatch case.
    monkeypatch.setattr(sg, "resolve_strategy", lambda _n: cls)
    manager = _manager()
    with pytest.raises(SimulationGateError, match="不一样"):
        manager._require_restart_gate(
            "paper",
            "bt-user",
            cfg,
            strategy_name="UserGateStrategy",
            gate_fingerprint="stale-old-identity",
            gate_snapshot={**snapshot, "fingerprint": "stale-old-identity"},
        )


def test_builtin_with_external_factor_keeps_strict_comparison(tmp_path, monkeypatch) -> None:
    from quantide.factors import plugins
    from quantide.service import strategy_gate as sg
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

    factors = tmp_path / "factors"
    factors.mkdir()
    (factors / "ai_used.py").write_text(
        textwrap.dedent(
            """
            from quantide.factors.plugins import FactorPlugin

            FACTOR_PLUGIN = FactorPlugin(
                factor_id="ai_used",
                display_name="used",
                compute=lambda panel: panel["close"],
                required_columns=("close",),
                bar_interval="1d",
            )
            """
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("quantide.config.settings.get_factor_dir", lambda: str(factors))
    plugins.clear_plugin_cache()
    cfg = {"features": ["ai_used"], "fill_mode": "next_open"}
    verdict = qualification_for(LightGBM1DStrategy, config=cfg)
    assert verdict.external_factors == ("ai_used",)
    # A PASS exists for the upgraded implementation, yet the recorded deploy
    # identity differs: external-factor strategies must still be re-verified.
    _record_pass(LightGBM1DStrategy, cfg, fingerprint=verdict.fingerprint)
    from quantide.service import strategy_qualification as sq

    monkeypatch.setattr(sq, "_framework_version", lambda: "framework:9.9.9")
    newer = qualification_for(LightGBM1DStrategy, config=cfg)
    _record_pass(LightGBM1DStrategy, cfg, fingerprint=newer.fingerprint)
    newer = qualification_for(LightGBM1DStrategy, config=cfg)
    assert newer.qualified and newer.fingerprint != verdict.fingerprint
    monkeypatch.setattr(sg, "resolve_strategy", lambda _n: LightGBM1DStrategy)
    manager = _manager()
    with pytest.raises(SimulationGateError, match="不一样"):
        manager._require_restart_gate(
            "paper",
            "bt-ext",
            cfg,
            strategy_name="LightGBM1DStrategy",
            gate_fingerprint=verdict.fingerprint,
            gate_snapshot={
                "fingerprint": verdict.fingerprint,
                "strategy_id": "LightGBM1DStrategy",
                "start": "2024-01-02",
                "end": "2024-03-29",
            },
        )
    plugins.clear_plugin_cache()


def test_builtin_with_mismatched_snapshot_strategy_id_is_still_blocked(monkeypatch) -> None:
    from quantide.service import strategy_gate as sg
    from quantide.strategies.example.dual_ma import DualMAStrategy

    cls = DualMAStrategy
    cfg = {"symbol": "000001.SZ", "fill_mode": "next_open"}
    fp = qualification_for(cls, config=cfg).fingerprint
    monkeypatch.setattr(sg, "resolve_strategy", lambda _n: cls)
    manager = _manager()
    with pytest.raises(SimulationGateError, match="策略和之前不一样"):
        manager._require_restart_gate(
            "paper",
            "bt-mismatch",
            cfg,
            strategy_name="DualMAStrategy",
            gate_fingerprint=fp,
            gate_snapshot={"fingerprint": fp, "strategy_id": "SomeOtherStrategy"},
        )


def test_user_messages_avoid_technical_jargon(monkeypatch) -> None:
    from quantide.service import strategy_gate as sg
    from quantide.service.strategy_qualification import qualification_for as qf
    from quantide.strategies.example.dual_ma import DualMAStrategy

    cfg = {"symbol": "000001.SZ", "fill_mode": "next_open"}
    fp = qf(DualMAStrategy, config=cfg).fingerprint
    monkeypatch.setattr(sg, "resolve_strategy", lambda _n: DualMAStrategy)
    manager = _manager()
    messages: list[str] = []
    for call in (
        lambda: manager._require_restart_gate(
            "paper", "bt", cfg, strategy_name="DualMAStrategy", gate_fingerprint=fp, gate_snapshot={"fingerprint": "other", "strategy_id": "DualMAStrategy"}
        ),
        lambda: manager._require_restart_gate(
            "paper", "bt", {"fill_mode": "cheat_on_close"}, strategy_name="DualMAStrategy", gate_fingerprint=fp, gate_snapshot={"fingerprint": fp, "strategy_id": "DualMAStrategy"}
        ),
    ):
        try:
            call()
        except SimulationGateError as exc:
            messages.append(str(exc))
    for event in manager._risk_events:
        messages.extend([str(event.get("title") or ""), str(event.get("message") or "")])
    from quantide.web.pages.qualification_ui import qualification_card, qualification_badge
    from quantide.service.strategy_qualification import qualification_for

    verdict = qualification_for(DualMAStrategy, config=cfg)
    messages.append(str(qualification_card(verdict, target_id="x")))
    messages.append(str(qualification_badge(verdict, target_id="x")))
    combined = "\n".join(messages)
    for word in FORBIDDEN:
        assert word not in combined, f"{word!r} leaked into user text: {combined}"


def test_blocked_spec_is_visible_in_runtime_rows_after_restore(tmp_path, monkeypatch) -> None:
    """A blocked paper spec still gets a runtime-monitor row with its reason."""
    from quantide.service import strategy_gate as sg

    cls = _load_user_strategy(tmp_path)
    cfg = {"symbol": "000001.SZ", "fill_mode": "next_open"}
    monkeypatch.setattr(sg, "resolve_strategy", lambda _n: cls)
    manager = _manager()
    manager._state_file = lambda: tmp_path / "strategy_runtimes.json"
    manager._registry = SimpleNamespace(
        get=lambda kind, pid: SimpleNamespace(kind=BrokerKind.SIMULATION)
    )
    runtime_id = "paper:p-user:demo"
    manager._runtime_specs = {
        runtime_id: {
            "runtime_id": runtime_id,
            "mode": "paper",
            "strategy_name": "UserGateStrategy",
            "strategy_id": "demo",
            "portfolio_id": "p-user",
            "source_backtest_portfolio_id": "bt-user",
            "account_kind": "sim",
            "status": "running",
            "config": cfg,
            "principal": 100_000.0,
            "interval": "1d",
            "gate_fingerprint": "stale",
            "gate_snapshot": {"fingerprint": "stale", "strategy_id": "UserGateStrategy"},
        }
    }
    monkeypatch.setattr(
        manager, "_save_specs", lambda: None
    )
    manager._restore_persisted_runtimes()
    spec = manager._runtime_specs[runtime_id]
    assert spec["status"] == "blocked"
    assert spec["block_scope"] == "gate"
    assert runtime_id in manager._strategy_runtimes
    rows = [row for row in manager.list_runtime_rows() if row.get("runtime_id") == runtime_id]
    assert rows and rows[0]["status"] == "blocked"
    assert rows[0]["blocked_scope"] == "gate"
    assert rows[0]["can_start"] is True
    assert "策略验证" in rows[0]["alert_text"]
    for event in manager.list_risk_events(limit=10):
        for word in FORBIDDEN:
            assert word not in str(event.get("title") or "")
            assert word not in str(event.get("message") or "")


def test_restart_from_monitor_reruns_gate_check(tmp_path, monkeypatch) -> None:
    from quantide.service import strategy_gate as sg

    cls = _load_user_strategy(tmp_path)
    cfg = {"symbol": "000001.SZ", "fill_mode": "next_open"}
    monkeypatch.setattr(sg, "resolve_strategy", lambda _n: cls)
    manager = _manager()
    manager._state_file = lambda: tmp_path / "strategy_runtimes.json"
    manager._registry = SimpleNamespace(
        get=lambda kind, pid: SimpleNamespace(kind=BrokerKind.SIMULATION)
    )
    runtime_id = "paper:p-user:demo"
    manager._runtime_specs = {
        runtime_id: {
            "runtime_id": runtime_id,
            "mode": "paper",
            "strategy_name": "UserGateStrategy",
            "strategy_id": "demo",
            "portfolio_id": "p-user",
            "source_backtest_portfolio_id": "bt-user",
            "account_kind": "sim",
            "status": "blocked",
            "block_scope": "gate",
            "block_reason": "策略或自定义因子的内容和上次验证时不一样了。",
            "config": cfg,
            "principal": 100_000.0,
            "interval": "1d",
            "gate_fingerprint": "stale",
            "gate_snapshot": {"fingerprint": "stale", "strategy_id": "UserGateStrategy"},
        }
    }
    monkeypatch.setattr(manager, "_save_specs", lambda: None)
    manager._ensure_persisted_row(manager._runtime_specs[runtime_id])
    with pytest.raises(SimulationGateError):
        manager.start_strategy_runtime(runtime_id)
    spec = manager._runtime_specs[runtime_id]
    assert spec["status"] == "blocked"
    assert spec["block_scope"] == "gate"
