import datetime
from pathlib import Path

import pytest

from quantide.core.enums import BrokerKind
from quantide.service.strategy_runtime import StrategyRuntime, StrategyRuntimeManager


@pytest.fixture(autouse=True)
def isolate_runtime_state_file(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(
        StrategyRuntimeManager,
        "_state_file",
        lambda self: tmp_path / "strategy_runtimes.json",
    )


def test_strategy_runtime_manager_extract_symbols():
    manager = StrategyRuntimeManager()
    assert manager._extract_symbols({"symbol": "000001.SZ"}) == ["000001.SZ"]
    assert manager._extract_symbols({"assets": ["000001.SZ", "000002.SZ"]}) == [
        "000001.SZ",
        "000002.SZ",
    ]
    assert manager._extract_symbols({"signal_asset": "000004.SZ"}) == ["000004.SZ"]
    assert manager._extract_symbols({}) == []


def test_strategy_runtime_manager_backtest_runtime_lifecycle():
    manager = StrategyRuntimeManager()
    manager.create_backtest_runtime(
        portfolio_id="p1",
        strategy_name="DemoStrategy",
        config={"symbol": "000001.SZ"},
        interval="1d",
        start_date="2024-01-01",
        end_date="2024-01-31",
        initial_cash=1000000,
    )
    run = manager.get_backtest_run("p1")
    assert run is not None
    assert run.status == "running"
    manager.complete_backtest_runtime("p1")
    run2 = manager.get_backtest_run("p1")
    assert run2 is not None
    assert run2.status == "finished"


def test_strategy_runtime_manager_save_and_load_specs(tmp_path: Path):
    manager = StrategyRuntimeManager()
    manager._state_file = lambda: tmp_path / "strategy_runtimes.json"
    manager._runtime_specs = {
        "paper:p1:s1": {
            "runtime_id": "paper:p1:s1",
            "mode": "paper",
            "strategy_name": "DemoStrategy",
            "strategy_id": "s1",
            "portfolio_id": "p1",
            "account_kind": "sim",
            "status": "stopped",
            "config": {"symbol": "000001.SZ"},
            "symbols": ["000001.SZ"],
            "principal": 1000000,
            "interval": "1m",
        }
    }
    manager._save_specs()

    manager2 = StrategyRuntimeManager()
    manager2._state_file = lambda: tmp_path / "strategy_runtimes.json"
    manager2._load_specs()
    assert "paper:p1:s1" in manager2._runtime_specs
    assert manager2._runtime_specs["paper:p1:s1"]["status"] == "stopped"


def test_strategy_runtime_manager_persists_block_state_and_risk_events(tmp_path: Path):
    manager = StrategyRuntimeManager()
    manager._state_file = lambda: tmp_path / "strategy_runtimes.json"
    manager._account_runtimes["live:gateway"] = StrategyRuntime(
        runtime_id="live:gateway",
        mode="live",
        strategy_name="",
        strategy_id="",
        portfolio_id="gateway",
        account_kind="gateway",
        status="idle",
        config={},
    )
    manager._strategy_runtimes["live:gateway:demo-1"] = StrategyRuntime(
        runtime_id="live:gateway:demo-1",
        mode="live",
        strategy_name="DemoStrategy",
        strategy_id="demo-1",
        portfolio_id="gateway",
        account_kind="gateway",
        status="running",
        config={},
    )
    manager._runtime_specs["live:gateway:demo-1"] = {
        "runtime_id": "live:gateway:demo-1",
        "mode": "live",
        "strategy_name": "DemoStrategy",
        "strategy_id": "demo-1",
        "portfolio_id": "gateway",
        "account_kind": "gateway",
        "status": "running",
        "config": {},
        "symbols": [],
        "principal": 0,
        "interval": "1m",
    }

    manager.block_account("live:gateway", reason="max drawdown")
    manager.block_strategy("live:gateway:demo-1", reason="manual circuit break")

    manager2 = StrategyRuntimeManager()
    manager2._state_file = lambda: tmp_path / "strategy_runtimes.json"
    manager2._load_specs()

    assert manager2._blocked_accounts["live:gateway"]["reason"] == "max drawdown"
    assert manager2._blocked_strategies["live:gateway:demo-1"]["reason"] == "manual circuit break"
    assert any(event["title"] == "账户已封锁" for event in manager2.list_risk_events())
    assert any(event["title"] == "策略已封锁" for event in manager2.list_risk_events())


def test_strategy_runtime_manager_restart_recovery_skips_blocked_specs(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(
        "quantide.service.runtime_state.supports_live_trading", lambda: True
    )
    manager = StrategyRuntimeManager()
    manager._state_file = lambda: tmp_path / "strategy_runtimes.json"
    manager._runtime_specs = {
        "live:gateway:demo-1": {
            "runtime_id": "live:gateway:demo-1",
            "mode": "live",
            "strategy_name": "DemoStrategy",
            "strategy_id": "demo-1",
            "portfolio_id": "gateway",
            "account_kind": "gateway",
            "status": "running",
            "config": {},
            "symbols": [],
            "principal": 0,
            "interval": "1m",
        }
    }
    manager._blocked_strategies = {
        "live:gateway:demo-1": {
            "target_id": "live:gateway:demo-1",
            "reason": "manual hold",
            "updated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        }
    }

    manager._restore_persisted_runtimes()

    spec = manager._runtime_specs["live:gateway:demo-1"]
    assert spec["status"] == "blocked"
    assert spec["block_scope"] == "strategy"
    assert any(event["title"] == "仿真未能自动恢复运行：仍在风控封锁中" for event in manager.list_risk_events())


def test_strategy_runtime_manager_backtest_deployment_modes_only_reports_active_runtime():
    manager = StrategyRuntimeManager()
    manager._strategy_runtimes["paper:acct:demo-1"] = StrategyRuntime(
        runtime_id="paper:acct:demo-1",
        mode="paper",
        strategy_name="DemoStrategy",
        strategy_id="demo-1",
        portfolio_id="paper-acct",
        account_kind="sim",
        status="running",
        config={},
        source_backtest_portfolio_id="bt-1",
    )
    manager._strategy_runtimes["live:gateway:demo-2"] = StrategyRuntime(
        runtime_id="live:gateway:demo-2",
        mode="live",
        strategy_name="DemoStrategy",
        strategy_id="demo-2",
        portfolio_id="gateway",
        account_kind="gateway",
        status="stopped",
        config={},
        source_backtest_portfolio_id="bt-1",
    )

    result = manager.backtest_deployment_modes("bt-1")

    assert "paper" in result
    assert "live" not in result
    assert result["paper"]["source_backtest_portfolio_id"] == "bt-1"


def test_apply_live_broker_config_wires_cheat_off_to_wrapper():
    """#45 followup: 启动 live runtime 时必须把 cheat_on_close 等参数注入 broker wrapper.

    回归 #45 review (Aaron): 原 set_strategy_runtime_config 从未被调用,
    生产路径上 _strategy_cheat_on_close 永远默认 True, deferred_orders 分支死代码.
    """
    manager = StrategyRuntimeManager()

    class _SpyWrapper:
        def __init__(self):
            self.calls: list[dict] = []

        def set_strategy_runtime_config(self, **kwargs):
            self.calls.append(kwargs)

    spy = _SpyWrapper()
    runtime = StrategyRuntime(
        runtime_id="live:gateway:demo",
        mode="live",
        strategy_name="DemoStrategy",
        strategy_id="demo",
        portfolio_id="gateway",
        account_kind=BrokerKind.QMT.value,
        status="running",
        config={
            "cheat_on_close": False,
            "live_execution_window": "post_auction",
            "live_execution_slippage": 0.005,
        },
        broker=spy,
    )
    manager._apply_live_broker_config(runtime)

    assert len(spy.calls) == 1, (
        f"set_strategy_runtime_config 应被调一次, got {spy.calls}"
    )
    # ``cheat_on_close=False`` means "decide after the bar, execute next open".
    # The runtime's durable intent queue performs that delay, so the gateway's
    # legacy deferred queue must stay off (otherwise the order is deferred twice).
    assert spy.calls[0]["cheat_on_close"] is True
    assert spy.calls[0]["live_execution_window"] == "post_auction"
    assert spy.calls[0]["live_execution_slippage"] == 0.005


def test_apply_live_broker_config_defaults_when_strategy_omits_params():
    """#45 followup: 策略 config 不写 cheat_on_close 时, 默认 False (post-bar decision)."""
    manager = StrategyRuntimeManager()

    class _DemoStrategy:
        cheat_on_close = False

    from quantide.service import strategy_runtime as _rt_mod
    monkey = _rt_mod.strategy_loader
    original = monkey.load_from_cache
    monkey.load_from_cache = lambda: {"DemoStrategy": _DemoStrategy}
    try:
        class _SpyWrapper:
            def __init__(self):
                self.calls: list[dict] = []

            def set_strategy_runtime_config(self, **kwargs):
                self.calls.append(kwargs)

        spy = _SpyWrapper()
        runtime = StrategyRuntime(
            runtime_id="live:gateway:demo2",
            mode="live",
            strategy_name="DemoStrategy",
            strategy_id="demo2",
            portfolio_id="gateway",
            account_kind=BrokerKind.QMT.value,
            status="running",
            config={"symbol": "000001.SZ"},
            broker=spy,
        )
        manager._apply_live_broker_config(runtime)

        # No close-mode declaration means next-open, which is queued by the
        # runtime rather than by the gateway's own deferred queue.
        assert spy.calls[0]["cheat_on_close"] is True
        assert spy.calls[0]["live_execution_window"] == "auction"
        assert spy.calls[0]["live_execution_slippage"] == 0.001
    finally:
        monkey.load_from_cache = original


def test_apply_live_broker_config_reads_class_attribute_when_config_omits(monkeypatch):
    """#45 followup2: 策略类有 cheat_on_close=True 类属性, config 没写时必须读到 True.

    回归 #45 review (Aaron d1a96e8): 旧实现 hard-code config.get default=False,
    把类属性默认 cheat_on_close=True 的策略强制改成 deferred-order 路径, 违反 #46 契约.
    """
    manager = StrategyRuntimeManager()

    class _DemoStrategy:
        cheat_on_close = True

    from quantide.service import strategy_runtime as _rt_mod
    monkeypatch.setattr(
        _rt_mod.strategy_loader, "load_from_cache",
        lambda: {"DemoStrategy": _DemoStrategy},
    )

    class _SpyWrapper:
        def __init__(self):
            self.calls: list[dict] = []

        def set_strategy_runtime_config(self, **kwargs):
            self.calls.append(kwargs)

    spy = _SpyWrapper()
    runtime = StrategyRuntime(
        runtime_id="live:gateway:demo3",
        mode="live",
        strategy_name="DemoStrategy",
        strategy_id="demo3",
        portfolio_id="gateway",
        account_kind=BrokerKind.QMT.value,
        status="running",
        config={"symbol": "000001.SZ"},
        broker=spy,
    )
    manager._apply_live_broker_config(runtime)

    assert spy.calls[0]["cheat_on_close"] is True, (
        f"类属性 cheat_on_close=True 必须生效, got {spy.calls[0]}"
    )


def test_create_backtest_runtime_persists_cheat_metadata(tmp_path: Path):
    """#49 followup: cheat_on_close + cheat_on_close_time 进入 runtime_specs 持久化文件."""
    manager = StrategyRuntimeManager()
    manager._state_file = lambda: tmp_path / "strategy_runtimes.json"
    manager.create_backtest_runtime(
        portfolio_id="p1",
        strategy_name="DemoStrategy",
        config={"symbol": "000001.SZ", "cheat_on_close": True},
        interval="1d",
        start_date="2024-01-01",
        end_date="2024-01-31",
        initial_cash=1000000,
    )

    manager2 = StrategyRuntimeManager()
    manager2._state_file = lambda: tmp_path / "strategy_runtimes.json"
    manager2._load_specs()
    spec = manager2._runtime_specs.get("backtest:p1")
    assert spec is not None, "runtime_specs 应持久化 backtest:p1"
    assert spec.get("cheat_on_close") is True
    assert spec.get("cheat_on_close_time") == "14:57"
    # D-47: the persisted record carries n alongside the resolved instant.
    assert spec.get("cheat_on_close_lead_minutes") == 3


def test_create_backtest_runtime_persists_preset_id(tmp_path: Path):
    """The gate re-checks the same preset a backtest was launched with."""
    manager = StrategyRuntimeManager()
    manager._state_file = lambda: tmp_path / "strategy_runtimes.json"
    manager.create_backtest_runtime(
        portfolio_id="p-preset",
        strategy_name="DemoStrategy",
        config={"symbol": "000001.SZ"},
        interval="1d",
        start_date="2024-01-01",
        end_date="2024-01-31",
        initial_cash=1000000,
        preset_id="example:demo",
    )

    spec = manager._runtime_specs.get("backtest:p-preset")
    assert spec is not None, "runtime_specs 应持久化 backtest:p-preset"
    assert spec.get("preset_id") == "example:demo"


def test_resolve_backtest_run_restores_cheat_from_persisted_specs(tmp_path: Path):
    """#49 followup: restart-time _resolve_backtest_run must restore cheat fields.

    The runtime must read from the persisted specs, not from the strategy class
    attribute or the current settings.cheat_on_close_time.
    """
    manager = StrategyRuntimeManager()
    manager._state_file = lambda: tmp_path / "strategy_runtimes.json"
    manager._runtime_specs = {
        "backtest:bt-historic": {
            "runtime_id": "backtest:bt-historic",
            "mode": "backtest",
            "strategy_name": "DualMAStrategy",
            "strategy_id": "s-historic",
            "portfolio_id": "bt-historic",
            "account_kind": "bt",
            "status": "finished",
            "config": {"symbol": "000001.SZ", "cheat_on_close": True},
            "cheat_on_close": True,
            "cheat_on_close_time": "14:30",
            "interval": "1d",
        }
    }
    manager._save_specs()

    class _FakePortfolio:
        name = "DualMAStrategy"
        start = "2024-01-01"
        end = "2024-01-31"

    manager2 = StrategyRuntimeManager()
    manager2._state_file = lambda: tmp_path / "strategy_runtimes.json"
    manager2._load_specs()

    from quantide.service import strategy_runtime as _rt_mod
    monkeypatch_mod = pytest.MonkeyPatch()
    monkeypatch_mod.setattr(
        "quantide.config.settings.get_cheat_on_close_lead_minutes", lambda: 3
    )
    manager2.get_backtest_run = lambda pid: None  # type: ignore[assignment]
    monkeypatch_obj = _rt_mod.db
    original_get_portfolio = monkeypatch_obj.get_portfolio

    def _fake_get_portfolio(pid):
        if pid == "bt-historic":
            return _FakePortfolio()
        return original_get_portfolio(pid)

    monkeypatch_obj.get_portfolio = _fake_get_portfolio  # type: ignore[assignment]
    try:
        run = manager2._resolve_backtest_run("bt-historic")
        assert run.cheat_on_close is True
        assert run.cheat_on_close_time == "14:30", (
            f"应从持久化 specs 恢复 14:30, got {run.cheat_on_close_time!r}"
        )
    finally:
        monkeypatch_obj.get_portfolio = original_get_portfolio  # type: ignore[assignment]
        monkeypatch_mod.undo()


def test_strategy_loop_live_wires_broker_config_and_uses_real_time(monkeypatch):
    """#46 / #45 integration: live runtime must invoke _apply_live_broker_config.

    on_bar uses datetime.now() (real time), not the 9:30/14:57 control clock.
    Only the backtest runner has the 9:30 vs 14:57 choice. The rebuttal against
    part of the #46 review: paper/live bar trigger time is real time.
    """
    from quantide.core.enums import FrameType
    from quantide.service import strategy_runtime as _rt_mod

    class _DemoStrategy:
        def __init__(self, broker, config):
            self.broker = broker
            self.config = config
            self.interval = "1d"
            self.on_bar_calls: list = []

        async def init(self):
            pass

        async def on_start(self):
            self._on_start_tm = None

        async def on_bar(self, tm) -> None:
            self.on_bar_calls.append((tm, self.interval))
            self.broker._spy_stop = True
            raise RuntimeError("stop loop")

        async def on_stop(self):
            pass

    class _SpyBroker:
        def __init__(self):
            self.set_strategy_runtime_config_called: list[dict] = []
            self.set_clock_calls: list = []

        def set_strategy_runtime_config(self, **kwargs):
            self.set_strategy_runtime_config_called.append(kwargs)

        def set_clock(self, tm):
            self.set_clock_calls.append(tm)

    spy = _SpyBroker()
    monkeypatch.setattr(_rt_mod.strategy_loader, "load_from_cache",
                        lambda: {"DemoStrategy": _DemoStrategy})

    manager = _rt_mod.StrategyRuntimeManager()
    runtime = _rt_mod.StrategyRuntime(
        runtime_id="live:gateway:demo",
        mode="live",
        strategy_name="DemoStrategy",
        strategy_id="demo",
        portfolio_id="gateway",
        account_kind="gateway",
        status="running",
        # Close mode runs ``on_bar`` directly on each tick; next-open would wait
        # for the post-close decision window and never fire in this loop test.
        config={
            "cheat_on_close": True,
            "live_execution_window": "auction",
            "live_execution_slippage": 0.001,
        },
        symbols=["000001.SZ"],
        stop_event=_rt_mod.threading.Event(),
        broker=spy,
    )

    async def _noop_sleep():
        pass

    strategy_holder: dict = {}

    original_strategy_cls = _DemoStrategy
    wrapped_cls = type(
        "WrappedDemoStrategy",
        (original_strategy_cls,),
        {
            "__init__": lambda self, broker, config: (
                original_strategy_cls.__init__(self, broker, config),
                strategy_holder.update({"instance": self}),
            )[-1],
        },
    )

    with monkeypatch.context() as m:
        # The production close-mode path requires a fresh realtime quote batch.
        # This unit test exercises runtime wiring with a broker stub, so provide
        # the explicit freshness precondition instead of starting the feed.
        m.setattr(
            "quantide.service.runtime_quotes.RuntimeQuotes.live_quotes_fresh",
            lambda *_args, **_kwargs: True,
        )
        async def _direct_close(self, now):
            await self._run_direct(now)

        m.setattr(
            "quantide.service.strategy_session.StrategySession._daily_close_window_signal",
            _direct_close,
        )
        m.setattr(
            _rt_mod.strategy_loader,
            "load_from_cache",
            lambda: {"DemoStrategy": wrapped_cls},
        )
        m.setattr(_rt_mod.asyncio, "sleep", lambda *_a, **_kw: _noop_sleep())

        async def _run_loop():
            await manager._strategy_loop(runtime, "1d", market_data=None)

        _rt_mod.asyncio.run(_run_loop())

    assert len(spy.set_strategy_runtime_config_called) == 1, (
        f"live loop 必须先调 set_strategy_runtime_config, got {spy.set_strategy_runtime_config_called}"
    )
    # Next-open is queued by the runtime's durable intent queue, so the gateway's
    # own deferred queue stays off and the order is not delayed twice.
    assert spy.set_strategy_runtime_config_called[0]["cheat_on_close"] is True

    strategy_instance = strategy_holder["instance"]
    assert len(strategy_instance.on_bar_calls) == 1, (
        f"应触发一次 on_bar, got {len(strategy_instance.on_bar_calls)} calls"
    )
    bar_tm, frame_value = strategy_instance.on_bar_calls[0]
    # SC-04: ``on_bar`` only receives ``tm``; the frame is exposed via
    # ``strategy.interval`` (see ``strategy_runtime``'s live loop).
    assert frame_value == FrameType.DAY.value
    delta = abs((bar_tm - _rt_mod.market_now()).total_seconds())
    assert delta < 5, (
        f"live loop 的 bar_tm 应是 real time (now), 偏差 {delta:.1f}s"
    )
    assert runtime.status == "failed"
    assert runtime.error == "stop loop"


def test_resolve_backtest_run_loads_specs_lazily_and_restores_principal(tmp_path: Path, monkeypatch):
    """Standalone CLI processes resolve specs from disk even without bootstrap_from_runtime."""
    from types import SimpleNamespace

    from quantide.service import strategy_runtime as _rt_mod

    state_file = tmp_path / "strategy_runtimes.json"
    writer = StrategyRuntimeManager()
    writer._state_file = lambda: state_file
    writer._runtime_specs = {
        "backtest:bt-lazy": {
            "runtime_id": "backtest:bt-lazy",
            "mode": "backtest",
            "strategy_name": "DualMAStrategy",
            "portfolio_id": "bt-lazy",
            "account_kind": "bt",
            "status": "finished",
            "config": {"symbol": "600036.SH", "fast": 3, "slow": 10, "fill_mode": "next_open"},
            "principal": 350000.0,
            "interval": "1d",
        }
    }
    writer._save_specs()

    reader = StrategyRuntimeManager()
    reader._state_file = lambda: state_file
    portfolio = SimpleNamespace(
        name="DualMAStrategy", start="2024-06-03", end="2024-08-30", info=""
    )
    monkeypatch.setattr(_rt_mod.db, "get_portfolio", lambda pid: portfolio if pid == "bt-lazy" else None)

    run = reader._resolve_backtest_run("bt-lazy")
    assert run.initial_cash == 350000.0
    assert run.config["symbol"] == "600036.SH"
    assert run.config["fill_mode"] == "next_open"


def test_resolve_backtest_run_restores_class_declared_cheat_on_close(
    tmp_path: Path, monkeypatch
):
    """N-10: spec restoration passes loaded strategy_cls to resolve_execution."""
    from types import SimpleNamespace

    from quantide.service import strategy_runtime as _rt_mod

    class _ClassCheat:
        BAR_INTERVAL = "1d"
        cheat_on_close = True
        cheat_on_close_lead_minutes = 5

    state_file = tmp_path / "strategy_runtimes.json"
    writer = StrategyRuntimeManager()
    writer._state_file = lambda: state_file
    writer._runtime_specs = {
        "backtest:bt-cls": {
            "runtime_id": "backtest:bt-cls",
            "mode": "backtest",
            "strategy_name": "ClassCheatStrategy",
            "portfolio_id": "bt-cls",
            "account_kind": "bt",
            "status": "finished",
            "config": {"symbol": "000001.SZ"},
            "interval": "1d",
        }
    }
    writer._save_specs()

    reader = StrategyRuntimeManager()
    reader._state_file = lambda: state_file
    portfolio = SimpleNamespace(
        name="ClassCheatStrategy", start="2024-06-03", end="2024-08-30", info=""
    )
    monkeypatch.setattr(_rt_mod.db, "get_portfolio", lambda pid: portfolio)
    monkeypatch.setattr(
        _rt_mod.strategy_loader,
        "load_from_cache",
        lambda: {"ClassCheatStrategy": _ClassCheat},
    )

    run = reader._resolve_backtest_run("bt-cls")
    assert run.cheat_on_close is True
    assert run.cheat_on_close_time == "14:55"
    assert run.config == {"symbol": "000001.SZ"}


@pytest.mark.parametrize("fill_mode", ["next_open", "cheat_on_close"])
def test_restored_backtest_keeps_identical_gate_fingerprint(
    tmp_path: Path, monkeypatch, fill_mode: str
):
    """N-3: backtest restore does not inject cheat_on_close_lead_minutes or flip STALE."""
    from types import SimpleNamespace

    from quantide.service import strategy_gate as gate_mod
    from quantide.service import strategy_runtime as _rt_mod
    from quantide.service.strategy_wind_tunnel import (
        declaration_from_class,
        scope_fingerprint,
    )
    from quantide.strategies.example.dual_ma import DualMAStrategy

    state_file = tmp_path / "strategy_runtimes.json"
    writer = StrategyRuntimeManager()
    writer._state_file = lambda: state_file
    portfolio_id = f"bt-{fill_mode}"
    in_mem_run = writer.create_backtest_runtime(
        portfolio_id=portfolio_id,
        strategy_name="DualMAStrategy",
        config={"symbol": "000001.SZ", "fill_mode": fill_mode},
        interval="1d",
        start_date="2024-01-02",
        end_date="2024-03-29",
        initial_cash=100_000.0,
    )

    reader = StrategyRuntimeManager()
    reader._state_file = lambda: state_file
    portfolio = SimpleNamespace(
        name="DualMAStrategy", start="2024-01-02", end="2024-03-29", info=""
    )
    monkeypatch.setattr(_rt_mod.db, "get_portfolio", lambda pid: portfolio)
    monkeypatch.setattr(
        _rt_mod.strategy_loader,
        "load_from_cache",
        lambda: {"DualMAStrategy": DualMAStrategy},
    )

    restored = reader._resolve_backtest_run(portfolio_id)
    assert "cheat_on_close_lead_minutes" not in restored.config

    in_mem_cfg = gate_mod.config_for_run(DualMAStrategy, in_mem_run)
    restored_cfg = gate_mod.config_for_run(DualMAStrategy, restored)
    assert in_mem_cfg == restored_cfg

    fake_frames = SimpleNamespace(
        snapshot=SimpleNamespace(
            window_start=datetime.date(2024, 1, 2),
            end=datetime.date(2024, 3, 29),
            digest="local-daily:fixed",
        )
    )
    decl = declaration_from_class(DualMAStrategy)
    fp_in_mem = scope_fingerprint(
        decl,
        gate_mod.scope_for_local(DualMAStrategy, in_mem_cfg, fake_frames, preset_id=None),
    )
    fp_restored = scope_fingerprint(
        decl,
        gate_mod.scope_for_local(DualMAStrategy, restored_cfg, fake_frames, preset_id=None),
    )
    assert fp_in_mem == fp_restored

    fp_with_zero_lead = scope_fingerprint(
        decl,
        gate_mod.scope_for_local(
            DualMAStrategy,
            {"symbol": "000001.SZ", "fill_mode": "next_open"},
            fake_frames,
            preset_id=None,
        ),
    )
    fp_next_open_injected = scope_fingerprint(
        decl,
        gate_mod.scope_for_local(
            DualMAStrategy,
            {
                "symbol": "000001.SZ",
                "fill_mode": "next_open",
                "cheat_on_close_lead_minutes": 0,
            },
            fake_frames,
            preset_id=None,
        ),
    )
    assert fp_with_zero_lead == fp_next_open_injected


def test_concurrent_start_strategy_runtime_executes_once(tmp_path: Path, monkeypatch):
    """N-5: concurrent start_strategy_runtime calls hold lock across gate and start."""
    import threading
    import time

    manager = StrategyRuntimeManager()
    manager._state_file = lambda: tmp_path / "strategy_runtimes.json"
    runtime_id = "paper:p-n5:demo"
    manager._runtime_specs[runtime_id] = {
        "runtime_id": runtime_id,
        "mode": "paper",
        "strategy_name": "DemoStrategy",
        "strategy_id": "demo",
        "portfolio_id": "p-n5",
        "source_backtest_portfolio_id": "bt-n5",
        "account_kind": "sim",
        "status": "stopped",
        "config": {"symbol": "000001.SZ"},
        "interval": "1d",
        "principal": 100_000.0,
    }

    start_calls: list[str] = []
    entry_barrier = threading.Barrier(2)

    def _slow_start_from_spec(spec):
        start_calls.append(spec["runtime_id"])
        time.sleep(0.08)
        rt = StrategyRuntime(
            runtime_id=runtime_id,
            mode="paper",
            strategy_name="DemoStrategy",
            strategy_id="demo",
            portfolio_id="p-n5",
            account_kind="sim",
            status="running",
            config=dict(spec.get("config") or {}),
            source_backtest_portfolio_id="bt-n5",
        )
        with manager._lock:
            manager._strategy_runtimes[runtime_id] = rt
        return rt

    monkeypatch.setattr(manager, "_start_from_spec", _slow_start_from_spec)

    results: list[StrategyRuntime] = []
    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            entry_barrier.wait(timeout=2)
            results.append(manager.start_strategy_runtime(runtime_id))
        except BaseException as exc:  # pragma: no cover - surfaced by assertions
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert not errors
    assert len(start_calls) == 1
    assert len(results) == 2
    assert results[0] is results[1]
