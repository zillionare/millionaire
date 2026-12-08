"""Backtest execution commands and account queries."""

from __future__ import annotations

import datetime
import math
import uuid
from copy import deepcopy
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
import polars as pl

from quantide.core.enums import BidType, FrameType, OrderSide, OrderStatus
from quantide.core.errors import (
    BadPercent,
    InsufficientCash,
    InsufficientPosition,
    LimitPrice,
    NoDataForMatch,
    NonMultipleOfLotSize,
    TradeError,
    TradingHaltedError,
)
from quantide.core.ports.broker import ExecutionResult
from quantide.data.models import Asset, Order, Position, Trade
from quantide.data.models.calendar import calendar
from quantide.data.sqlite import db
from quantide.service.backtest_fill_prices import ensure_bar_tradable, select_match_bars
from quantide.service.bar_access import causal_history_bound

if TYPE_CHECKING:
    from quantide.service.bar_views import HistBarView
    from quantide.service.datafeed import BarsFeedImpl


def _prepare_backtest_buy_order(
    self: BacktestOrders,
    bars: pl.DataFrame | None,
    asset: str,
    order_time: datetime.datetime,
    kwargs: dict[str, Any],
    price: float,
    shares: int | float,
) -> Order:
    """Prepare backtest buy order."""
    if bars is None or bars.is_empty():
        self._log(
            "WARNING",
            f"failed to match {asset}, no data at {order_time}",
            dt=order_time,
        )
        raise NoDataForMatch(asset, order_time)

    # 3. 根据报单价格（考虑涨停）和 shares 确定现金是否充足
    # 日线取第一行，分钟线也取第一行作为报单时的参考价
    row = bars.row(0, named=True)
    ensure_bar_tradable(asset, row)
    up_limit = row.get("up_limit", 0.0)

    # 处理 extra 信息
    extra = kwargs.get("extra", {})
    import json

    extra_json = json.dumps(extra) if extra else ""

    # 集合竞价：市价买以「竞价价×(1+eps)」为限价，成交价仍为竞价价。
    bid_price = price
    if bid_price == 0 and self.is_auction_time(order_time):
        bid_price = self._auction_bid_price(bars, OrderSide.BUY) or up_limit
    if bid_price == 0:
        bid_price = up_limit

    # 4. 创建 Order 记录（忠实记录用户请求的份额）
    order = Order(
        portfolio_id=self._portfolio_id,
        asset=asset,
        price=bid_price,
        shares=shares,
        side=OrderSide.BUY,
        bid_type=BidType.MARKET if price == 0 else BidType.FIXED,
        tm=order_time,
        extra=extra_json,
    )
    return order


def _prepare_risk_exit_order(
    self: BacktestOrders,
    order_time: datetime.datetime,
    asset: str,
    shares: int | float,
    price: float,
    reason: str,
) -> tuple[float, Order]:
    """Prepare risk exit order."""
    self.set_clock(order_time)
    pos = self._positions.get(asset)
    if pos is None:
        raise InsufficientPosition(asset, shares)
    self._validate_sell_shares(pos, shares)

    bars = self._price_for_match(asset, order_time)
    if bars is None or bars.is_empty():
        raise NoDataForMatch(asset, order_time)
    row = bars.row(0, named=True)
    close = float(row["close"])
    down_limit = float(row.get("down_limit", 0.0) or 0.0)
    volume = float(row.get("volume", 0.0) or 0.0)
    if volume <= 0:
        raise TradingHaltedError(asset)
    if down_limit <= 0:
        self._log(
            "WARNING",
            f"资产 {asset} 缺少跌停价数据，拒绝成交",
            dt=order_time,
        )
        raise LimitPrice(asset, price)
    if price <= down_limit:
        raise LimitPrice(asset, price)

    import json

    order = Order(
        portfolio_id=self._portfolio_id,
        asset=asset,
        price=float(price),
        shares=shares,
        side=OrderSide.SELL,
        bid_type=BidType.FIXED,
        tm=order_time,
        extra=json.dumps({"reason": reason}) if reason else "",
    )
    return close, order


