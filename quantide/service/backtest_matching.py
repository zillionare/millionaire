"""Backtest minute matching, limit eligibility and causal valuation.

Kept beside :mod:`quantide.service.backtest_orders` so the matching rules stay
small enough for the production file budget while the day/minute accounting
code keeps one responsibility.
"""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
import polars as pl

from quantide.core.enums import BidType, OrderSide
from quantide.core.errors import (
    InsufficientCash,
    LimitPrice,
    MarketLimitRejection,
    NoDataForMatch,
    PriceNotMeet,
)
from quantide.data.models import Trade

if TYPE_CHECKING:
    from quantide.data.models import Order


class BacktestMatching:
    """Minute matching, limit eligibility and the fill's causal mark price."""

    if TYPE_CHECKING:
        _match_level: Literal["day", "minute"]
        _minute_bars: Any
        _active_fill_timing: str
        _bar_liquidity_used: dict[tuple[str, datetime.datetime], float]
        _cash: float
        _portfolio_name: str
        #: Shared with ``BacktestOrders``; declared loosely to avoid duplicating
        #: its full protocol signature in two production modules.
        _log: Any

        def _apply_slippage(self, price: float, side: OrderSide) -> float: ...
        def _clamp_fill_to_limit(self, order: Order, price: float, side: OrderSide) -> float: ...
        def _minute_fill_price(
            self,
            order: Order,
            mean_price: float,
            side: OrderSide,
            up_limit: float,
            down_limit: float,
        ) -> float: ...
        def _day_fill_prices(
            self, order: Order, row: dict[str, Any], side: OrderSide, limit: float
        ) -> tuple[float, float]: ...
        def _calc_fee(self, amount: float, side: OrderSide) -> float: ...
        def _cap_minute_buy_shares(
            self, order: Order, cash_price: float, shares: float
        ) -> float: ...
        def _execute_trade(
            self,
            order: Order,
            price: float,
            close: float,
            tm: datetime.datetime | None = None,
            shares: float | None = None,
            liquidity: list[tuple[datetime.datetime, float]] | None = None,
        ) -> Trade: ...

    def _fill_price_for(
        self,
        order: Order,
        bars: pl.DataFrame,
        side: OrderSide,
        limit: float,
        fill_timing: str,
    ) -> float:
        """Resolve the fill price for a matched bar.

        A next-open order fills at the bar's visible ``open`` plus modelled
        slippage; it may never be gated by that bar's later ``close``.  A close
        fill keeps the existing day/minute rules, which already read an
        already-closed bar.
        """
        if fill_timing == "next_open" and "open" in bars.columns:
            base = float(bars.row(0, named=True)["open"])
            return self._next_open_fill_price(order, base, side, limit)
        return self._day_or_minute_fill_price(order, bars, side, limit)

    def _next_open_fill_price(
        self, order: Order, base: float, side: OrderSide, limit: float
    ) -> float:
        """Apply slippage and the daily limit band to a next-open reference."""
        match_price = self._apply_slippage(base, side)
        is_buy = side == OrderSide.BUY
        label = "涨" if is_buy else "跌"
        if limit <= 0:
            self._log(
                "WARNING",
                f"资产 {order.asset} 缺少{label}停价数据，拒绝成交",
                dt=order.tm,
            )
            raise LimitPrice(order.asset, base)
        if (is_buy and base >= limit) or (not is_buy and base <= limit):
            self._log(
                "WARNING",
                f"资产 {order.asset} 在开盘处于{label}停，无法成交",
                dt=order.tm,
            )
            raise MarketLimitRejection(order.asset, base)
        if (is_buy and match_price > limit) or (not is_buy and match_price < limit):
            self._log(
                "WARNING",
                (f"资产 {order.asset} 滑点后价格 {match_price} 超过{label}停价 {limit}，无法成交"),
                dt=order.tm,
            )
            raise MarketLimitRejection(order.asset, match_price)
        return self._clamp_fill_to_limit(order, match_price, side)

    def _day_or_minute_fill_price(
        self, order: Order, bars: pl.DataFrame, side: OrderSide, limit: float
    ) -> float:
        """Resolve the close-fill price using the existing day/minute rules."""
        row = bars.row(0, named=True)
        if self._match_level == "minute":
            return self._minute_fill_price(
                order,
                float(row.get("price", row.get("close", 0.0)) or 0.0),
                side,
                limit if side == OrderSide.BUY else 0.0,
                limit if side == OrderSide.SELL else 0.0,
            )
        _, match_price = self._day_fill_prices(order, row, side, limit)
        return self._clamp_fill_to_limit(order, match_price, side)

    def _valuation_price(self, fill_price: float, close: float, fill_timing: str) -> float:
        """Pick the price a fill may mark a holding at without future data.

        A next-open fill happens at the open, before the session's final close
        exists, so it marks at its own fill price.  A close fill is priced from
        an already-closed bar and may keep that bar's close.
        """
        if fill_timing == "next_open":
            return fill_price
        return close

    def _match_bid_day(self, order: Order, bars: pl.DataFrame) -> Trade:
        """日线撮合逻辑：不考虑成交量，直接全额成交

        Args:
            order: 订单
            bars: 日线行情数据

        Raises:
            InsufficientCash: 资金不足

        """
        row = bars.row(0, named=True)

        up_limit = row.get("up_limit", 0.0)
        bid_price = order.price
        fill_timing = str(getattr(self, "_active_fill_timing", "")).lower()

        base_price, match_price = self._day_fill_prices(
            order, row, OrderSide.BUY, float(up_limit or 0.0)
        )

        if bid_price > 0 and bid_price < base_price:
            self._log(
                "WARNING",
                f"资产 {order.asset} 委托价 {bid_price} 低于撮合价 {base_price}，无法成交",
                dt=order.tm,
            )
            raise PriceNotMeet(order.asset, bid_price, base_price)

        fill_price = self._fill_price_for(
            order, bars, OrderSide.BUY, float(up_limit or 0.0), fill_timing
        )
        # Reserve cash against the worst price this order may actually fill at.
        cash_price = max(bid_price, fill_price)
        estimated_amount = order.shares * cash_price
        required_cash = estimated_amount + self._calc_fee(estimated_amount, OrderSide.BUY)
        if required_cash > self._cash:
            self._log(
                "INFO",
                (
                    "委买失败："
                    f"{order.asset}"
                    ", 资金("
                    f"{self._cash:.2f}"
                    ")不足以按价格 "
                    f"{cash_price:.2f}"
                    " 购买 "
                    f"{order.shares}"
                    " 股。"
                ),
                dt=order.tm,
            )
            raise InsufficientCash(self._portfolio_name, required_cash, self._cash)

        valuation = self._valuation_price(fill_price, float(row["close"]), fill_timing)
        return self._execute_trade(order, fill_price, close=valuation)

    def _match_bid_minute(self, order: Order, bars: pl.DataFrame) -> Trade:
        """分钟线撮合逻辑：按成交量匹配，并计算出成交均价

        Args:
            order: 订单
            bars: 分钟线行情数据

        Returns:
            成交数量、均价和完成时间
        """
        # feed 保证返回的 bars 一定有数据，否则返回 None
        row = bars.row(0, named=True)
        up_limit = row.get("up_limit", 0.0)
        if up_limit <= 0:
            self._log(
                "WARNING",
                f"资产 {order.asset} 缺少涨停价数据，拒绝成交",
                dt=order.tm,
            )
            raise LimitPrice(order.asset, float(row.get("close", 0.0) or 0.0))

        fill_timing = str(getattr(self, "_active_fill_timing", "")).lower()

        bars = self._remove_for_bid(bars, order.price, up_limit)

        if bars.is_empty():
            raise NoDataForMatch(order.asset, order.tm)

        # A minute buy may only spend cash it has; cap the request before the
        # volume budget is consumed so an overdraw cannot be booked (BT4).  A
        # market order's ``price`` is the up-limit band, not a limit to reserve,
        # so it references the visible matched price; a fixed order reserves at
        # its own limit or the visible price, whichever is higher.
        visible = float(bars.row(0, named=True)["price"])
        reference = (
            visible if order.bid_type == BidType.MARKET else max(float(order.price), visible)
        )
        wanted = self._cap_minute_buy_shares(order, reference, order.shares)
        mean_price, filled, tm, planned = self._match_shares(bars, wanted, order.asset)

        if filled == 0:
            raise NoDataForMatch(order.asset, order.tm)

        fill_price = self._minute_fill_price(order, mean_price, OrderSide.BUY, up_limit, 0.0)
        return self._execute_trade(
            order,
            fill_price,
            close=self._valuation_price(
                fill_price, float(bars.row(-1, named=True)["close"]), fill_timing
            ),
            tm=tm,
            shares=filled,
            liquidity=planned,
        )

    def _match_ask_day(self, order: Order, bars: pl.DataFrame) -> Trade:
        """日线卖出撮合逻辑"""
        row = bars.row(0, named=True)

        down_limit = row.get("down_limit", 0.0)
        ask_price = order.price or down_limit
        fill_timing = str(getattr(self, "_active_fill_timing", "")).lower()

        base_price, match_price = self._day_fill_prices(
            order, row, OrderSide.SELL, float(down_limit or 0.0)
        )

        if ask_price > 0 and ask_price > base_price:
            self._log(
                "WARNING",
                f"资产 {order.asset} 委托价 {ask_price} 高于撮合价 {match_price}，无法成交",
                dt=order.tm,
            )
            raise PriceNotMeet(order.asset, ask_price, base_price)

        fill_price = self._fill_price_for(
            order, bars, OrderSide.SELL, float(down_limit or 0.0), fill_timing
        )
        valuation = self._valuation_price(fill_price, float(row["close"]), fill_timing)
        return self._execute_trade(order, fill_price, close=valuation)

    def _match_ask_minute(self, order: Order, bars: pl.DataFrame) -> Trade:
        """分钟线撮合逻辑：按成交量匹配"""
        # feed 保证返回的 bars 一定有数据，否则返回 None
        row = bars.row(0, named=True)
        down_limit = row.get("down_limit", 0.0)
        if down_limit <= 0:
            self._log(
                "WARNING",
                f"资产 {order.asset} 缺少跌停价数据，拒绝成交",
                dt=order.tm,
            )
            raise LimitPrice(order.asset, float(row.get("close", 0.0) or 0.0))

        fill_timing = str(getattr(self, "_active_fill_timing", "")).lower()

        bars = self._remove_for_ask(bars, order.price, down_limit)
        if bars.is_empty():
            raise NoDataForMatch(order.asset, order.tm)

        mean_price, filled, tm, planned = self._match_shares(bars, order.shares, order.asset)

        if filled == 0:
            raise NoDataForMatch(order.asset, order.tm)

        fill_price = self._minute_fill_price(order, mean_price, OrderSide.SELL, 0.0, down_limit)
        return self._execute_trade(
            order,
            fill_price,
            close=self._valuation_price(
                fill_price, float(bars.row(-1, named=True)["close"]), fill_timing
            ),
            tm=tm,
            shares=filled,
            liquidity=planned,
        )

    def _available_liquidity(
        self, volumes: np.ndarray, times: list[datetime.datetime], asset: str | None
    ) -> np.ndarray:
        """Subtract shares already taken from each bar's shared budget (BT6)."""
        if asset is None:
            return volumes
        used = self._bar_liquidity_used
        return np.array(
            [
                max(0.0, float(vol) - used.get((asset, tm), 0.0))
                for vol, tm in zip(volumes, times, strict=True)
            ]
        )

    def _consume_liquidity(
        self,
        consumed: np.ndarray,
        times: list[datetime.datetime],
        asset: str | None,
        last_index: int,
    ) -> None:
        """Record the shares this fill took from each ``(asset, bar)`` budget."""
        if asset is None:
            return
        for vol, tm in zip(consumed, times[: last_index + 1], strict=True):
            key = (asset, tm)
            self._bar_liquidity_used[key] = self._bar_liquidity_used.get(key, 0.0) + float(vol)

    def _match_shares(
        self, bars: pl.DataFrame, shares: float, asset: str | None = None
    ) -> tuple[float, float, datetime.datetime, list[tuple[datetime.datetime, float]]]:
        """对分钟线匹配成交量，返回均价，filled、最后匹配时间及待记预算。

        The volume on a bar is a per-account budget, not a fresh pool for each
        order: shares already taken by an earlier order on the same
        ``(asset, bar)`` are subtracted before this order may use the rest
        (BT6).  This method only *plans* the consumption: it returns the
        per-bar shares this fill would take so the caller can commit them after
        the trade and ledger write succeed.  A fill that is later refused by a
        limit/slippage/cash check or an injected write failure therefore never
        leaks budget, and a retry in the same bar sees the full volume again
        (BT6/BT8).  ``asset=None`` keeps the historical single-order behaviour
        for direct callers that do not own a budget.

        Args:
            bars (pl.DataFrame): 已移除掉无法匹配的分钟线的数据
            shares (float): 要匹配的股数
            asset: 标的代码，用于共享同一 bar 的流动性预算

        Returns:
            均价、filled、最后成交时间、以及 (bar 时间, 消耗股数) 列表
        """
        # 来自 zillionare-backtesting
        prices = bars["price"].to_numpy()
        # volume 是手数，转换成股数，以便与 shares 比较
        volumes = bars["volume"].to_numpy() * 100
        times = bars["tm"].to_list()

        available = self._available_liquidity(volumes, times, asset)
        if available.sum() <= 0:
            return 0.0, 0.0, times[-1], []

        last_index, filled, consumed = self._fill_slice(available, shares)
        money = sum(prices[: last_index + 1] * consumed)
        mean_price = money / filled if filled else 0.0
        planned = (
            []
            if asset is None
            else [
                (tm, float(vol)) for tm, vol in zip(times[: last_index + 1], consumed, strict=True)
            ]
        )
        return mean_price, filled, times[last_index], planned

    @staticmethod
    def _fill_slice(available: np.ndarray, shares: float) -> tuple[int, float, np.ndarray]:
        """Return the last bar index, filled shares and per-bar consumed shares."""
        cum_v = np.cumsum(available)
        where_total_filled = np.argwhere(cum_v >= shares)
        last_index = (
            len(available) - 1 if len(where_total_filled) == 0 else int(np.min(where_total_filled))
        )
        # 也许到当天结束，都没有足够的股票；最后一周期只成交剩余部分。
        filled = min(float(cum_v[last_index]), shares)
        consumed = available[: last_index + 1].copy()
        consumed[-1] = filled - float(np.sum(consumed[:-1]))
        return last_index, filled, consumed

    def _remove_for_bid(
        self, bars: pl.DataFrame, bid_price: float, up_limit: float
    ) -> pl.DataFrame:
        """分钟线买入：只要 bar 未“完全封死”在涨停，就允许成交。

        - ``low < up_limit`` 表示该 bar 内曾出现低于涨停价的价格；
        - 成交价仍使用 bar 价格（若收在涨停，即按涨停价成交）；
        - 全天/整段完全封死（``low >= up_limit``）的 bar 不参与撮合。

        限价可成交性用执行时点已知的价格判定：``next_open`` 只能看该 bar
        的开盘价，收盘撮合才可使用已闭合 bar 的收盘价。否则开盘限价单会
        由开盘之后才发生的收盘价决定成败。
        """
        reference = "open" if self._is_next_open_fill() else "close"
        return bars.filter(
            (pl.col("low") < up_limit)
            & (pl.col(reference) <= bid_price)
            & (pl.col("volume").is_not_null())
            & (pl.col("volume") > 0)
        )

    def _remove_for_ask(
        self, bars: pl.DataFrame, ask_price: float, down_limit: float
    ) -> pl.DataFrame:
        """分钟线卖出：只要 bar 未“完全封死”在跌停，就允许成交。

        - ``high > down_limit`` 表示该 bar 内曾出现高于跌停价的价格；
        - 成交价仍使用 bar 价格（若收在跌停，即按跌停价成交）。

        与买入对称：``next_open`` 使用开盘价判定限价，收盘撮合使用收盘价。
        """
        reference = "open" if self._is_next_open_fill() else "close"
        return bars.filter(
            (pl.col("high") > down_limit)
            & (pl.col(reference) >= ask_price)
            & (pl.col("volume").is_not_null())
            & (pl.col("volume") > 0)
        )

    def _is_next_open_fill(self) -> bool:
        """Whether the current match prices a queued next-open order."""
        return str(getattr(self, "_active_fill_timing", "")).lower() == "next_open"
