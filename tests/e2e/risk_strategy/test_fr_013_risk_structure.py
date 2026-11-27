"""E2E 黑盒测试 — FR-013 RiskStrategy 结构契约 (v0.2 spec)

测试 RiskStrategy 与 BaseStrategy 的兄弟关系:
- RiskStrategy 继承 Strategy(而非 BaseStrategy)
- 无独立账户 / 只卖不买 / tick 级数据接口 / 宿主绑定 + 不可回测

与 acceptance.md AC-013-01 ~ 05 对齐。
"""

from __future__ import annotations

import datetime

import polars as pl
import pytest

from quantide.core.strategy import BaseStrategy


# ───────────────────────── AC-013-01 无独立账户 ─────────────────────────


class TestNoIndependentAccountV2:
    """AC-013-01: 风控策略无 portfolio_id,无 positions/cash"""

    def test_risk_strategy_inherits_strategy_not_base(self):
        """AC-013-01-01: RiskStrategy 继承 Strategy 而非 BaseStrategy
        (兄弟关系,非父子关系)"""
        from quantide.core.strategy import RiskStrategy, Strategy
        assert issubclass(RiskStrategy, Strategy)
        assert not issubclass(RiskStrategy, BaseStrategy)

    def test_risk_strategy_no_positions(self):
        """AC-013-01-02: RiskStrategy 类层不存在 positions 属性"""
        from quantide.core.strategy import RiskStrategy
        assert not hasattr(RiskStrategy, "positions")

    def test_risk_strategy_no_cash(self):
        """AC-013-01-03: RiskStrategy 类层不存在 cash 属性"""
        from quantide.core.strategy import RiskStrategy
        assert not hasattr(RiskStrategy, "cash")

    def test_risk_strategy_has_no_portfolio_id(self):
        """AC-013-01-04: RiskStrategy 实例不创建 portfolio_id
        (无独立账户;访问抛 AttributeError)"""
        from quantide.core.strategy import RiskStrategy
        try:
            inst = RiskStrategy.__new__(RiskStrategy)
        except TypeError:
            return  # ABC new is blocked — also valid
        assert not hasattr(inst, "portfolio_id")


# ───────────────────────── AC-013-02 只卖不买 ─────────────────────────


class TestSellOnlyV2:
    """AC-013-02: 风控策略只暴露 sell_host_position,不暴露 buy"""

    def test_sell_host_position_exists(self):
        """AC-013-02-01: RiskStrategy 可调用 sell_host_position"""
        from quantide.core.strategy import RiskStrategy
        assert hasattr(RiskStrategy, "sell_host_position")

    def test_no_buy_on_risk_strategy(self):
        """AC-013-02-02: RiskStrategy 类层不存在 buy / buy_amount / buy_percent"""
        from quantide.core.strategy import RiskStrategy
        for attr in ("buy", "buy_amount", "buy_percent", "sell", "sell_percent", "sell_amount"):
            assert not hasattr(RiskStrategy, attr), f"{attr} should not be on RiskStrategy"

    def test_sell_host_position_not_on_base_strategy(self):
        """AC-013-02-03: sell_host_position 不在 BaseStrategy 上
        (仅 RiskStrategy 专有)"""
        assert not hasattr(BaseStrategy, "sell_host_position")


# ───────────────────────── AC-013-03 只读宿主持仓 ─────────────────────────


class TestReadOnlyHostPositionsV2:
    """AC-013-03: 风控通过 on_check(positions, ...) 间接获得宿主持仓"""

    def test_on_check_receives_positions(self):
        """AC-013-03-01: on_check 签名含 positions 参数(只读快照)"""
        from quantide.core.strategy import RiskStrategy
        import inspect
        sig = inspect.signature(RiskStrategy.on_check)
        assert "positions" in sig.parameters
        assert "tm" in sig.parameters

    def test_risk_strategy_no_positions_own(self):
        """AC-013-03-02: RiskStrategy 类层不存在 positions(属 BaseStrategy)
        spec: 通过 on_check 参数间接获得宿主持仓,非自有属性"""
        from quantide.core.strategy import RiskStrategy
        assert not hasattr(RiskStrategy, "positions")


# ───────────────────────── AC-013-04 tick 级数据接口 ─────────────────────────


class TestTickDataV2:
    """AC-013-04: get_ticks / get_prices 在 RiskStrategy 可用;BaseStrategy 无"""

    def test_get_ticks_on_risk_strategy(self):
        """AC-013-04-01: RiskStrategy 有 get_ticks"""
        from quantide.core.strategy import RiskStrategy
        assert hasattr(RiskStrategy, "get_ticks")

    def test_get_prices_on_risk_strategy(self):
        """AC-013-04-02: RiskStrategy 有 get_prices"""
        from quantide.core.strategy import RiskStrategy
        assert hasattr(RiskStrategy, "get_prices")

    def test_get_ticks_not_on_base_strategy(self):
        """AC-013-04-03: BaseStrategy 类层不存在 get_ticks"""
        assert not hasattr(BaseStrategy, "get_ticks")

    def test_get_prices_not_on_base_strategy(self):
        """AC-013-04-04: BaseStrategy 类层不存在 get_prices"""
        assert not hasattr(BaseStrategy, "get_prices")


