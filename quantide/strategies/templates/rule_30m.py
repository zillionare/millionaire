"""30-minute rule template: moving-average cross with a volume filter.

This is the moving-average logic the built-in 30-minute strategy used before it
became a machine-learning strategy, rewritten as a plain rule strategy so it
lives in the AI workbench template catalogue instead of pretending to be a
model.  It trades only closed bars, sells only what T+1 makes
sellable at the signal bar, and never repeats a pending order.
"""

from __future__ import annotations

import datetime
from typing import Any

import polars as pl

from quantide.core.enums import FrameType
from quantide.core.strategy import BaseStrategy
from quantide.strategies.templates._pending import has_pending_order


class Rule30mStrategy(BaseStrategy):
    """30 分钟均线择时模板：快线上穿慢线且放量时买入，下穿时卖出可卖数量。"""

    BAR_INTERVAL = "30m"
    STRATEGY_ID = "Rule30mStrategy"
    VERSION = "1.0.0"
    DISPLAY_NAME = "30 分钟均线择时模板"
    fill_mode = "next_open"
    REQUIRED_DATASETS = ("bars:30m",)
    PARAMS: dict[str, Any] = {
        "symbols": ["000001.SZ"],
        "fast": 4,
        "slow": 12,
        "volume_ratio": 1.2,
        "invest": 100_000,
        "slippage": 0.001,
    }

    @staticmethod
    def default_config() -> dict[str, Any]:
        return dict(Rule30mStrategy.PARAMS)

    def __init__(self, broker: Any, config: dict[str, Any] | None = None) -> None:
        super().__init__(broker, {**self.default_config(), **(config or {})})
        symbols = self.config.get("symbols") or ["000001.SZ"]
        if isinstance(symbols, str):
            symbols = [symbols]
        self.symbols = tuple(str(asset) for asset in symbols)
        self.fast = max(2, int(self.config.get("fast", 4)))
        self.slow = max(self.fast + 1, int(self.config.get("slow", 12)))
        self.volume_ratio = max(0.0, float(self.config.get("volume_ratio", 1.2)))
        self.invest_amount = float(self.config.get("invest", 100_000))
        self.completed_bars = 0

    async def init(self) -> None:
        self.log(f"Rule30mStrategy initialized for {len(self.symbols)} assets")

    async def on_bar(self, tm: datetime.datetime) -> None:
        """Decide on each closed 30-minute bar; forming bars never trigger."""
        self._data_missing = False
        for asset in self.symbols:
            bars = self.get_bars(
                asset,
                count=self.slow + 2,
                end_dt=tm,
                frame_type=FrameType.MIN30,
                include_forming_bar=False,
            )
            if bars is None or bars.is_empty() or len(bars) < self.slow + 1:
                continue
            if bars["date"].max() != tm.replace(tzinfo=None):
                self._data_missing = True
                self.log(f"{asset} 缺少 {tm} 已闭合行情，跳过旧槽")
                continue
            self.completed_bars += 1
            await self._maybe_trade(asset, bars, tm)

    async def _maybe_trade(self, asset: str, bars: pl.DataFrame, tm: datetime.datetime) -> None:
        if has_pending_order(self.broker, asset):
            return
        frame = bars.sort("date")
        closes = frame["close"].cast(pl.Float64).to_list()
        direction = self._cross_direction(closes)
        if direction == 0:
            return
        position = (getattr(self.broker, "positions", None) or {}).get(asset)
        shares, sellable = _holdings(position)
        volumes = frame["volume"].cast(pl.Float64).to_list()
        if direction > 0 and shares <= 0 and self._volume_confirms(volumes):
            await self.broker.buy_amount(asset, self.invest_amount, price=0, order_time=tm)
        elif direction < 0 and sellable > 0:
            await self.broker.sell(asset, sellable, price=0, order_time=tm)

    def _cross_direction(self, closes: list[float]) -> int:
        """Return +1 on a golden cross, -1 on a death cross, 0 otherwise."""
        fast_now = _mean(closes[-self.fast :])
        fast_prev = _mean(closes[-self.fast - 1 : -1])
        slow_now = _mean(closes[-self.slow :])
        slow_prev = _mean(closes[-self.slow - 1 : -1])
        if fast_now is None or fast_prev is None or slow_now is None or slow_prev is None:
            return 0
        if fast_prev <= slow_prev and fast_now > slow_now:
            return 1
        if fast_prev >= slow_prev and fast_now < slow_now:
            return -1
        return 0

    def _volume_confirms(self, volumes: list[float]) -> bool:
        """Require the last bar's volume to exceed the prior average by the ratio."""
        prior = volumes[-(self.fast + 1) : -1]
        if not prior:
            return True
        baseline = sum(prior) / len(prior)
        if baseline <= 0:
            return True
        return volumes[-1] >= baseline * self.volume_ratio


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _holdings(position: Any | None) -> tuple[float, float]:
    """Return (shares, sellable) so T+1 availability is read once."""
    if position is None:
        return 0.0, 0.0
    return float(getattr(position, "shares", 0) or 0), float(getattr(position, "avail", 0) or 0)


__all__ = ["Rule30mStrategy"]
