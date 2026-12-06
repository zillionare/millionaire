"""One slippage resolver feeds every execution path, and the contract records n.

Slippage used to be read by six independent helpers with different defaults
(0.0 vs 0.001) and legacy-key handling.  The runner, the ablation contract, the
shadow broker, paper creation and paper restart must all agree on one value, and
the contract must record the resolved decision lead ``n`` (D-47), where
``auction_close`` and ``close`` are now the same plan.
"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from quantide.core.enums import BrokerKind
from quantide.service.backtest_options import resolve_slippage
from quantide.service.research_backtest import _contract_conflicts, _effective_contract
from quantide.service.runtime_state import _restore_paper_fees
from quantide.service.shadow_broker import ShadowBroker

CONFIGS = [
    ({}, 0.001),
    ({"slippage": 0.004}, 0.004),
    ({"slippage_pct": 0.003}, 0.003),
    ({"auction_epsilon": 0.002}, 0.002),
    ({"slippage": "bad", "slippage_pct": 0.005}, 0.005),
]


@pytest.mark.parametrize(("config", "expected"), CONFIGS)
def test_slippage_is_identical_across_execution_paths(config, expected) -> None:
    value = resolve_slippage(config)
    assert value == pytest.approx(expected)

    # Ablation contract
    assert _effective_contract(config)["slippage"] == pytest.approx(value)

    # Shadow / dry-run broker
    shadow = ShadowBroker(
        portfolio_id="p",
        principal=1000.0,
        config=config,
        trade_date=dt.date(2024, 1, 2),
    )
    assert shadow._slippage == pytest.approx(value)

    # Paper restart restores the same fee snapshot
    captured: dict[str, object] = {}

    def apply_fee_config(**kwargs):
        captured.update(kwargs)

    broker = SimpleNamespace(port=SimpleNamespace(apply_fee_config=apply_fee_config))
    _restore_paper_fees(BrokerKind.SIMULATION.value, broker, {"config": config})
    assert captured["slippage"] == pytest.approx(value)


def test_contract_records_the_fill_variant_not_just_the_coarse_mode() -> None:
    auction = _effective_contract({"fill_timing": "auction_close"})
    close = _effective_contract({"fill_timing": "close"})
    next_open = _effective_contract({"fill_mode": "next_open"})

    assert auction["fill_mode"] == close["fill_mode"] == "cheat_on_close"
    # D-47: auction_close and close are the same plan.
    assert auction["fill_variant"] == close["fill_variant"] == "cheat_on_close"
    assert auction["decision_lead_minutes"] == close["decision_lead_minutes"] == 3
    assert next_open["fill_variant"] == "next_open"


def test_changing_the_lead_minutes_changes_the_contract() -> None:
    """D-47: n is part of the ablation contract, so a change is a conflict."""
    base = _effective_contract({"fill_mode": "cheat_on_close"})
    moved = _effective_contract(
        {"fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": 5}
    )

    assert base["decision_lead_minutes"] == 3
    assert moved["decision_lead_minutes"] == 5
    assert "decision_lead_minutes" in _contract_conflicts(base, moved)


def test_auction_close_and_close_are_no_longer_a_contract_conflict() -> None:
    auction = _effective_contract({"fill_timing": "auction_close"})
    close = _effective_contract({"fill_timing": "close"})

    assert _contract_conflicts(auction, close) == []


def test_research_backtest_contract_reads_class_declared_execution() -> None:
    """R-10/D-47: research_backtest must pass strategy_cls to resolve_execution."""

    class _ClassCheatStrategy:
        BAR_INTERVAL = "1d"
        cheat_on_close = True
        cheat_on_close_lead_minutes = 7

    contract = _effective_contract({}, _ClassCheatStrategy)
    assert contract["fill_mode"] == "cheat_on_close"
    assert contract["fill_variant"] == "cheat_on_close"
    assert contract["decision_lead_minutes"] == 7


def test_shadow_broker_reads_class_declared_execution() -> None:
    """R-10/D-47: ShadowBroker must honour strategy_cls execution declarations."""

    class _ClassCheatStrategy:
        BAR_INTERVAL = "1d"
        cheat_on_close = True

    broker = ShadowBroker(
        portfolio_id="p-class",
        principal=1000.0,
        config={},
        trade_date=dt.date(2024, 1, 2),
        strategy_cls=_ClassCheatStrategy,
    )
    assert broker._execution_queued() is False


def test_strategy_tasks_shadow_passes_strategy_cls_to_broker(tmp_path, monkeypatch) -> None:
    """R-10/D-47: StrategyTaskManager._run_shadow forwards strategy_cls to ShadowBroker."""
    import polars as pl

    import quantide.service.shadow_broker as shadow_module
    import quantide.service.strategy_runtime as runtime_module
    import quantide.service.strategy_tasks as tasks_module
    from quantide.service.discovery import strategy_loader
    from quantide.service.strategy_tasks import StrategyTaskManager
    from quantide.service.strategy_tracking import TrackingStore

    class _ClassCheatStrategy:
        BAR_INTERVAL = "1d"
        cheat_on_close = True

        def __init__(self, broker, config):
            self.broker = broker

        async def init(self):
            return None

        async def on_bar(self, tm):
            await self.broker.buy_amount("000001.SZ", 10000)

    class _Bars:
        @staticmethod
        def get_bars_in_range(start, end=None, assets=None, adjust=None, eager_mode=True):
            return pl.DataFrame(
                {
                    "date": [dt.date(2026, 10, 27)],
                    "asset": ["000001.SZ"],
                    "open": [10.0],
                    "high": [12.5],
                    "low": [9.8],
                    "close": [12.0],
                    "volume": [1000000.0],
                    "amount": [12_000_000.0],
                    "adjust": [1.0],
                    "is_st": [False],
                    "up_limit": [13.0],
                    "down_limit": [9.0],
                }
            )

    monkeypatch.setattr(shadow_module, "daily_bars", _Bars())
    monkeypatch.setattr(
        strategy_loader, "load_from_cache", lambda: {"ClassCheat": _ClassCheatStrategy}
    )
    store = TrackingStore(tmp_path / "track.db")
    monkeypatch.setattr(tasks_module, "tracking_store", store)
    monkeypatch.setattr(runtime_module, "tracking_store", store)
    monkeypatch.setattr("quantide.service.runtime_proxies.tracking_store", store)
    store.ensure_run("paper:p-cls", "p-cls", start_date=dt.date(2026, 10, 27))
    store.save_shadow_state("paper:p-cls", "p-cls", cash=100000.0, positions=[])

    runtime = SimpleNamespace(
        runtime_id="paper:p-cls",
        portfolio_id="p-cls",
        strategy_name="ClassCheat",
        strategy_id="s-cls",
        mode="paper",
        status="running",
        interval="1d",
        config={"slippage": 0.0},
        principal=100000.0,
    )
    seen_brokers: list[ShadowBroker] = []
    orig_build = tasks_module.build_shadow_strategy

    def _capture_build(rt, broker, day, cfg):
        seen_brokers.append(broker)
        return orig_build(rt, broker, day, cfg)

    monkeypatch.setattr(tasks_module, "build_shadow_strategy", _capture_build)
    result = StrategyTaskManager()._run_shadow(runtime, dt.date(2026, 10, 27))
    assert result is not None
    assert seen_brokers and seen_brokers[0]._strategy_cls is _ClassCheatStrategy
    assert seen_brokers[0]._execution_queued() is False
    # cheat_on_close fills against close (12.0), not open (10.0)
    assert result["trades"] and result["trades"][0]["price"] == 12.0


def test_intraday_shadow_passes_strategy_cls_to_broker(tmp_path, monkeypatch) -> None:
    """R-10/D-47: IntradayShadowRunner._replay passes strategy_cls to ShadowBroker."""
    import polars as pl

    import quantide.service.shadow_intraday as intraday_module
    from quantide.service.discovery import strategy_loader
    from quantide.service.shadow_intraday import IntradayShadowRunner
    from quantide.service.strategy_tracking import TrackingStore

    class _ClassNextOpen30m:
        BAR_INTERVAL = "30m"
        fill_mode = "next_open"

        def __init__(self, broker, config):
            self.broker = broker
            self._decision = None

        async def init(self):
            return None

        async def on_bar(self, tm):
            return None

    monkeypatch.setattr(
        strategy_loader, "load_from_cache", lambda: {"ClassNextOpen30m": _ClassNextOpen30m}
    )
    store = TrackingStore(tmp_path / "intraday.db")
    slot = dt.datetime(2026, 10, 27, 10, 0)
    store.ensure_run(
        "paper:p-30m", "p-30m", start_date=slot.date(), fill_timing="next_open", bar_interval="30m"
    )
    store.save_shadow_state("paper:p-30m", "p-30m", cash=100000.0, positions=[])
    seen_brokers: list[ShadowBroker] = []
    orig_build = intraday_module.build_shadow_strategy

    def _capture_build(rt, broker, day, cfg):
        seen_brokers.append(broker)
        return orig_build(rt, broker, day, cfg)

    monkeypatch.setattr(intraday_module, "build_shadow_strategy", _capture_build)
    runner = IntradayShadowRunner(store)
    frame = pl.DataFrame(
        {
            "date": [slot],
            "asset": ["000001.SZ"],
            "open": [10.0],
            "high": [10.2],
            "low": [9.8],
            "close": [10.0],
            "volume": [1000.0],
            "amount": [10000.0],
            "is_st": [False],
            "up_limit": [11.0],
            "down_limit": [9.0],
        }
    )
    runtime = SimpleNamespace(
        runtime_id="paper:p-30m",
        portfolio_id="p-30m",
        strategy_name="ClassNextOpen30m",
        strategy_id="s-30m",
        mode="paper",
        status="running",
        interval="30m",
        symbols=["000001.SZ"],
        config={},
        principal=100000.0,
    )
    runner._replay(runtime, slot, frame)
    assert seen_brokers and seen_brokers[0]._strategy_cls is _ClassNextOpen30m
    assert seen_brokers[0]._execution_queued() is True
