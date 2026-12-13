"""Paper quote matching and atomic execution persistence."""

import datetime
import math
import time
from _thread import RLock
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from loguru import logger

from quantide.core.enums import (
    BidType,
    OrderSide,
    OrderStatus,
)
from quantide.core.ports.broker import ExecutionResult
from quantide.data.models import Asset, Order, Position, Trade
from quantide.data.sqlite import db
from quantide.service.fill_pricing import clamp_fill_to_limit, slipped_fill_price
from quantide.service.paper_open import opening_quote
from quantide.service.paper_support import exchange_naive, order_reservation, quote_moment
from quantide.service.paper_volume import VolumeWindow


class PaperMatching:
    """Paper quote matching and atomic execution persistence."""

    if TYPE_CHECKING:
        _lock: RLock
        _closed: bool
        _volume_windows: dict[str, VolumeWindow]

        def _refresh_quote_symbols(self) -> None: ...

        _cash: float
        _principal: float
        _commission: float
        _min_commission: float
        _transfer_fee: float
        _stamp_tax: float
        _slippage: float
        _last_mv_update_time: float
        _market_value_update_interval: float
        _order_trades: dict[str, list[Trade]]
        _positions: dict[str, Position]
        _active_orders: dict[str, list[Order]]

        @property
        def positions(self) -> list[Position]: ...
        @property
        def portfolio_id(self) -> str: ...
        def _get_today(self) -> datetime.date: ...
        def _now(self) -> datetime.datetime: ...
        def _settle_previous_sessions(self) -> None: ...
        def factors_ready(self, symbols: set[str]) -> bool: ...
        def _on_limit_update(self, data: dict[str, Any]) -> None: ...
        def _get_price_limits(self, asset: str) -> tuple[float, float]: ...
        def _in_auction(self, now: datetime.datetime | None = None) -> bool: ...
        def _auction_limit_price(self, price: float) -> float: ...
        def awake(self, event_id: Any, result: Any) -> None: ...

    def on_quote(self, data: dict[str, Any]) -> None:
        """Consume a market snapshot through the public replay boundary."""
        self._on_quote_update(data)

    def on_limit(self, data: dict[str, Any]) -> None:
        """Consume daily limits through the public replay boundary."""
        self._on_limit_update(data)

    def _on_quote_update(self, data: dict[str, Any]) -> None:
        """行情更新回调，执行撮合逻辑。

        本方法将在 MessageHub 线程中运行。更新持仓市值，并尝试撮合待处理订单。
        兼容发布者的 ``price`` 与网关的 ``lastPrice`` 两种键名。
        """
        data = self._normalize_quotes(data)
        try:
            with self._lock:
                if self._closed:
                    return
                self._settle_previous_sessions()
                if not self.factors_ready(set(self._active_orders)):
                    return
                self._update_positions_market_value(data)

                if not self._active_orders:
                    return

                traded_assets: set[str] = set()
                # 遍历所有待处理订单的资产
                # 使用 list() 复制 keys，因为可能会在迭代中修改字典
                for asset in list(self._active_orders.keys()):
                    if asset in data:
                        quote = data[asset]
                        execution_instant = self._quote_execution_instant(quote)
                        self._match_orders_for_asset(asset, quote, traded_assets, execution_instant)

                if traded_assets:
                    self._persist_updates(traded_assets)
                    self._refresh_quote_symbols()
        except Exception as e:
            logger.exception(e)

    def _quote_execution_instant(self, quote: dict[str, Any]) -> datetime.datetime:
        """Instant this snapshot executes at: its own stamp, else the broker clock.

        Publishers may stamp a quote with the instant it represents (``ts``),
        which can differ from the broker's simulated clock.  The stamp wins
        because it is the exchange time the fill actually happened at; without
        one, the broker's simulated/exchange clock is the only instant known.
        """
        return quote_moment(quote) or self._now()

    @staticmethod
    def _normalize_quotes(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """把不同来源的快照统一成 ``lastPrice`` 键。"""
        if not data:
            return {}
        normalized: dict[str, dict[str, Any]] = {}
        for asset, raw in data.items():
            if not isinstance(raw, dict):
                continue
            price = raw.get("lastPrice")
            if price is None:
                price = raw.get("price")
            if price is None:
                continue
            try:
                value = float(price)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(value) or value <= 0:
                continue
            item = dict(raw)
            item["lastPrice"] = value
            normalized[str(asset)] = item
        return normalized

    def _update_positions_market_value(self, data: dict[str, dict[str, Any]]) -> None:
        """更新内存中的持仓市值 (仅用于内存计算，不触发写库)。

        # todo: 如果存在性能问题，也许可以通过 polars 向量化操作来优化？这可能取决于有多少个资产
        """
        current_time = time.time()
        if current_time - self._last_mv_update_time < self._market_value_update_interval:
            return

        self._last_mv_update_time = current_time

        for asset, pos in self._positions.items():
            quote = data.get(asset)
            if quote:
                last_price = quote.get("lastPrice", 0)
                if last_price > 0:
                    pos.mv = pos.shares * last_price
                    pos.profit = pos.mv - (pos.shares * pos.price)

    def _match_opening_order(self, order: Order) -> None:
        """Match only this deferred order, never replay the open into the whole queue."""
        quote = opening_quote(order.asset)
        if quote is None:
            return
        capacity = self._volume_windows[order.asset].capacity(quote, opening=True)
        _, trade = self._try_match(order, quote, capacity, exchange_naive(order.tm))
        if trade is None:
            return
        self._handle_trade_execution(order, trade, order.asset, quote, set())
        if order.filled >= order.shares:
            queue = self._active_orders[order.asset]
            queue.remove(order)
            if not queue:
                del self._active_orders[order.asset]
            self._handle_order_completion(order)

    def _match_orders_for_asset(
        self,
        asset: str,
        quote: dict[str, Any],
        traded_assets: set[str],
        execution_instant: datetime.datetime | None = None,
    ) -> None:
        """撮合指定资产的订单。"""
        orders = self._active_orders[asset]
        if quote.get("volume") == 0:
            return
        remaining_shares = self._volume_windows[asset].capacity(quote)
        remaining_orders = []
        for order in orders:
            if remaining_shares <= 0:
                remaining_orders.append(order)
                continue

            matched_shares, trade = self._try_match(
                order,
                quote,
                available_shares_limit=remaining_shares,
                execution_instant=execution_instant,
            )

            if matched_shares > 0 and trade:
                remaining_shares -= matched_shares
                self._handle_trade_execution(order, trade, asset, quote, traded_assets)

                if order.filled >= order.shares:
                    self._handle_order_completion(order)
                else:
                    self._handle_order_partial(order)
                    remaining_orders.append(order)
            else:
                remaining_orders.append(order)

        if not remaining_orders:
            del self._active_orders[asset]
        else:
            self._active_orders[asset] = remaining_orders

    def _handle_trade_execution(
        self, order: Order, trade: Trade, asset: str, quote: dict[str, Any], traded_assets: set[str]
    ) -> None:
        """处理单次成交逻辑。"""
        before = (self._cash, deepcopy(self._positions), order.filled, order.status)
        window = self._volume_windows[asset]
        extra, available = order.extra, window.available
        try:
            order.filled += trade.shares
            order.status = (
                OrderStatus.SUCCEEDED if order.filled >= order.shares else OrderStatus.PART_SUCC
            )
            self._apply_trade_to_portfolio(trade)
            pos = self._positions.get(asset)
            if pos:
                pos.mv = pos.shares * quote["lastPrice"]
                pos.profit = pos.mv - pos.shares * pos.price
            snapshot = self._account_snapshot()
            window.allocate(order, quote, trade.shares)
            db.save_paper_execution(order, trade, snapshot, self.positions)
        except BaseException:
            self._cash, self._positions, order.filled, order.status = before
            order.extra, window.available = extra, available
            raise
        self._order_trades[order.qtoid].append(trade)
        traded_assets.add(asset)

    def _handle_order_completion(self, order: Order) -> None:
        """处理订单完全成交。"""
        order.status = OrderStatus.SUCCEEDED
        # 更新 Order 状态到 DB
        db.update_order(order.qtoid, status=order.status.value, filled=order.filled)

        # 唤醒等待的协程，返回所有成交记录
        all_trades = self._order_trades.pop(order.qtoid)
        self.awake(order.qtoid, ExecutionResult(qt_oid=order.qtoid, trades=all_trades))

    def _handle_order_partial(self, order: Order) -> None:
        """处理订单部分成交。"""
        order.status = OrderStatus.PART_SUCC
        # 更新 Order 状态到 DB
        db.update_order(order.qtoid, status=order.status.value, filled=order.filled)

    def _persist_updates(self, traded_assets: set[str]) -> None:
        """持久化持仓和资产信息。"""
        db.save_portfolio_snapshot(self._account_snapshot(), self.positions)

    def _account_snapshot(self) -> Asset:
        today = self._get_today()
        if not getattr(self, "_strict_factors", False):
            for position in self._positions.values():
                position.dt = today
        market_value = sum(position.mv for position in self._positions.values())
        return Asset(
            portfolio_id=self.portfolio_id,
            dt=today,
            principal=self._principal,
            cash=self._cash,
            frozen_cash=0,
            market_value=market_value,
            total=self._cash + market_value,
        )

    def _try_match(
        self,
        order: Order,
        quote: dict[str, Any],
        available_shares_limit: float = float("inf"),
        execution_instant: datetime.datetime | None = None,
    ) -> tuple[float, Trade | None]:
        """Check price eligibility, then create one fill bounded by the available quote volume.

        A fill executes at the snapshot's own instant.  A quote that carries an
        earlier instant than the order's submission is stale, and matching it
        would book a trade before the order existed; that attempt is skipped.
        """
        last_price = quote.get("lastPrice", 0)
        order_time = order.tm
        if isinstance(order_time, datetime.datetime) and order_time.date() > self._now().date():
            return 0.0, None
        fill_moment = self._fill_moment(order, execution_instant)
        if fill_moment is None:
            return 0.0, None
        if last_price <= 0 or not self._order_price_eligible(order, last_price):
            return 0.0, None
        if not self._auction_order_eligible(order, last_price, fill_moment):
            return 0.0, None

        match_price = (
            slipped_fill_price(last_price, order.side, self._slippage)
            if self._slippage > 0
            else last_price
        )
        # A slipped price that strictly crosses the known valid daily band is not
        # a printable fill, so this quote must not book a trade.  The order stays
        # live for later legal quotes; only this matching attempt is skipped.
        if self._slipped_crosses_daily_band(order, match_price):
            logger.warning(
                "资产 {} 滑点后价格 {} 越过日价格带，跳过本次撮合", order.asset, match_price
            )
            return 0.0, None
        # A fixed-limit fill must not print past the order's own limit, even
        # when tick rounding pushes the slipped price beyond it.  This is the
        # same clamp the backtest applies, so the two ends persist one price.
        match_price = clamp_fill_to_limit(order, match_price, order.side)
        matched = min(order.shares - order.filled, available_shares_limit)
        if order.side == OrderSide.SELL:
            pos = self._positions.get(order.asset)
            matched = min(matched, pos.avail, pos.shares) if pos else 0.0
        if matched <= 0:
            return 0.0, None
        fee = self._calculate_fee(match_price * matched, order.side)
        if order.side == OrderSide.BUY:
            matched = self._affordable_shares(order, match_price, matched, fee)
            if matched <= 0:
                return 0.0, None
            fee = self._calculate_fee(match_price * matched, order.side)
        trade = Trade(
            portfolio_id=self.portfolio_id,
            tid=f"t_{order.qtoid}_{int(order.filled + matched)}",
            qtoid=order.qtoid,
            foid="",
            asset=order.asset,
            shares=matched,
            price=match_price,
            amount=match_price * matched,
            tm=fill_moment,
            side=order.side,
            cid="",
            fee=fee,
        )
        return matched, trade

    def _fill_moment(
        self, order: Order, execution_instant: datetime.datetime | None
    ) -> datetime.datetime | None:
        """Return the instant a quote may execute this order, or ``None`` to skip it.

        Both the submission and the quote instant are normalized to naive
        exchange-local time before comparing: stripping ``tzinfo`` alone would
        compare a Shanghai 10:00 submission as 10:00 against a UTC-stamped
        02:00 quote (also 10:00 locally), letting an earlier quote through.
        Without a published instant the broker clock is the only known time, so
        an unstamped quote keeps the established clock semantics.
        """
        submitted = exchange_naive(order.tm) if isinstance(order.tm, datetime.datetime) else None
        moment = exchange_naive(execution_instant if execution_instant is not None else self._now())
        if moment is None:
            return None
        if submitted is not None and moment < submitted:
            return None
        return moment

    def _affordable_shares(self, order: Order, price: float, matched: float, fee: float) -> float:
        """Cap one buy fill at the cash this order may actually spend.

        Other working buy orders hold their own reservations back, so a fill
        can never consume cash those orders need.  This order's own cash is
        already net of its earlier fills, so it may spend everything left after
        the other reservations; a shortfall shrinks the fill rather than driving
        cash negative.  This guard is the last line even when a reservation was
        under-estimated (for example, several partial fills each paying the
        minimum commission).
        """
        budget = self._cash - self._other_reservations(order)
        if budget <= 0:
            return 0.0
        cost = price * matched + fee
        if cost <= budget + 1e-9:
            return matched
        affordable = int((budget - fee) / price / 100) * 100
        return float(max(0, min(matched, affordable)))

    def _other_reservations(self, order: Order) -> float:
        """Cash held by every other working order, excluding ``order`` itself.

        An order that already filled fully is skipped even if this quote's
        iteration still lists it: its cash has been spent, so counting its
        original reservation again would wrongly starve the next order.
        """
        total = 0.0
        for orders in self._active_orders.values():
            for other in orders:
                if other.qtoid == order.qtoid or other.side != OrderSide.BUY:
                    continue
                if float(other.filled) >= float(other.shares):
                    continue
                total += order_reservation(
                    other, self._order_trades.get(other.qtoid, []), self._fee_for
                )
        return total

    def _slipped_crosses_daily_band(self, order: Order, match_price: float) -> bool:
        """Whether a slipped price strictly crosses this side's known limit.

        Only a *strict* crossing is rejected, matching the backtest minute rule:
        a fill exactly at the limit is legitimate (the bar traded there).

        The check is per side, not "either limit unknown disables it": a buy is
        bounded only by ``up_limit`` and a sell only by ``down_limit``.  The
        opposite limit is irrelevant to the fill direction and is not consulted.
        If *this side's* limit is unknown (``<= 0``) that side is not enforceable
        and the quote falls through to the ordinary eligibility check — so a buy
        with a known ``up_limit`` but no ``down_limit`` is still capped at
        ``up_limit`` (and vice versa for a sell).  Only when the relevant limit
        is missing does behaviour match the pre-existing no-limit path.
        """
        down, up = self._get_price_limits(order.asset)
        if order.side == OrderSide.BUY:
            return up > 0 and match_price > up
        return down > 0 and match_price < down

    def _order_price_eligible(self, order: Order, price: float) -> bool:
        down, up = self._get_price_limits(order.asset)
        if order.side == OrderSide.BUY and up > 0 and price >= up:
            return False
        if order.side == OrderSide.SELL and down > 0 and price <= down:
            return False
        if order.bid_type != BidType.FIXED:
            return True
        return (order.side == OrderSide.BUY and order.price >= price) or (
            order.side == OrderSide.SELL and order.price <= price
        )

    def _auction_order_eligible(
        self, order: Order, price: float, now: datetime.datetime | None = None
    ) -> bool:
        if not self._in_auction(now if now is not None else self._now()):
            return True
        if order.side != OrderSide.BUY or order.price <= 0:
            return True
        _, up = self._get_price_limits(order.asset)
        at_up_limit = up > 0 and price >= up - 1e-9
        return at_up_limit or order.price >= self._auction_limit_price(price) - 1e-9

    def _calculate_fee(self, amount: float, side: OrderSide) -> float:
        """计算手续费 (FR-180).

        Args:
            amount: 成交金额
            side: 订单方向

        Returns:
            fee = 佣金 (max(5.0, amount * commission)) + 印花税 (仅卖方, amount * stamp_tax)
        """
        commission = max(self._min_commission, amount * self._commission)
        transfer = amount * self._transfer_fee
        stamp = amount * self._stamp_tax if side == OrderSide.SELL else 0.0
        return commission + transfer + stamp

    def _fee_for(self, amount: float) -> float:
        """Buy-side fee, the side whose cash must be reserved before a fill."""
        return self._calculate_fee(amount, OrderSide.BUY)

    def _apply_trade_to_portfolio(self, trade: Trade) -> None:
        """应用成交到投资组合（仅更新内存状态）。

        更新现金、持仓数量、持仓成本。
        注意：不更新市值（MV）和盈亏，也不负责数据库同步。

        Args:
            trade: 成交记录
        """
        today = self._get_today()

        if trade.side == OrderSide.BUY:
            self._cash -= trade.amount + trade.fee
            if trade.asset in self._positions:
                pos = self._positions[trade.asset]
                # 更新成本价（含买入手续费）
                new_shares = pos.shares + trade.shares
                if new_shares > 0:
                    total_cost = pos.shares * pos.price + trade.amount + trade.fee
                    pos.price = total_cost / new_shares
                pos.shares = new_shares
                # T+1: avail 不变
            else:
                # 新建持仓（成本价含买入手续费）
                pos = Position(
                    portfolio_id=self.portfolio_id,
                    dt=today,
                    asset=trade.asset,
                    shares=trade.shares,
                    price=(trade.amount + trade.fee) / trade.shares,
                    avail=0,  # T+1
                    mv=trade.amount,  # 此时成交额即为市值
                    profit=0.0,
                )
                self._positions[trade.asset] = pos
        else:
            position = self._positions.get(trade.asset)
            if position is None or trade.shares > min(position.avail, position.shares):
                raise ValueError("Sell exceeds available position")
            self._cash += trade.amount - trade.fee
            position.shares -= trade.shares
            position.avail -= trade.shares
            if position.shares <= 0:
                del self._positions[trade.asset]