def _prepare_backtest_sell_order(
    self: BacktestOrders,
    bars: pl.DataFrame | None,
    asset: str,
    order_time: datetime.datetime,
    price: float,
    shares: int | float,
    kwargs: dict[str, Any],
) -> Order:
    """Prepare backtest sell order."""
    if bars is None or bars.is_empty():
        self._log(
            "WARNING",
            f"failed to match {asset}, no data at {order_time}",
            dt=order_time,
        )
        raise NoDataForMatch(asset, order_time)

    # 2. 确定基准价格
    row = bars.row(0, named=True)
    ensure_bar_tradable(asset, row)
    down_limit = row.get("down_limit", 0.0)
    ask_price = price
    if ask_price == 0 and self.is_auction_time(order_time):
        ask_price = self._auction_bid_price(bars, OrderSide.SELL) or down_limit
    if ask_price == 0:
        ask_price = down_limit

    if ask_price == 0:
        self._log(
            "WARNING",
            f"failed to match {asset}, no valid price at {order_time}",
            dt=order_time,
        )
        raise NoDataForMatch(asset, order_time)

    # 3. 严格校验：份额必须是 100 的整数倍（除非清仓）且有可用持仓
    pos = self._positions.get(asset)
    if pos is None:
        raise InsufficientPosition(asset, shares)

    self._validate_sell_shares(pos, shares)

    # 处理 extra 信息
    extra = kwargs.get("extra", {})
    import json

    extra_json = json.dumps(extra) if extra else ""

    # 4. 创建 Order 记录
    order = Order(
        portfolio_id=self._portfolio_id,
        asset=asset,
        price=ask_price,
        shares=shares,
        side=OrderSide.SELL,
        bid_type=BidType.MARKET if price == 0 else BidType.FIXED,
        tm=order_time,
        extra=extra_json,
    )
    return order


