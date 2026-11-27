"""回测参数与默认值比较（quantide.service.backtest_params）测试。"""

from __future__ import annotations

import pytest

from quantide.factors import FEATURE_COLS
from quantide.service.backtest_params import (
    changed_params,
    default_backtest_params,
    format_changed_params,
)


class _DemoStrategy:
    PARAMS = {
        "top_k": 5,
        "keep_top_n": 15,
        "universe_size": 2000,
        "stop_loss_pct": 0.06,
    }


def test_default_backtest_params_merges_strategy_fee_and_factors() -> None:
    defaults = default_backtest_params(_DemoStrategy)

    assert defaults["top_k"] == 5
    assert defaults["commission"] == pytest.approx(1e-4)
    assert defaults["features"] == list(FEATURE_COLS)


def test_changed_params_ignores_defaults_and_fee_params() -> None:
    defaults = default_backtest_params(_DemoStrategy)
    config = {
        "top_k": 5,
        "keep_top_n": 20,
        "universe_size": 2000,
        "stop_loss_pct": 0.06,
        "commission": 1e-4,
        "stamp_duty": 5e-4,
        "features": list(FEATURE_COLS),
    }

    changed = changed_params(config, defaults)

    assert changed == {"keep_top_n": 20}


def test_changed_params_reports_factor_subset() -> None:
    defaults = default_backtest_params(_DemoStrategy)
    config = {"features": ["bias_5", "ma20_slope"], "top_k": 5}

    changed = changed_params(config, defaults)

    assert list(changed) == ["features"]


def test_format_changed_params_text() -> None:
    defaults = default_backtest_params(_DemoStrategy)

    assert format_changed_params({"top_k": 5}, defaults) == "默认"
    assert (
        format_changed_params({"top_k": 3, "keep_top_n": 15}, defaults) == "top_k=3"
    )
    assert (
        format_changed_params(
            {"features": ["bias_5", "ma20_slope"]}, defaults
        )
        == "因子=2项"
    )


def test_format_changed_params_tolerates_float_noise() -> None:
    defaults = default_backtest_params(_DemoStrategy)

    text = format_changed_params({"stop_loss_pct": 0.060000000001}, defaults)

    assert text == "默认"


def test_normalize_fee_keys_rejects_conflicting_stamp_aliases() -> None:
    """N-6/R-04: supplying conflicting stamp_duty and stamp_tax must raise ValueError."""
    from quantide.service.backtest_params import normalize_fee_keys

    folded = normalize_fee_keys({"stamp_tax": 0.002})
    assert folded == {"stamp_duty": 0.002}

    same = normalize_fee_keys({"stamp_duty": 0.002, "stamp_tax": 0.002})
    assert same == {"stamp_duty": 0.002}

    with pytest.raises(ValueError, match="stamp_duty"):
        normalize_fee_keys({"stamp_duty": 0.001, "stamp_tax": 0.002})


def test_conflicting_fee_aliases_raise_across_gate_runner_shadow_and_restore() -> None:
    """N-6/R-04: conflicting stamp_duty and stamp_tax raise ValueError everywhere."""
    import datetime as dt
    from types import SimpleNamespace

    from quantide.core.enums import BrokerKind, FrameType
    from quantide.service import strategy_gate
    from quantide.service.runner import BacktestRunner
    from quantide.service.runtime_state import _restore_paper_fees
    from quantide.service.shadow_broker import ShadowBroker

    class _Strategy:
        __name__ = "ConflictFeeStrategy"
        BAR_INTERVAL = "1d"

        @staticmethod
        def default_config():
            return {}

    bad_cfg = {"stamp_duty": 0.001, "stamp_tax": 0.002}
    with pytest.raises(ValueError, match="stamp_duty"):
        strategy_gate.canonical_config(_Strategy, bad_cfg)
    with pytest.raises(ValueError, match="stamp_duty"):
        BacktestRunner()._init_backtest(
            strategy_cls=_Strategy,
            config=dict(bad_cfg),
            start_date=dt.date(2024, 1, 2),
            end_date=dt.date(2024, 1, 10),
            frame_type=FrameType.DAY,
            initial_cash=100_000,
            portfolio_id="pf-conflict",
            db_path=None,
            save_logs=False,
        )
    with pytest.raises(ValueError, match="stamp_duty"):
        ShadowBroker(
            portfolio_id="pf-shadow-conflict",
            principal=100_000.0,
            config=dict(bad_cfg),
            trade_date=dt.date(2024, 1, 2),
        )
    with pytest.raises(ValueError, match="stamp_duty"):
        _restore_paper_fees(
            BrokerKind.SIMULATION.value,
            SimpleNamespace(port=SimpleNamespace(apply_fee_config=lambda **kw: None)),
            {"config": dict(bad_cfg)},
        )