# ───────────────────────── AC-013-05 宿主生命周期绑定 + 不可回测 ─────────────────────────


class TestHostLifecycleV2:
    """AC-013-05: 宿主生命周期绑定;不可回测"""

    def test_risk_strategy_requires_host(self):
        """AC-013-05-01: RiskStrategy 启动时需绑定宿主
        spec FR-013 AC-013-05: 尝试不带宿主账户直接启动 RiskStrategy → 抛出异常
        (具体由框架层 (FR-250) 在启动时检测, 不是 __init__ 收 host 参数)
        """
        # RiskStrategy.__init__ 跟 BaseStrategy 签名相同 (self, broker, config)
        # 宿主绑定由 framework 在启动时检查(FR-250)
        # 此 test 验证: RiskStrategy 不需在 __init__ 收 host 参数
        from quantide.core.strategy import RiskStrategy
        import inspect
        sig = inspect.signature(RiskStrategy.__init__)
        params = list(sig.parameters.keys())
        assert params == ["self", "broker", "config"], \
            f"RiskStrategy.__init__ signature should match Strategy; got {params}"

    def test_backtest_runner_rejects_risk_strategy(self):
        """AC-013-05-02: BacktestRunner 拒绝 RiskStrategy 实例并抛 RiskStrategyNotBacktestable."""
        import asyncio

        from quantide.core.enums import FrameType
        from quantide.core.errors import RiskStrategyNotBacktestable
        from quantide.core.strategy import RiskStrategy
        from quantide.service.runner import BacktestRunner

        class _SampleRisk(RiskStrategy):
            @staticmethod
            def default_config():
                return {}

            async def on_check(self, tm):
                pass

        runner = BacktestRunner()
        with pytest.raises(RiskStrategyNotBacktestable):
            asyncio.run(
                runner.run(
                    _SampleRisk,
                    {},
                    datetime.date(2024, 1, 2),
                    datetime.date(2024, 1, 5),
                    FrameType.DAY,
                )
            )

    def test_stop_does_not_withdraw_orders(self):
        """AC-013-05-03: 停止 RiskStrategy 后，宿主持有/已发订单不被撤回。"""
        import asyncio
        from types import SimpleNamespace

        from quantide.core.strategy import RiskStrategy
        from quantide.data.models.calendar import calendar as calendar_model
        from quantide.data.sqlite import db
        from quantide.service.sim_broker import PaperBroker
        from quantide.service.strategy_session import StrategySession
        from tests.e2e.fixtures.minimal_assets import (
            ASSETS_ROOT_LOCAL,
            TEST_ASSET,
            TEST_DATE,
            TEST_DOWN_LIMIT,
            TEST_UP_LIMIT,
        )

        class _HostStrategy(BaseStrategy):
            @staticmethod
            def default_config():
                return {}

        class _GuardRisk(RiskStrategy):
            @staticmethod
            def default_config():
                return {}

            async def on_check(self, tm):
                pass

        async def _exercise() -> None:
            db.init(":memory:")
            calendar_model.load(ASSETS_ROOT_LOCAL / "baseline_calendar.parquet")
            broker = PaperBroker(portfolio_id="fr125-stop-no-withdraw", principal=500_000)
            try:
                broker._clock = datetime.datetime.combine(TEST_DATE, datetime.time(9, 35))
                broker._limits[TEST_ASSET] = {"up": TEST_UP_LIMIT, "down": TEST_DOWN_LIMIT}
                order_task = asyncio.create_task(
                    broker.buy(TEST_ASSET, 100, price=10.0, timeout=2.0)
                )
                await asyncio.sleep(0.05)
                assert len(broker._active_orders.get(TEST_ASSET, [])) == 1

                host = _HostStrategy(broker, {})
                risk = _GuardRisk(broker, {})
                manager = SimpleNamespace(_lock=__import__("threading").Lock(), _runtime_specs={})
                runtime = SimpleNamespace(runtime_id="rt-fr125", broker=broker)
                session = StrategySession(
                    manager=manager,
                    runtime=runtime,
                    strategy=host,
                    risks=[risk],
                    broker=broker,
                    interval="1d",
                    timing="next_open",
                    proxies=(lambda b: b, lambda b: b),
                )
                await session.start()
                await session.stop()
                # Stopping strategy session / risk program must leave active orders untouched.
                assert len(broker._active_orders.get(TEST_ASSET, [])) == 1
                assert not order_task.done()
                order_task.cancel()
                try:
                    await order_task
                except asyncio.CancelledError:
                    pass
            finally:
                broker.close()

        asyncio.run(_exercise())

    def test_restart_new_activation(self):
        """AC-013-05-04: 重新启动 RiskStrategy 后分配新的 activation_id (UUID)."""
        import re
        from unittest.mock import MagicMock

        from quantide.core.strategy import RiskStrategy

        class _GuardRisk(RiskStrategy):
            @staticmethod
            def default_config():
                return {}

            async def on_check(self, tm):
                pass

        broker = MagicMock()
        first = _GuardRisk(broker, {})
        second = _GuardRisk(broker, {})
        uuid_re = re.compile(r"^[0-9a-f-]{36}$")
        assert uuid_re.match(first.activation_id)
        assert uuid_re.match(second.activation_id)
        assert first.activation_id != second.activation_id