class BacktestOrders:
    """Backtest execution commands and account queries."""

    if TYPE_CHECKING:
        _portfolio_id: str
        _portfolio_name: str
        _cash: float
        _principal: float
        _commission: float
        _stamp_duty: float
        _min_commission: float
        _transfer_fee: float
        _positions: dict[str, Position]
        _data_feed: BarsFeedImpl
        _bar_view: HistBarView
        _match_level: Literal["day", "minute"]
        _risk_overlay_in_progress: bool
        _risk_overlay_sold_assets: set[str]
        _active_fill_timing: str
        _bar_liquidity_used: dict[tuple[str, datetime.datetime], float]
        allow_same_bar_repurchase: bool

        def as_date(self, dt: datetime.date | datetime.datetime) -> datetime.date: ...
        def set_clock(self, dt: datetime.datetime) -> None: ...
        def _validate_sell_shares(self, pos: Position, shares: float) -> None: ...
        def _validate_buy_shares(self, asset: str, shares: float) -> None: ...
        def _match_bid_day(self, order: Order, bars: pl.DataFrame) -> Trade: ...
        def _match_bid_minute(self, order: Order, bars: pl.DataFrame) -> Trade: ...
        def _match_ask_day(self, order: Order, bars: pl.DataFrame) -> Trade: ...
        def _match_ask_minute(self, order: Order, bars: pl.DataFrame) -> Trade: ...
        def is_auction_time(self, tm: datetime.datetime) -> bool: ...
        def _auction_bid_price(self, bars: pl.DataFrame, side: OrderSide) -> float: ...
        def _apply_slippage(self, price: float, side: OrderSide) -> float: ...
        def _price_for_match(
            self, asset: str, tm: datetime.datetime, fill_timing: str = ""
        ) -> pl.DataFrame | None: ...
        def _log(
            self,
            level: str,
            message: str,
            dt: datetime.date | datetime.datetime | None = None,
            extra: dict[str, Any] | None = None,
        ) -> None: ...

    async def buy(
        self,
        asset: str,
        shares: int | float,
        price: float = 0,
        order_time: datetime.datetime | None = None,
        timeout: float = 0.5,
        **kwargs: Any,
    ) -> ExecutionResult:
        # 在回测中，timeout 参数无效，直接忽略
        _ = timeout

        if not self.allow_same_bar_repurchase and asset in self._risk_overlay_sold_assets:
            self._log(
                "INFO",
                f"risk overlay blocked same-bar repurchase for {asset}",
                dt=order_time,
            )
            return ExecutionResult.empty()

        assert order_time is not None, "order_time must be present in backtest mode"
        self.set_clock(order_time)

        # 1. 份额必须是正数且为 100 的整数倍；负数不能借模运算绕过校验。
        self._validate_buy_shares(asset, shares)
        if int(shares) % 100 != 0:
            raise NonMultipleOfLotSize(asset, shares)
        shares = self.apply_buy_guards(asset, shares, price, order_time)  # type: ignore[attr-defined]
        if shares <= 0:
            return ExecutionResult.empty()

        # 2. 获取撮合所需的行情数据
        bars = select_match_bars(self, asset, order_time, kwargs)
        order = _prepare_backtest_buy_order(self, bars, asset, order_time, kwargs, price, shares)
        assert bars is not None  # The preparation helper rejects missing bars.
        db.insert_order(order)

        # 5. 执行撮合
        self._active_fill_timing = str(kwargs.get("fill_timing", "")).lower()
        try:
            if self._match_level == "minute":
                trade = self._match_bid_minute(order, bars)
            else:
                trade = self._match_bid_day(order, bars)

            return ExecutionResult(qt_oid=order.qtoid, trades=[trade])
        except TradeError as e:
            # 在废单的情况下，保留已插入的订单记录并更新状态，
            # 避免重复插入同一个 qtoid 触发唯一约束异常。
            order.status = OrderStatus.JUNK
            order.status_msg = str(e)
            db.update_order(
                order.qtoid,
                status=order.status.value,
                status_msg=order.status_msg,
                filled=order.filled,
                error=str(e),
            )
            raise e
        finally:
            self._active_fill_timing = ""

    def _day_fill_prices(
        self, order: Order, row: dict[str, Any], side: OrderSide, limit: float
    ) -> tuple[float, float]:
        from quantide.service.backtest_fill_prices import day_fill_prices

        return day_fill_prices(self, order, row, side, limit)

    def _clamp_fill_to_limit(self, order: Order, price: float, side: OrderSide) -> float:
        from quantide.service.backtest_fill_prices import clamp_fill_to_limit

        return clamp_fill_to_limit(order, price, side)

    def _minute_fill_price(
        self,
        order: Order,
        mean_price: float,
        side: OrderSide,
        up_limit: float,
        down_limit: float,
    ) -> float:
        from quantide.service.backtest_fill_prices import minute_fill_price

        return minute_fill_price(self, order, mean_price, side, up_limit, down_limit)

    async def execute_exit(
        self,
        asset: str,
        shares: int | float,
        price: float,
        order_time: datetime.datetime,
        reason: str = "",
    ) -> ExecutionResult:
        """Execute a risk exit at an explicit simulated intraday price.

        Used by registered overlays for same-bar explicit-price exits. The fill
        is still constrained by A-share price limits and suspension.
        """
        close, order = _prepare_risk_exit_order(self, order_time, asset, shares, price, reason)
        db.insert_order(order)
        self._active_fill_timing = ""
        try:
            trade = self._execute_trade(
                order,
                float(price),
                close=close,
                tm=order_time,
                shares=shares,
            )
            if self._risk_overlay_in_progress:
                self._risk_overlay_sold_assets.add(asset)
            return ExecutionResult(qt_oid=order.qtoid, trades=[trade])
        except TradeError as exc:
            order.status = OrderStatus.JUNK
            order.status_msg = str(exc)
            db.update_order(
                order.qtoid,
                status=order.status.value,
                status_msg=order.status_msg,
                filled=order.filled,
                error=str(exc),
            )
            raise

    def _calc_fee(self, amount: float, side: OrderSide) -> float:
        """计算单笔成交的全部费用（佣金、过户费、卖方印花税）。"""
        if amount <= 0:
            return 0.0
        commission = max(amount * self._commission, self._min_commission)
        transfer = amount * self._transfer_fee
        stamp = amount * self._stamp_duty if side == OrderSide.SELL else 0.0
        return commission + transfer + stamp

    def _cap_minute_buy_shares(self, order: Order, cash_price: float, shares: float) -> float:
        """Cap a minute buy to the shares the available cash can actually pay for.

        The day path already rejects an unaffordable order; the minute path must
        apply the same rule before any ledger write, otherwise it can overdraw
        cash (BT4).  The order is reduced to the largest affordable lot and may
        fill less, or raise ``InsufficientCash`` when not even one lot fits.
        """
        per_share = float(cash_price) * (1.0 + self._commission + self._transfer_fee)
        affordable = math.floor(self._cash / per_share / 100.0) * 100 if per_share > 0 else 0
        if affordable >= shares:
            return shares
        # Refuse the order rather than book an unrequested smaller fill; the
        # caller can retry with a size the cash can actually cover (BT4).
        lot = 100.0
        required = lot * cash_price + self._calc_fee(lot * cash_price, OrderSide.BUY)
        raise InsufficientCash(self._portfolio_name, required, self._cash)

    def _execute_trade(
        self,
        order: Order,
        price: float,
        close: float,
        tm: datetime.datetime | None = None,
        shares: float | None = None,
        liquidity: list[tuple[datetime.datetime, float]] | None = None,
    ) -> Trade:
        """执行成交并更新状态

        将根据 order 方法来计算 cash， 创建 Trade， 创建（更新） assets, positions 表格。
        成交事实、订单状态/成交量与账户快照在同一事务内提交；任何一步失败都会
        回滚内存中的现金/持仓并抛错，不会留下半笔账（BT8）。同一 bar 的分钟流动性
        只在成交成功落账后才记账，失败时不会泄漏预算（BT6/BT8）。

        Args:
            order: 订单
            price: 成交均价
            close: 当日收盘价
            tm: 成交时间
            shares: 成交数量
            liquidity: 待记账的 (bar 时间, 消耗股数) 列表；成交成功后才扣减

        Returns:
            成交结果
        """
        shares = shares or order.shares
        tm = tm or order.tm
        amount = shares * price
        fee = self._calc_fee(amount, order.side)

        # 1. 成交前统一校验：卖出不能透支持仓，买入不能透支现金（BT4/BT5）。
        self._check_fill_balance(order, price, amount, fee, shares)

        trade = self._make_trade(order, price, amount, fee, shares, tm)
        filled_before, status_before = order.filled, order.status
        order.filled = float(order.filled or 0.0) + shares
        order.status = (
            OrderStatus.SUCCEEDED if order.filled >= order.shares else OrderStatus.PART_SUCC
        )

        # 2. 内存更新；失败时回滚现金、持仓与订单状态。
        cash_before, positions_before = self._cash, deepcopy(self._positions)
        try:
            self._apply_fill_to_memory(order, shares, amount, fee, close, tm)
            db.save_backtest_fill(
                order, trade, self._account_asset(tm), list(self._positions.values())
            )
        except BaseException:
            self._cash, self._positions = cash_before, positions_before
            order.filled, order.status = filled_before, status_before
            raise
        # 3. 落账成功后才扣减共享流动性预算（BT6），失败路径不会留下用量。
        self._consume_bar_liquidity(order.asset, liquidity)
        return trade

    def _make_trade(
        self,
        order: Order,
        price: float,
        amount: float,
        fee: float,
        shares: float,
        tm: datetime.datetime,
    ) -> Trade:
        """Build the trade fact for one fill."""
        return Trade(
            portfolio_id=self._portfolio_id,
            tid=uuid.uuid4().hex,
            qtoid=order.qtoid,
            foid="",
            asset=order.asset,
            shares=shares,
            price=price,
            amount=amount,
            tm=tm,
            side=order.side,
            cid="",
            fee=fee,
        )

    def _account_asset(self, tm: datetime.datetime) -> Asset:
        """Snapshot cash plus the current position market value for the ledger."""
        mv = float(np.sum([pos.mv for pos in self._positions.values()]))
        return Asset(
            portfolio_id=self._portfolio_id,
            dt=self.as_date(tm),
            principal=self._principal,
            cash=self._cash,
            frozen_cash=0.0,
            market_value=mv,
            total=self._cash + mv,
        )

    def _consume_bar_liquidity(
        self, asset: str, liquidity: list[tuple[datetime.datetime, float]] | None
    ) -> None:
        """Commit the planned per-bar liquidity after a successful fill (BT6)."""
        for bar_time, used in liquidity or []:
            key = (asset, bar_time)
            self._bar_liquidity_used[key] = self._bar_liquidity_used.get(key, 0.0) + used

    def _check_fill_balance(
        self, order: Order, price: float, amount: float, fee: float, shares: float
    ) -> None:
        """Reject a fill that would overdraw cash or oversell before any write."""
        if order.side == OrderSide.BUY:
            if amount + fee > self._cash + 1e-9:
                raise InsufficientCash(self._portfolio_name, amount + fee, self._cash)
            return
        pos = self._positions.get(order.asset)
        if pos is None or shares > pos.avail + 1e-9 or shares <= 0:
            raise InsufficientPosition(order.asset, shares)

    def _apply_fill_to_memory(
        self,
        order: Order,
        shares: float,
        amount: float,
        fee: float,
        close: float,
        tm: datetime.datetime,
    ) -> None:
        """Apply a validated fill to in-memory cash and positions."""
        if order.side == OrderSide.BUY:
            self._cash -= amount + fee
            pos = self._positions.get(order.asset)
            if pos:
                total_shares = pos.shares + shares
                # Position cost basis is the all-in acquisition cost, including
                # the fee charged for this buy.  A next-open add marks the old
                # stake at its own fill (``close`` equals the fill for that
                # path), and the weighted average keeps it from absorbing future
                # data while still reflecting what was paid plus the prior basis.
                new_price = (pos.shares * pos.price + amount + fee) / total_shares
                pos.shares = total_shares
                pos.price = new_price
                pos.profit = 0
                pos.mv = pos.shares * close  # 更新市值为当前收盘价 * 总持仓
                # avail 保持不变
            else:
                self._positions[order.asset] = Position(
                    portfolio_id=self._portfolio_id,
                    dt=self.as_date(tm),
                    asset=order.asset,
                    shares=shares,
                    price=(amount + fee) / shares,
                    avail=0,  # T+1 规则：当日买入的持仓 avail 为 0
                    mv=shares * close,
                    profit=0,
                )
        else:
            self._cash += amount - fee
            pos = self._positions.get(order.asset)
            if pos:
                pos.shares -= shares
                pos.avail -= shares
                pos.profit = 0
                pos.mv = pos.shares * close  # 更新市值为当前收盘价 * 剩余持仓
                if pos.shares <= 0:
                    del self._positions[order.asset]

    def market_value(self) -> float:
        """Return cached position market value; this snapshot is approximate."""
        return float(np.sum([pos.mv for pos in self._positions.values()]))

    def total_asset(self) -> float:
        """Return cash plus cached market value; this snapshot is approximate."""
        return self._cash + self.market_value()

    async def buy_percent(
        self,
        asset: str,
        percent: float,
        price: float = 0,
        order_time: datetime.datetime | None = None,
        timeout: float = 0.5,
        **kwargs: Any,
    ) -> ExecutionResult:
        _ = timeout

        if not 0 < percent <= 1:
            raise BadPercent(percent)

        return await self.buy_amount(
            asset, self._cash * percent, price, order_time, timeout, **kwargs
        )

    async def buy_amount(
        self,
        asset: str,
        amount: float,
        price: float = 0,
        order_time: datetime.datetime | None = None,
        timeout: float = 0.5,
        **kwargs: Any,
    ) -> ExecutionResult:
        _ = timeout
        assert order_time is not None, "order_time must be present in backtest mode"

        # 获取预估价格
        if price > 0:
            est_price = price
        elif self.is_auction_time(order_time):
            bars = self._price_for_match(asset, order_time)
            est_price = (
                self._auction_bid_price(bars, OrderSide.BUY)
                if bars is not None and not bars.is_empty()
                else 0.0
            )
            if est_price <= 0:
                _, up_limit = self._data_feed.get_trade_price_limits(
                    asset, self.as_date(order_time)
                )
                est_price = up_limit
        else:
            _, up_limit = self._data_feed.get_trade_price_limits(asset, self.as_date(order_time))
            est_price = up_limit

        if est_price <= 0:
            raise NoDataForMatch(asset, order_time)

        shares = amount / (est_price * (1 + self._commission + self._transfer_fee))

        shares = int(shares // 100) * 100
        if shares == 0:
            return ExecutionResult.empty()

        return await self.buy(asset, shares, price, order_time, timeout, **kwargs)

    async def sell(
        self,
        asset: str,
        shares: int | float,
        price: float = 0,
        order_time: datetime.datetime | None = None,
        timeout: float = 0.5,
        **kwargs: Any,
    ) -> ExecutionResult:
        _ = timeout

        assert order_time is not None, "order_time must be present in backtest mode"
        self.set_clock(order_time)

        # 0. 数量必须先为正：负数卖单既非清仓也非零股，不能反向加仓或绕过 T+1。
        if shares <= 0:
            raise InsufficientPosition(asset, shares)

        # 1. 获取撮合所需的行情数据
        bars = select_match_bars(self, asset, order_time, kwargs)
        order = _prepare_backtest_sell_order(self, bars, asset, order_time, price, shares, kwargs)
        assert bars is not None  # The preparation helper rejects missing bars.
        db.insert_order(order)

        # 5. 执行撮合
        self._active_fill_timing = str(kwargs.get("fill_timing", "")).lower()
        try:
            if self._match_level == "minute":
                trade = self._match_ask_minute(order, bars)
            else:
                trade = self._match_ask_day(order, bars)

            if self._risk_overlay_in_progress:
                self._risk_overlay_sold_assets.add(asset)
            return ExecutionResult(qt_oid=order.qtoid, trades=[trade])
        except TradeError as e:
            # 在废单的情况下，保留已插入的订单记录并更新状态。
            order.status = OrderStatus.JUNK
            order.status_msg = str(e)
            db.update_order(
                order.qtoid,
                status=order.status.value,
                status_msg=order.status_msg,
                filled=order.filled,
                error=str(e),
            )
            raise e
        finally:
            self._active_fill_timing = ""

    async def sell_percent(
        self,
        asset: str,
        percent: float,
        price: float = 0,
        order_time: datetime.datetime | None = None,
        timeout: float = 0.5,
        **kwargs: Any,
    ) -> ExecutionResult:
        """按持仓百分比卖出"""
        _ = timeout

        assert order_time is not None, "order_time must be present in backtest mode"
        # buy/sell会设置时钟

        if not 0 < percent <= 1:
            raise BadPercent(percent)

        pos = self._positions.get(asset)
        if pos is None:
            raise InsufficientPosition(asset, 0)

        # sell will validate shares
        shares = pos.avail * percent

        return await self.sell(asset, shares, price, order_time, timeout, **kwargs)

    async def sell_amount(
        self,
        asset: str,
        amount: float,
        price: float = 0,
        order_time: datetime.datetime | None = None,
        timeout: float = 0.5,
        method: Literal["ceil", "floor"] = "ceil",
        **kwargs: Any,
    ) -> ExecutionResult:
        _ = timeout

        assert order_time is not None, "order_time must be present in backtest mode"

        if price > 0:
            est_price = price
        else:
            down_limit, _ = self._data_feed.get_trade_price_limits(asset, self.as_date(order_time))
            est_price = down_limit

        # 没提供报价，又未能获得跌停价
        if est_price <= 0:
            raise NoDataForMatch(asset, order_time)

        if method == "ceil":
            shares = math.ceil(amount / est_price / 100) * 100
        else:
            shares = int(amount / est_price / 100) * 100

        if shares == 0:
            return ExecutionResult.empty()

        return await self.sell(asset, shares, est_price, order_time, timeout, **kwargs)

    async def trade_target_pct(
        self,
        asset: str,
        target_pct: float,
        price: float = 0,
        order_time: datetime.datetime | None = None,
        timeout: float = 0.5,
        **kwargs: Any,
    ) -> ExecutionResult:
        """将`asset`仓位调整到占总市值的`target_pct`

        受市值波动影响，以及可能还有其它标的的仓位也要调整，
        所以最终仓位可能与目标仓位不完全一致。
        如果当前仓位非常接近目标仓位（差别不足一手），则不进行调整，
        此时返回`ExecutionResult.empty()`

        Args:
            asset: 资产代码，"symbol.SZ"风格
            target_pct: 目标仓位占比，0-1 之间的浮点数
            price: 委托价格. Defaults to 0.
            order_time: 委托时间.

        Returns:
            ExecutionResult: 交易结果
        """
        total = self.total_asset()

        target_mv = total * target_pct
        pos = self._positions.get(asset)
        if pos is None:
            return await self.buy_amount(asset, target_mv, price, order_time, timeout, **kwargs)

        margin = target_mv - pos.mv
        if margin > 0:
            return await self.buy_amount(asset, margin, price, order_time, timeout, **kwargs)
        else:
            return await self.sell_amount(
                asset, -margin, price, order_time, timeout, method="floor", **kwargs
            )

    async def cancel_order(self, qt_oid: str) -> None:
        """回测模式下，不支持取消订单"""
        return None

    async def cancel_all_orders(self, side: OrderSide | None = None) -> None:
        """回测模式下，不支持取消订单"""
        return None

    def get_history(
        self,
        asset: str,
        count: int,
        end_dt: datetime.datetime | None = None,
        frame_type: FrameType | str = FrameType.DAY,
        skip_suspended: bool = True,
        fill_value: bool = True,
        include_forming_bar: bool = True,
    ) -> pl.DataFrame:
        """获取回测历史行情。

        回测的可见边界由虚拟时钟决定：即使策略显式传入更晚的 ``end_dt``，
        也只能读到当前决策时点之前已经闭合的 bar。日线按交易日截到最近
        已收盘会话；分钟线截到最近闭合的桶。``include_forming_bar`` 在回测
        中不适用（无实时 tick 注入），保留参数以与 sim/gateway broker 接口
        一致。

        Args:
            asset: 资产代码。
            count: 历史 bar 数量。
            end_dt: 截止时间；会与虚拟时钟取较早者。
            frame_type: 周期类型。
            skip_suspended: 预留参数，当前未使用。
            fill_value: 预留参数，当前未使用。
            include_forming_bar: 回测模式下不适用，保留参数以兼容接口。

        Returns:
            历史行情数据。
        """
        _ = skip_suspended
        _ = fill_value
        _ = include_forming_bar
        clock = getattr(self, "_clock", None)
        bound = causal_history_bound(end_dt, clock, calendar, frame_type)
        return self._bar_view.get_history(asset, count, bound, frame_type)

    def get_bars_range(
        self,
        assets: list[str] | None,
        start_dt: datetime.datetime | datetime.date,
        end_dt: datetime.datetime | datetime.date | None = None,
        adjust: str | None = None,
        include_forming_bar: bool = False,
    ) -> pl.DataFrame:
        """批量日期区间日线（回测：仅已完成日线）。

        区间读取同样受虚拟时钟约束：结束边界不能越过当前决策时点已经
        闭合的最近会话，避免预取面板把未来日线带入特征计算。

        ``end_dt`` 的默认终点视为 ``start_dt``（与视图「单日」语义一致），
        再统一按虚拟时钟收窄。这样当 ``start`` 落在未来日或尚未收盘的当日
        时，不会窃取当前/未来 bar；收窄后若 ``end < start``，返回空表而不是
        把区间反向扩大。
        """
        clock = getattr(self, "_clock", None)
        start_day = start_dt.date() if isinstance(start_dt, datetime.datetime) else start_dt
        effective_end: datetime.datetime | datetime.date | None = end_dt
        if clock is not None:
            requested_end = end_dt if end_dt is not None else start_day
            bound = causal_history_bound(requested_end, clock, calendar, FrameType.DAY)
            if bound is not None:
                effective_end = bound.date()
                if effective_end < start_day:
                    return pl.DataFrame()
        elif end_dt is None:
            effective_end = start_dt
        return self._bar_view.get_bars_range(
            assets, start_dt, effective_end, adjust=adjust, include_forming_bar=include_forming_bar
        )

    def _get_close_adjust_factors(
        self,
        assets: list[str],
        start: datetime.date,
        end: datetime.date,
    ) -> pl.DataFrame:
        """读取用于展仓的收盘价与复权因子，并兼容旧测试桩接口。"""
        if hasattr(self._data_feed, "get_close_adjust_factor"):
            frame = self._data_feed.get_close_adjust_factor(assets, start, end)
        elif hasattr(self._data_feed, "get_close_factor"):
            frame = self._data_feed.get_close_factor(assets, start, end)
        else:
            frame = None

        if frame is None or frame.is_empty():
            return pl.DataFrame(
                schema={
                    "date": pl.Date,
                    "asset": pl.Utf8,
                    "close": pl.Float64,
                    "adjust": pl.Float64,
                }
            )

        rename_map: dict[str, str] = {}
        if "dt" in frame.columns and "date" not in frame.columns:
            rename_map["dt"] = "date"
        if "factor" in frame.columns and "adjust" not in frame.columns:
            rename_map["factor"] = "adjust"
        if rename_map:
            frame = frame.rename(rename_map)

        if "adjust" not in frame.columns:
            frame = frame.with_columns(pl.lit(1.0).alias("adjust"))

        return frame.select(["date", "asset", "close", "adjust"]).with_columns(
            [
                pl.col("date").cast(pl.Date),
                pl.col("close").cast(pl.Float64),
                pl.col("adjust").cast(pl.Float64),
            ]
        )