def test_stamp_tax_alias_unifies_runner_shadow_gate_paper_and_restart(monkeypatch) -> None:
    """N-6/R-04: stamp_tax and stamp_duty yield identical fees on every execution path."""
    import datetime as dt
    import threading
    from types import SimpleNamespace

    from quantide.core.enums import BrokerKind, FrameType
    from quantide.service import strategy_gate
    from quantide.service.runner import BacktestRunner
    from quantide.service.runtime_models import BacktestRun
    from quantide.service.runtime_state import _restore_paper_fees
    from quantide.service.shadow_broker import ShadowBroker
    from quantide.service.strategy_runtime import StrategyRuntimeManager

    class _FakeBroker:
        captured: dict[str, object] = {}

        def __init__(self, **kwargs):
            _FakeBroker.captured = dict(kwargs)

    monkeypatch.setattr("quantide.service.runner.BacktestBroker", _FakeBroker)
    monkeypatch.setattr("quantide.service.runner.record_backtest_log", lambda **kw: None)
    monkeypatch.setattr(
        "quantide.service.runner.calendar",
        SimpleNamespace(
            replace_time=lambda d, h, m: dt.datetime(d.year, d.month, d.day, h, m),
            day_shift=lambda d, n: d,
        ),
    )

    class _Strategy:
        __name__ = "UnifiedFeeStrategy"
        BAR_INTERVAL = "1d"

        def __init__(self, broker, config):
            self.broker = broker
            self.config = config

        @staticmethod
        def default_config():
            return {}

    for cfg in ({"stamp_tax": 0.002}, {"stamp_duty": 0.002}):
        _FakeBroker.captured = {}
        BacktestRunner()._init_backtest(
            strategy_cls=_Strategy,
            config=dict(cfg),
            start_date=dt.date(2024, 1, 2),
            end_date=dt.date(2024, 1, 10),
            frame_type=FrameType.DAY,
            initial_cash=100_000,
            portfolio_id="pf-fee",
            db_path=None,
            save_logs=False,
        )
        assert _FakeBroker.captured["stamp_duty"] == pytest.approx(0.002)

        shadow = ShadowBroker(
            portfolio_id="pf-shadow",
            principal=100_000.0,
            config=dict(cfg),
            trade_date=dt.date(2024, 1, 2),
        )
        assert shadow._stamp_tax == pytest.approx(0.002)

        assert strategy_gate.execution_spec_for(_Strategy, cfg)["stamp_duty"] == pytest.approx(0.002)

        restored_fees: dict[str, object] = {}
        fake_port = SimpleNamespace(apply_fee_config=lambda **kw: restored_fees.update(kw))
        _restore_paper_fees(
            BrokerKind.SIMULATION.value,
            SimpleNamespace(port=fake_port),
            {"config": dict(cfg)},
        )
        assert restored_fees["stamp_tax"] == pytest.approx(0.002)

    default_restored: dict[str, object] = {}
    _restore_paper_fees(
        BrokerKind.SIMULATION.value,
        SimpleNamespace(port=SimpleNamespace(apply_fee_config=lambda **kw: default_restored.update(kw))),
        {"config": {}},
    )
    assert default_restored["stamp_tax"] == pytest.approx(5e-4)

    monkeypatch.setattr(strategy_gate, "require_backtest_paper_gate", lambda *a, **k: None)
    monkeypatch.setattr(threading, "Thread", type("_T", (), {"__init__": lambda *a, **k: None, "start": lambda self: None}))
    paper_captured: dict[str, object] = {}
    monkeypatch.setattr(
        "quantide.service.strategy_runtime.PaperBroker.create",
        classmethod(lambda cls, **kw: paper_captured.update(kw) or SimpleNamespace(avail=0)),
    )
    monkeypatch.setattr(
        "quantide.service.strategy_runtime.register_port_backed_broker",
        lambda **kw: SimpleNamespace(),
    )
    mgr = StrategyRuntimeManager()
    mgr._state_file = lambda: "/tmp/unused_n6_state.json"
    mgr._save_specs = lambda: None
    mgr._runtime = SimpleNamespace(
        registry=SimpleNamespace(), adapters=SimpleNamespace(), market_data=SimpleNamespace()
    )
    mgr._backtest_history["bt-n6"] = BacktestRun(
        runtime_id="backtest:bt-n6",
        portfolio_id="bt-n6",
        strategy_name="UnifiedFeeStrategy",
        config={"stamp_tax": 0.002},
        interval="1d",
        start_date="2024-01-02",
        end_date="2024-01-10",
        initial_cash=100_000.0,
        status="finished",
    )
    runtime = mgr.deploy_to_paper(
        portfolio_id="bt-n6",
        principal=100_000.0,
        registry=mgr._runtime.registry,
        market_data=mgr._runtime.market_data,
    )
    assert paper_captured["stamp_tax"] == pytest.approx(0.002)
    assert "stamp_tax" not in mgr._runtime_specs[runtime.runtime_id]["config"]
    assert mgr._runtime_specs[runtime.runtime_id]["config"]["stamp_duty"] == pytest.approx(0.002)


def test_default_backtest_params_lightgbm_30m_includes_minute_and_default_daily_factors() -> None:
    """N-2: LightGBM30mStrategy default params must include its 5 30m + 5 default 1d factors."""
    from quantide.factors.minute_factors import MINUTE_FACTOR_IDS
    from quantide.strategies.example._ml_intraday import DEFAULT_DAILY_FEATURES
    from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy

    defaults = default_backtest_params(LightGBM30mStrategy)

    assert set(defaults["features"]) == set(MINUTE_FACTOR_IDS) | set(DEFAULT_DAILY_FEATURES)
    assert len(defaults["features"]) == len(MINUTE_FACTOR_IDS) + len(DEFAULT_DAILY_FEATURES)
