"""Daily multi-asset momentum rotation template.

Each closed daily bar ranks the pool by trailing return, buys the top-k that are
not held and sells holdings that dropped out, using the broker's next-open path
and never repeating an order already queued for the same asset.
"""

from __future__ import annotations

import datetime
from typing import Any

import polars as pl

from quantide.core.enums import FrameType
from quantide.core.strategy import BaseStrategy
from quantide.strategies.templates._pending import has_pending_order


class RuleRotationStrategy(BaseStrategy):
    """日线动量轮动模板：按近 N 日收益排序，持有前 k 名，掉出即卖出。"""

    BAR_INTERVAL = "1d"
    STRATEGY_ID = "RuleRotationStrategy"
    VERSION = "1.0.0"
    DISPLAY_NAME = "多标的动量轮动模板"
    fill_mode = "next_open"
    REQUIRED_DATASETS = ("bars:1d", "security_list", "st_status", "limit_price", "adj_factor")
    PARAMS: dict[str, Any] = {
        "pool": ["600519.SH", "000001.SZ", "600036.SH"],
        "top_k": 2,
        "lookback": 20,
        "invest": 100_000,
    }

    @staticmethod
    def default_config() -> dict[str, Any]:
        return dict(RuleRotationStrategy.PARAMS)

    def __init__(self, broker: Any, config: dict[str, Any] | None = None) -> None:
        super().__init__(broker, {**self.default_config(), **(config or {})})
        self.pool = tuple(str(asset) for asset in self.config.get("pool") or ())
        self.top_k = max(1, int(self.config.get("top_k", 2)))
        self.lookback = max(2, int(self.config.get("lookback", 20)))
        self.invest_amount = float(self.config.get("invest", 100_000))

    async def init(self) -> None:
        self.log(f"RuleRotationStrategy initialized for {len(self.pool)} assets")

    async def on_bar(self, tm: datetime.datetime) -> None:
        """Rank the pool at each closed daily bar and rebalance toward the top-k."""
        if not self.pool:
            return
        scores: list[tuple[float, str]] = []
        for asset in self.pool:
            bars = self.get_bars(
                asset,
                count=self.lookback + 1,
                end_dt=tm,
                frame_type=FrameType.DAY,
                include_forming_bar=False,
            )
            if bars is None or bars.is_empty() or len(bars) < self.lookback + 1:
                continue
            closes = bars.sort("date")["close"].cast(pl.Float64).to_list()
            first = closes[-self.lookback - 1]
            if first <= 0:
                continue
            scores.append((closes[-1] / first - 1.0, asset))
        if not scores:
            return
        scores.sort(key=lambda item: (-item[0], item[1]))
        targets = {asset for _, asset in scores[: self.top_k]}
        await self._rebalance(targets, tm)

    async def _rebalance(self, targets: set[str], tm: datetime.datetime) -> None:
        positions = getattr(self.broker, "positions", None) or {}
        for asset in self.pool:
            if has_pending_order(self.broker, asset):
                continue
            position = positions.get(asset)
            shares = float(getattr(position, "shares", 0) or 0) if position is not None else 0.0
            sellable = float(getattr(position, "avail", 0) or 0) if position is not None else 0.0
            if asset not in targets and sellable > 0:
                await self.broker.sell(asset, sellable, price=0, order_time=tm)
            elif asset in targets and shares <= 0:
                await self.broker.buy_amount(asset, self.invest_amount, price=0, order_time=tm)


__all__ = ["RuleRotationStrategy"]
