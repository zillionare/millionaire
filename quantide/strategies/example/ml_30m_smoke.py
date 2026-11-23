"""30 分钟 K 线短线示例策略：按已收盘 K 线做均线择时。

策略按已收盘的 30 分钟 K 线计算短期均线与动量信号，看涨买入、转弱卖出，
遵守 A 股 T+1 规则。它同时保留了策略生命周期烟雾验证所需的状态字段
（``completed_bars``、``last_score``）。
"""

from __future__ import annotations

import datetime
from typing import Any

import polars as pl

from quantide.core.enums import FrameType
from quantide.core.strategy import BaseStrategy

try:
    import lightgbm as lgb
except ImportError:  # pragma: no cover - exercised in minimal installations
    lgb = None  # type: ignore[assignment]


class LightGBM30mSmokeStrategy(BaseStrategy):
    """按已收盘 30 分钟 K 线计算短期快慢均线（默认 4 根与 12 根）。

    金叉买入、死叉卖出，并严格遵守 A 股 T+1 规则。
    """

    BAR_INTERVAL = "30m"
    STRATEGY_ID = "LightGBM30mSmokeStrategy"
    VERSION = "1.1.0"
    DISPLAY_NAME = "30 分钟短线择时"
    PARAMS: dict[str, Any] = {
        "symbols": ["000001.SZ"],
        "fast": 4,
        "slow": 12,
        "invest": 100000,
        "fill_mode": "next_open",
        "slippage": 0.001,
    }
    params = PARAMS

    @staticmethod
    def default_config() -> dict[str, Any]:
        return dict(LightGBM30mSmokeStrategy.PARAMS)

    def __init__(self, broker: Any, config: dict[str, Any] | None = None) -> None:
        super().__init__(broker, {**self.default_config(), **(config or {})})
        if lgb is None:
            raise RuntimeError(
                "LightGBM30mSmokeStrategy requires the lightgbm package; "
                "install the project's ml30m optional dependency before running it"
            )
        self.engine = "lightgbm"
        self.completed_bars = 0
        self.last_score: float | None = None
        self.fast_window = max(2, int(self.config.get("fast", 4)))
        self.slow_window = max(self.fast_window + 1, int(self.config.get("slow", 12)))
        self.invest_amount = float(self.config.get("invest", 100000))

    async def init(self) -> None:
        self.log("30m engine={} fast={} slow={}", self.engine, self.fast_window, self.slow_window)

    async def on_bar(self, tm: datetime.datetime) -> None:
        """按已收盘 30 分钟 K 线择时，不使用未完成的 forming bar。"""
        symbols = self.config.get("symbols") or self.config.get("universe") or []
        if isinstance(symbols, str):
            symbols = [symbols]
        for asset in symbols:
            bars = self.get_bars(
                str(asset),
                count=max(2, self.slow_window + 2),
                end_dt=tm,
                frame_type=FrameType.MIN30,
                include_forming_bar=False,
            )
            if bars is None or bars.is_empty() or len(bars) < 2:
                continue
            self.last_score = self._score(bars)
            self.completed_bars += 1
            if len(bars) >= self.slow_window + 2:
                await self._maybe_trade(str(asset), bars, tm)

    async def _maybe_trade(self, asset: str, bars: pl.DataFrame, tm: datetime.datetime) -> None:
        """快慢均线金叉买入、死叉卖出；不满足条件时保持仓位。"""
        # 次日开盘成交模式下，订单会排队到下一根 bar 开头才执行；在 flush
        # 之前持仓还没有变化，同一标的不能再重复挂单。
        if self._has_pending_order(asset):
            return
        closes = bars.sort("date")["close"].cast(pl.Float64).to_list()
        fast_series = self._moving_average(closes, self.fast_window)
        slow_series = self._moving_average(closes, self.slow_window)
        if len(fast_series) < 2 or len(slow_series) < 2:
            return
        prev_fast, curr_fast = fast_series[-2], fast_series[-1]
        prev_slow, curr_slow = slow_series[-2], slow_series[-1]
        if prev_fast is None or curr_fast is None or prev_slow is None or curr_slow is None:
            return
        position = self._position_for(asset)
        shares = float(getattr(position, "shares", 0) or 0) if position is not None else 0.0
        sellable = self._sellable_shares(position)
        if prev_fast <= prev_slow and curr_fast > curr_slow and shares <= 0:
            await self.broker.buy_amount(asset, self.invest_amount, price=0, order_time=tm)
            return
        if prev_fast >= prev_slow and curr_fast < curr_slow and sellable > 0:
            await self.broker.sell(asset, sellable, price=0, order_time=tm)

    def _position_for(self, asset: str) -> Any | None:
        positions = getattr(self.broker, "positions", None) or {}
        return positions.get(asset) if hasattr(positions, "get") else None

    @staticmethod
    def _sellable_shares(position: Any | None) -> float:
        """返回满足 A 股 T+1 的可卖数量。

        只要持仓对象声明了 ``avail``，就严格使用它；当日买入的仓位
        ``avail == 0`` 时不能回退到 ``shares``，否则会卖出锁定仓位并触发
        ``InsufficientPosition``。只有极简测试桩完全没有 ``avail`` 属性时才
        回退到 ``shares``。
        """
        if position is None:
            return 0.0
        available = getattr(position, "avail", None)
        if available is None:
            return max(0.0, float(getattr(position, "shares", 0) or 0))
        return max(0.0, float(available or 0))

    def _has_pending_order(self, asset: str) -> bool:
        """检查 next_open 代理队列中是否已有该标的的待执行订单。"""
        pending = getattr(self.broker, "pending", None)
        if not pending:
            return False
        for entry in pending:
            try:
                _method, args, kwargs = entry
            except (TypeError, ValueError):
                continue
            if args and str(args[0]) == asset:
                return True
            if kwargs.get("asset") == asset:
                return True
        return False

    @staticmethod
    def _moving_average(closes: list[float], window: int) -> list[float | None]:
        """返回每个位置上的简单移动平均值（不足窗口为 None）。"""
        values: list[float | None] = []
        running = 0.0
        for index, close in enumerate(closes):
            running += close
            if index >= window:
                running -= closes[index - window]
            values.append(running / window if index >= window - 1 else None)
        return values

    def _score(self, bars: pl.DataFrame) -> float:
        """Return a one-step LightGBM score."""
        closes = bars.sort("date")["close"].cast(pl.Float64).to_list()
        if self.engine == "lightgbm":
            # A tiny fixed model keeps this example lifecycle-focused while
            # still verifying the declared LightGBM dependency when available.
            model = lgb.LGBMRegressor(n_estimators=4, max_depth=2, learning_rate=0.1, verbosity=-1)
            model.fit([[0.0], [1.0]], [0.0, closes[-1] - closes[-2]])
            return float(model.predict([[1.0]])[0])
        raise RuntimeError(f"Unsupported model engine: {self.engine}")


__all__ = ["LightGBM30mSmokeStrategy"]
