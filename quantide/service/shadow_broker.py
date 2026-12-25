"""dry-run 影子 broker：使用回测撮合口径（当前支持 auction_close/close）。"""

from __future__ import annotations

import datetime
import uuid
from typing import Any

import polars as pl

from quantide.core.enums import BrokerKind, FrameType, OrderSide
from quantide.core.errors import (
    InsufficientCash,
    InsufficientPosition,
    NonMultipleOfLotSize,
)
from quantide.core.ports.broker import ExecutionResult
from quantide.data.models import Asset, Position, Trade
from quantide.data.models.daily_bars import daily_bars
from quantide.service.backtest_options import resolve_execution_for_interval
from quantide.service.bar_views import HistBarView
from quantide.service.paper_support import affordable_lot


def _config_float(config: dict[str, Any], key: str, default: float) -> float:
    value = config.get(key)
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _frame_rows(bar_frame: pl.DataFrame | None) -> dict[str, dict[str, Any]]:
    if bar_frame is None:
        return {}
    return {str(row["asset"]): row for row in bar_frame.to_dicts() if row.get("asset")}


class ShadowBroker:
    """只用于 dry-run 的轻量回测撮合账户。"""

    #: FR-6001: the historical replay reads the closed bucket's final close.
    #: The paper instance keeps the forming snapshot; a replay must never
    #: borrow that convention, so the two surfaces carry different markers.
    _close_data_source = "final_close"

    def __init__(
        self,
        *,
        portfolio_id: str,
        principal: float,
        config: dict[str, Any],
        trade_date: datetime.date,
        cash: float | None = None,
        positions: list[dict[str, Any]] | None = None,
        portfolio_name: str = "dry-run-shadow",
        bar_interval: str = "1d",
        bar_time: datetime.datetime | None = None,
        bar_frame: pl.DataFrame | None = None,
        minute_model: Any | None = None,
        strategy_cls: type[Any] | None = None,
        execution_plan: Any | None = None,
    ) -> None:
        self.portfolio_id = portfolio_id
        self.portfolio_name = portfolio_name
        self.status = True
        self.kind = BrokerKind.SIMULATION
        self._principal = float(principal)
        self._cash = float(cash if cash is not None else principal)
        self._trade_date = trade_date
        self._config = dict(config or {})
        self._strategy_cls = strategy_cls
        #: The trusted plan the runtime was admitted with.  A shadow replay of
        #: an admitted paper instance must read the same contract; when absent
        #: the public resolver stays authoritative.
        self._execution_plan = execution_plan
        self.missing_factors: set[str] = set()
        self._positions = self._load_positions(portfolio_id, trade_date, positions)
        self._price_cache: dict[str, float] = {}
        self._open_cache: dict[str, float] = {}
        self._limit_cache: dict[str, tuple[float, float]] = {}
        self._bar_interval = str(bar_interval)
        self._bar_time = bar_time
        self._bar_rows = _frame_rows(bar_frame)
        self._bar_view = HistBarView(daily_bars, minute_model)
        self._configure_fees(config)
        self.trades: list[dict[str, Any]] = []

    def _configure_fees(self, config: dict[str, Any]) -> None:
        from quantide.service.backtest_params import resolve_fee_config

        fees = resolve_fee_config(config)
        self._commission = fees["commission"]
        self._stamp_tax = fees["stamp_duty"]
        self._transfer_fee = fees["transfer_fee"]
        self._min_commission = fees["min_commission"]
        self._slippage = fees["slippage"]
        self._auction_epsilon = fees["auction_epsilon"]

    @staticmethod
    def _load_positions(
        portfolio_id: str,
        trade_date: datetime.date,
        positions: list[dict[str, Any]] | None,
    ) -> dict[str, Position]:
        loaded: dict[str, Position] = {}
        for item in positions or []:
            try:
                loaded[str(item["asset"])] = Position(
                    portfolio_id=portfolio_id,
                    dt=trade_date,
                    asset=str(item["asset"]),
                    shares=float(item.get("shares") or 0),
                    avail=float(item.get("avail") or 0),
                    price=float(item.get("price") or 0),
                    profit=0.0,
                    mv=float(item.get("mv") or 0),
                )
            except Exception:
                continue
        return loaded

    # ------------------------------------------------------------------
    # 账户/数据接口
    # ------------------------------------------------------------------
    def adjust_session(self, previous: datetime.date | None) -> set[str]:
        """Mirror the daily factor convention before settling the new session."""
        from quantide.service.session_factors import apply_factors

        if not previous:
            return set()
        self.missing_factors = apply_factors(self._positions, previous, self._trade_date)
        return self.missing_factors

    def settle_t1(self) -> None:
        for position in self._positions.values():
            position.avail = position.shares

    @property
    def cash(self) -> float:
        return self._cash

    @property
    def principal(self) -> float:
        return self._principal

    @property
    def positions(self) -> dict[str, Position]:
        for asset, position in list(self._positions.items()):
            price = self._close_price(asset)
            if price > 0:
                position.mv = position.shares * price
                position.profit = position.mv - position.shares * position.price
            if position.shares <= 0:
                self._positions.pop(asset, None)
        return self._positions

    @property
    def total_assets(self) -> float:
        return self._cash + sum(p.mv for p in self.positions.values())

    def _execution_valuation_price(self, asset: str, position: Position) -> float:
        """Value a holding with prices available while the order is executed."""
        price = self._execution_reference_price(asset)
        if price > 0:
            return price
        return max(0.0, position.price)

    def _execution_total_assets(self) -> float:
        """Account equity for order sizing without day-close lookahead."""
        return self._cash + sum(
            position.shares * self._execution_valuation_price(asset, position)
            for asset, position in self._positions.items()
        )

    @property
    def asset(self) -> Asset:
        market_value = sum(p.mv for p in self.positions.values())
        return Asset(
            portfolio_id=self.portfolio_id,
            dt=self._trade_date,
            principal=self._principal,
            cash=self._cash,
            frozen_cash=0.0,
            market_value=market_value,
            total=self._cash + market_value,
        )

    def get_prices(self, assets: list[str]) -> dict[str, float]:
        return {asset: self._close_price(asset) for asset in assets}

    def get_bars_range(
        self,
        assets: list[str] | None,
        start_dt: datetime.datetime | datetime.date,
        end_dt: datetime.datetime | datetime.date | None = None,
        adjust: str | None = None,
        include_forming_bar: bool = True,
    ) -> pl.DataFrame:
        return self._bar_view.get_bars_range(
            assets, start_dt, end_dt, adjust=adjust, include_forming_bar=False
        )

    def get_history(
        self,
        asset: str,
        count: int,
        end_dt: datetime.datetime | None = None,
        frame_type: FrameType | str = "1d",
        include_forming_bar: bool = True,
    ) -> pl.DataFrame:
        return self._bar_view.get_history(
            asset, count, end_dt, frame_type, include_forming_bar=False
        )

    def record(self, *args: Any, **kwargs: Any) -> None:
        return None

    def set_clock(self, *args: Any, **kwargs: Any) -> None:
        return None

    def write_backtest_log(self, *args: Any, **kwargs: Any) -> None:
        return None

    # ------------------------------------------------------------------
    # 撮合
    # ------------------------------------------------------------------
    def _close_price(self, asset: str) -> float:
        if asset in self._price_cache:
            return self._price_cache[asset]
        if self._bar_interval != "1d":
            return self._cache_intraday_price(asset)
        return self._cache_daily_price(asset)

    def _cache_intraday_price(self, asset: str) -> float:
        row = self._bar_rows.get(asset)
        if row is None:
            self._price_cache[asset] = 0.0
            return 0.0
        self._cache_limits(row)
        self._price_cache[asset] = float(row.get("close") or 0)
        return self._price_cache[asset]

    def has_daily_bar(self) -> bool:
        """Require a persisted target session even if the shadow account is still empty."""
        try:
            frame = daily_bars.get_bars_in_range(
                self._trade_date, self._trade_date, assets=None, adjust=None, eager_mode=True
            )
            if isinstance(frame, pl.LazyFrame):
                frame = frame.collect()
            if frame is None or frame.is_empty():
                return False
            return bool(
                frame.filter(
                    (pl.col("date").cast(pl.Date) == self._trade_date)
                    & (pl.col("close") > 0)
                    & (pl.col("open") > 0)
                ).height
            )
        except Exception:
            return False

    def _cache_daily_price(self, asset: str) -> float:
        price = 0.0
        try:
            frame = daily_bars.get_bars_in_range(
                self._trade_date,
                self._trade_date,
                assets=[asset],
                adjust=None,
                eager_mode=True,
            )
            if isinstance(frame, pl.LazyFrame):
                frame = frame.collect()
            if frame is not None and not frame.is_empty():
                row = frame.row(0, named=True)
                if (
                    str(row.get("date"))[:10] != self._trade_date.isoformat()
                    or row.get("asset") != asset
                ):
                    return 0.0
                price = float(row.get("close") or 0)
                self._cache_limits(row)
        except Exception:
            price = 0.0
        self._price_cache[asset] = price
        return price

    def _cache_limits(self, row: dict[str, Any]) -> None:
        self._open_cache[str(row.get("asset") or "")] = float(row.get("open") or 0)
        self._limit_cache[str(row.get("asset") or "")] = (
            float(row.get("down_limit") or 0),
            float(row.get("up_limit") or 0),
        )

    def _execution_queued(self) -> bool:
        if self._execution_plan is not None:
            return bool(self._execution_plan.queued)
        return resolve_execution_for_interval(
            self._config, self._strategy_cls, interval=self._bar_interval
        ).queued

    def _execution_reference_price(self, asset: str) -> float:
        """Use the target day's open only for next-open shadow orders."""
        self._close_price(asset)
        if self._execution_queued():
            return self._open_cache.get(asset, 0.0)
        return self._price_cache.get(asset, 0.0)

    def _limits(self, asset: str) -> tuple[float, float]:
        if asset not in self._limit_cache:
            self._close_price(asset)
        return self._limit_cache.get(asset, (0.0, 0.0))

    def _fee(self, amount: float, side: OrderSide) -> float:
        commission = max(self._min_commission, amount * self._commission)
        transfer = amount * self._transfer_fee
        stamp = amount * self._stamp_tax if side == OrderSide.SELL else 0.0
        return commission + transfer + stamp

    def _fill_price(self, asset: str, side: OrderSide, limit_price: float = 0.0) -> float:
        reference = self._execution_reference_price(asset)
        if reference <= 0:
            return 0.0
        down_limit, up_limit = self._limits(asset)
        if side == OrderSide.BUY and up_limit > 0 and reference >= up_limit:
            return 0.0
        if side == OrderSide.SELL and down_limit > 0 and reference <= down_limit:
            return 0.0
        if limit_price > 0:
            if side == OrderSide.BUY and limit_price < reference:
                return 0.0
            if side == OrderSide.SELL and limit_price > reference:
                return 0.0
        return self._slipped_price(reference, side, limit_price, down_limit, up_limit)

    def _slipped_price(
        self,
        reference: float,
        side: OrderSide,
        limit_price: float,
        down_limit: float,
        up_limit: float,
    ) -> float:
        from quantide.service.fill_pricing import slipped_fill_price

        price = slipped_fill_price(reference, side, self._slippage)
        if side == OrderSide.BUY:
            if up_limit > 0 and price > up_limit:
                return 0.0
            return min(price, limit_price) if limit_price > 0 else price
        if down_limit > 0 and price < down_limit:
            return 0.0
        return max(price, limit_price)

    def _sell_shares(self, shares: float) -> int:
        """Return the requested sell quantity; only buys are lot-rounded."""
        requested = int(float(shares))
        if requested <= 0:
            raise NonMultipleOfLotSize("shadow", float(shares))
        return requested

    def _lot_shares(self, shares: float) -> int:
        """Round a buy down to whole lots; sell a clearance in full.

        A clear-out is exempt from the lot rule in the backtest as well, and a
        paper fill that floored the remainder would leave an odd lot the other
        path no longer holds.
        """
        requested = int(float(shares))
        if requested <= 0:
            raise NonMultipleOfLotSize("shadow", float(shares))
        if requested % 100 != 0:
            return requested
        return (requested // 100) * 100

    def _record_trade(
        self,
        asset: str,
        side: OrderSide,
        shares: int,
        price: float,
        fee: float,
        tm: datetime.datetime | None = None,
    ) -> Trade:
        from quantide.service.execution_clock import session_close_time

        default_tm = datetime.datetime.combine(
            self._trade_date, session_close_time(day=self._trade_date)
        )
        trade = Trade(
            portfolio_id=self.portfolio_id,
            tid=uuid.uuid4().hex,
            qtoid=uuid.uuid4().hex,
            foid="shadow",
            asset=asset,
            shares=shares,
            price=price,
            amount=price * shares,
            tm=tm or self._bar_time or default_tm,
            side=side,
            cid="shadow",
            fee=fee,
        )
        self.trades.append(
            {
                "date": self._trade_date.isoformat(),
                "tm": trade.tm.replace(tzinfo=None).isoformat(timespec="seconds"),
                "asset": asset,
                "side": side.value,
                "shares": shares,
                "price": price,
                "amount": trade.amount,
                "fee": fee,
            }
        )
        return trade

    async def buy(
        self,
        asset: str,
        shares: int | float,
        price: float = 0,
        order_time: datetime.datetime | None = None,
        timeout: float = 0.5,
        **kwargs: Any,
    ) -> ExecutionResult:
        shares = self._lot_shares(shares)
        fill = self._fill_price(asset, OrderSide.BUY, float(price or 0))
        if fill <= 0:
            return ExecutionResult.empty()
        amount = fill * shares
        fee = self._fee(amount, OrderSide.BUY)
        if amount + fee > self._cash:
            raise InsufficientCash(asset, amount + fee, self._cash)
        self._cash -= amount + fee
        position = self._positions.get(asset)
        if position is None:
            position = Position(
                portfolio_id=self.portfolio_id,
                dt=self._trade_date,
                asset=asset,
                shares=0,
                avail=0,
                price=0,
                profit=0.0,
                mv=0.0,
            )
            self._positions[asset] = position
        total_shares = position.shares + shares
        position.price = (
            (position.shares * position.price + amount + fee) / total_shares
            if total_shares > 0
            else fill
        )
        position.shares = total_shares
        position.mv = total_shares * fill
        trade = self._record_trade(asset, OrderSide.BUY, shares, fill, fee, tm=order_time)
        return ExecutionResult(qt_oid=uuid.uuid4().hex, trades=[trade])

    async def sell(
        self,
        asset: str,
        shares: int | float,
        price: float = 0,
        order_time: datetime.datetime | None = None,
        timeout: float = 0.5,
        **kwargs: Any,
    ) -> ExecutionResult:
        shares = self._sell_shares(shares)
        position = self._positions.get(asset)
        if position is None or position.avail < shares:
            raise InsufficientPosition(security=asset, amount=shares)
        fill = self._fill_price(asset, OrderSide.SELL, float(price or 0))
        if fill <= 0:
            return ExecutionResult.empty()
        amount = fill * shares
        fee = self._fee(amount, OrderSide.SELL)
        self._cash += amount - fee
        position.shares -= shares
        position.avail -= shares
        position.mv = max(0.0, position.shares * fill)
        if position.shares <= 0:
            self._positions.pop(asset, None)
        trade = self._record_trade(asset, OrderSide.SELL, shares, fill, fee, tm=order_time)
        return ExecutionResult(qt_oid=uuid.uuid4().hex, trades=[trade])

    async def buy_amount(
        self,
        asset: str,
        amount: int | float,
        price: int | float = 0,
        order_time: datetime.datetime | None = None,
        timeout: float = 0.5,
        **kwargs: Any,
    ) -> ExecutionResult:
        """Size a cash budget the way the backtest will fill it.

        A ``next_open`` order is priced against the worst case — the day's
        upper limit — before the open is known, so the budget must be divided
        by that price and the fee load. Dividing by the eventual open instead
        would buy more shares in paper than the same order buys in backtest,
        and the two accounts would drift apart for a reason that is not the
        strategy's.
        """
        est_price = self._order_size_price(asset, price)
        if est_price <= 0:
            return ExecutionResult.empty()
        shares = affordable_lot(amount, est_price, lambda value: self._fee(value, OrderSide.BUY))
        if shares <= 0:
            return ExecutionResult.empty()
        return await self.buy(asset, shares, price=price, order_time=order_time)

    def _order_size_price(self, asset: str, price: int | float) -> float:
        """Worst-case unit price used to convert a cash budget into shares.

        A queued order is priced before the open, so the upper limit is the
        worst price it may fill at. When no limit is on record the execution
        reference stands in: refusing to size would turn a missing limit into
        a silently skipped order, which is not this broker's contract.
        """
        if float(price) > 0:
            return float(price)
        self._close_price(asset)
        if self._execution_queued():
            _, up_limit = self._limits(asset)
            if up_limit > 0:
                return up_limit
            return self._open_cache.get(asset, 0.0)
        return self._price_cache.get(asset, 0.0)

    async def sell_amount(
        self,
        asset: str,
        amount: int | float,
        price: int | float = 0,
        order_time: datetime.datetime | None = None,
        timeout: float = 0.5,
        **kwargs: Any,
    ) -> ExecutionResult:
        position = self.positions.get(asset)
        if position is None:
            return ExecutionResult.empty()
        fill = self._execution_reference_price(asset)
        if fill <= 0:
            return ExecutionResult.empty()
        shares = min(position.avail, int(float(amount) / fill / 100) * 100)
        if shares <= 0:
            return ExecutionResult.empty()
        return await self.sell(asset, shares, price=price, order_time=order_time)

    async def buy_percent(
        self,
        asset: str,
        percent: float,
        price: float = 0,
        order_time: datetime.datetime | None = None,
        timeout: float = 0.5,
        **kwargs: Any,
    ) -> ExecutionResult:
        """Buy a percentage of total assets using the shadow account."""
        if percent <= 0:
            return ExecutionResult.empty()
        return await self.buy_amount(
            asset, self._execution_total_assets() * percent, price, order_time, timeout
        )

    async def sell_percent(
        self,
        asset: str,
        percent: float,
        price: float = 0,
        order_time: datetime.datetime | None = None,
        timeout: float = 0.5,
        **kwargs: Any,
    ) -> ExecutionResult:
        """Sell a percentage of the held position using the shadow account."""
        position = self.positions.get(asset)
        if position is None or percent <= 0:
            return ExecutionResult.empty()
        shares = position.shares if percent >= 0.9999 else position.shares * percent
        return await self.sell(asset, shares, price, order_time, timeout)

    async def trade_target_pct(
        self,
        asset: str,
        target_pct: float,
        price: float = 0,
        order_time: datetime.datetime | None = None,
        timeout: float = 0.5,
        **kwargs: Any,
    ) -> ExecutionResult:
        """Rebalance one asset to a target percentage of total assets."""
        reference = self._execution_reference_price(asset)
        if reference <= 0:
            return ExecutionResult.empty()
        position = self._positions.get(asset)
        current_value = position.shares * reference if position is not None else 0.0
        difference = self._execution_total_assets() * target_pct - current_value
        if difference > 0:
            return await self.buy_amount(asset, difference, price, order_time, timeout)
        if difference < 0:
            return await self.sell_amount(asset, -difference, price, order_time, timeout)
        return ExecutionResult.empty()

    async def cancel_order(self, qt_oid: str) -> None:
        """Shadow orders are matched immediately, so there is nothing to cancel."""
        return None

    async def cancel_all_orders(self, side: OrderSide | None = None) -> int:
        """Shadow orders are matched immediately, so there is nothing to cancel."""
        return 0

    def get_ticks(self, asset: str, count: int) -> pl.DataFrame:
        """Tick data is not available to the daily shadow matcher."""
        return pl.DataFrame()


__all__ = ["ShadowBroker"]
