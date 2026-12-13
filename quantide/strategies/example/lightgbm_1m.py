"""Monthly LightGBM ranking strategy (``LightGBM1MStrategy``).

Decides after the last trading day of a closed month, executes at the next
month's first trading day open, and trains on next-month cross-sectional ranks
whose exit point is the month after.  It reuses the monthly intent store and
``next_open`` execution of ``MonthlyMAStrategy`` so both monthly strategies
share one durable path.
"""

from __future__ import annotations

import datetime
from collections.abc import Callable
from typing import Any, cast

import polars as pl

from quantide.core.enums import FrameType
from quantide.core.ports.broker import StrategyBroker
from quantide.core.strategy import BaseStrategy
from quantide.data.datasets.example_pool import EXAMPLE_POOL_30M
from quantide.data.datasets.schema import DatasetId
from quantide.service.monthly_bars import MonthlySeries, aggregate_monthly
from quantide.service.monthly_intents import (
    MonthlyIntentStore,
    intent_key,
    intent_namespace,
    monthly_intent_store,
    position_shares,
)
from quantide.strategies.example._ml_monthly import (
    DEFAULT_MONTH_WINDOW,
    MONTHLY_FEATURE_IDS,
    REQUIRED_DATASETS_1M,
    MonthlyRankModel,
    completed_month_ends,
    month_end_factor_features,
    month_end_features,
    monthly_feature_panel,
    monthly_identity,
    monthly_intent_payload,
    monthly_rank_labels,
    submit_monthly_intent,
)


class LightGBM1MStrategy(BaseStrategy):
    """月线机器学习选股：在已闭合月末排序标的池，下月首个交易日开盘调仓。"""

    BAR_INTERVAL = "1M"
    STRATEGY_ID = "LightGBM1MStrategy"
    VERSION = "1.0.0"
    DISPLAY_NAME = "月线机器学习选股"
    fill_timing = "next_open"
    REQUIRED_DATASETS: tuple[DatasetId, ...] = REQUIRED_DATASETS_1M
    HISTORY_TRADING_DAYS = 800
    #: D-40/FR-6002: accept preset-selected 1d factors.
    SUPPORTS_FEATURE_SELECTION = True
    #: No preset keeps the hand-written monthly features unchanged.
    DEFAULT_FEATURES: tuple[str, ...] = MONTHLY_FEATURE_IDS
    # This complete ordered plan is computed by the model, not by factor plugins.
    INTERNAL_FEATURES: tuple[str, ...] = MONTHLY_FEATURE_IDS
    PARAMS: dict[str, Any] = {
        "pool": list(EXAMPLE_POOL_30M),
        "top_k": 3,
        "train_months": DEFAULT_MONTH_WINDOW,
        "retrain_months": 12,
        "invest_amount": 100_000,
        "min_history_months": 13,
    }

    @staticmethod
    def default_config() -> dict[str, Any]:
        return dict(LightGBM1MStrategy.PARAMS)

    def __init__(
        self,
        broker: StrategyBroker,
        config: dict[str, Any],
        *,
        store: MonthlyIntentStore | None = None,
        history_loader: Callable[[datetime.date], Any] | None = None,
        model: MonthlyRankModel | None = None,
    ) -> None:
        super().__init__(broker, config)
        supplied = config.get("bar_interval")
        if supplied is not None and str(supplied) != "1M":
            raise ValueError("LightGBM1MStrategy only supports the 1M interval")
        pool = config.get("pool")
        self.pool = tuple(str(asset) for asset in (pool or EXAMPLE_POOL_30M))
        self.top_k = max(1, int(config.get("top_k", 3)))
        self.train_months = max(1, int(config.get("train_months", DEFAULT_MONTH_WINDOW)))
        self.retrain_months = max(1, int(config.get("retrain_months", 12)))
        self.invest_amount = float(config.get("invest_amount", 100_000))
        self.min_history_months = max(2, int(config.get("min_history_months", 13)))
        self.feature_ids, self.feature_source = self._resolve_feature_plan(config)
        self._daily_features = self.feature_source == "preset"
        self.lifecycle, self.account_id = monthly_identity(broker, config)
        self.strategy_id = f"{self.__class__.__module__}.{self.__class__.__name__}"
        params = {
            "bar_interval": self.BAR_INTERVAL,
            "pool": list(self.pool),
            "top_k": self.top_k,
            "train_months": self.train_months,
            "retrain_months": self.retrain_months,
            "invest_amount": self.invest_amount,
            "min_history_months": self.min_history_months,
        }
        if self._daily_features:
            # A preset changes the model and the intents it produces, so it must
            # change the durable namespace too.
            params["features"] = list(self.feature_ids)
        self.params = params
        self.namespace = intent_namespace(
            self.lifecycle, self.account_id, self.strategy_id, self.VERSION, self.params
        )
        self._store = store or monthly_intent_store
        self._history_loader = history_loader or self._daily_history
        self._model = model or MonthlyRankModel(feature_ids=self.feature_ids)
        self._last_retrain: datetime.date | None = None
        self._history_warned = False
        self._decision: dict[str, Any] | None = None
        self._decision_features: dict[str, dict[str, float]] = {}
        self._factor_panel: dict[datetime.date, dict[str, dict[str, float]]] = {}

    @staticmethod
    def _resolve_feature_plan(config: dict[str, Any]) -> tuple[tuple[str, ...], str]:
        """Resolve the model features: preset 1d factors or the monthly defaults."""
        requested = config.get("features")
        if not requested or tuple(str(name) for name in requested) == MONTHLY_FEATURE_IDS:
            return MONTHLY_FEATURE_IDS, "monthly_default"
        from quantide.factors.registry import factor_intervals_map, resolve_feature_selection

        selected = tuple(resolve_feature_selection(list(requested), "1M"))
        intervals = factor_intervals_map(selected)
        unsupported = [name for name in selected if intervals.get(name) != "1d"]
        if unsupported:
            raise ValueError(f"1M 预设当前仅支持 1d 因子: {', '.join(unsupported)}")
        return selected, "preset"

    async def init(self) -> None:
        self.log(
            f"LightGBM1MStrategy initialized for {len(self.pool)} assets "
            f"(top_k={self.top_k}, train_months={self.train_months})"
        )

    async def on_bar(self, tm: datetime.datetime) -> None:
        """Execute due intents, then decide once per closed month."""
        self._decision = None
        self._decision_features = {}
        self._factor_panel = {}
        day = tm.date() if isinstance(tm, datetime.datetime) else tm
        await self._execute_due(day)
        from quantide.service.execution_clock import session_close_time

        if isinstance(tm, datetime.datetime) and tm.time() < session_close_time(day=day):
            return
        if not self._is_month_end(day):
            return
        if not self.pool:
            return
        daily = self._history_loader(day)
        if daily.is_empty():
            if not self._history_warned:
                self.log("No daily bars for the pool; check pool", level="WARNING")
                self._history_warned = True
            self._publish(day, "awaiting_data", [], waiting_on="daily_bars")
            return
        calendar = self._calendar_days(day)
        series = aggregate_monthly(daily, calendar, as_of=day)
        series = {
            asset: history
            for asset, history in series.items()
            if month_series_closed(history) >= self.min_history_months
        }
        if not series:
            self._publish(day, "awaiting_data", [], waiting_on="min_history_months")
            return
        labels = monthly_rank_labels(series, calendar, as_of=day)
        if self._daily_features:
            self._factor_panel = month_end_factor_features(
                daily, calendar, self.feature_ids, as_of=day
            )
        self._maybe_retrain(day, labels, series)
        if not self._model.ready:
            self._publish(day, "awaiting_data", [], waiting_on="training_samples")
            return
        features = (
            self._factor_panel.get(datetime.date(day.year, day.month, 1), {})
            if self._daily_features
            else month_end_features(series)
        )
        self._decision_features = {asset: row for asset, row in features.items() if asset in series}
        ranking = self._model.rank(self._decision_features)
        self._publish(day, "ready" if ranking else "empty", ranking)
        if not ranking:
            return
        await self._rebalance(day, ranking[: self.top_k])

    def _publish(
        self, day: datetime.date, status: str, ranking: list[str], *, waiting_on: str = ""
    ) -> None:
        """Publish the month's selection so the shadow and signal stores see it."""
        self._decision = {
            "signal_date": day.isoformat(),
            "status": status,
            "candidates": [
                {"asset": asset, "rank": index + 1} for index, asset in enumerate(ranking)
            ],
            "targets": ranking[: self.top_k],
            "data_cutoff": day.isoformat(),
            "engine": "LightGBM" if self._model.ready else "",
            **({"waiting_on": waiting_on} if waiting_on else {}),
            "model_ref": "",
            "feature_ids": list(self.feature_ids),
            "feature_source": self.feature_source,
        }

    def _is_month_end(self, day: datetime.date) -> bool:
        """Whether ``day`` is the closed month's last trading day.

        The authoritative calendar decides the month end; the last session
        visible up to ``day`` is never used as a substitute.  When the calendar
        stops inside ``day``'s month, the month is not proven closed, so no new
        month-end signal is produced.
        """
        from quantide.data.models.calendar import calendar

        if calendar.day_frames is None or not calendar.is_trade_day(day):
            return False
        month_start = datetime.date(day.year, day.month, 1)
        raw_ends = calendar.month_frames.to_pylist() if calendar.month_frames is not None else []
        ends = cast("list[datetime.date]", raw_ends)
        return completed_month_ends(ends).get(month_start) == day

    def _history_trading_days(self) -> int:
        """Reserve complete months even if the user requests more than the default lookback."""
        # A calendar month has at most 23 weekdays; allow one partial leading month.
        return max(self.HISTORY_TRADING_DAYS, (self.min_history_months + 1) * 23)

    def _calendar_days(self, day: datetime.date) -> tuple[datetime.date, ...]:
        from quantide.data.models.calendar import calendar

        start = calendar.day_shift(day, -self._history_trading_days())
        return tuple(calendar.get_trade_dates(start, calendar.day_shift(day, 40)))

    def _maybe_retrain(
        self,
        day: datetime.date,
        labels: dict[datetime.date, dict[str, float]],
        series: dict[str, Any],
    ) -> None:
        """Retrain on matured months, with features rebuilt per signal month.

        The feature panel is causal by construction: each signal month's
        features only read the months that had closed by then, so the booster
        can never learn from a month it would not have seen live.
        """
        if self._last_retrain is not None:
            elapsed = (day.year - self._last_retrain.year) * 12
            if elapsed + day.month - self._last_retrain.month < self.retrain_months:
                return
        if len(labels) < 2:
            return
        if self._daily_features:
            features = {month: self._factor_panel.get(month, {}) for month in sorted(labels)}
        else:
            features = monthly_feature_panel(series, list(labels))
        self._model.fit(
            labels,
            window=self.train_months,
            features=features,
            feature_ids=self.feature_ids,
        )
        if self._model.ready:
            self._last_retrain = day

    async def _rebalance(self, day: datetime.date, targets: list[str]) -> None:
        held = {
            asset: int(position_shares(self.broker, asset))
            for asset in self.pool
            if position_shares(self.broker, asset) > 0
        }
        for asset, shares in held.items():
            if asset not in targets:
                await self._enqueue(day, asset, "sell", shares)
        for asset in targets:
            if position_shares(self.broker, asset) > 0:
                continue
            await self._enqueue(day, asset, "buy", 0)

    async def _enqueue(self, day: datetime.date, asset: str, direction: str, shares: int) -> None:
        execute_date = self._next_trade_day(day)
        if execute_date is None:
            return
        key = intent_key(self.namespace, asset, day, direction)
        if self._store.seen(key):
            return
        self._store.enqueue(
            monthly_intent_payload(
                self,
                key=key,
                order_id=f"monthly-ml:{key}",
                asset=asset,
                signal_date=day,
                execute_date=execute_date,
                direction=direction,
                amount=self.invest_amount,
                shares=shares,
            )
        )
        self.log(f"{direction} {asset} at {day}, execute {execute_date}")

    def _next_trade_day(self, day: datetime.date) -> datetime.date | None:
        from quantide.data.models.calendar import calendar

        window = calendar.get_trade_dates(calendar.day_shift(day, 1), calendar.day_shift(day, 15))
        return next((candidate for candidate in window if candidate > day), None)

    async def _submit(self, intent: dict[str, Any], day: datetime.date) -> None:
        await submit_monthly_intent(self, intent, day)

    async def _execute_due(self, day: datetime.date) -> None:
        for intent in self._store.due(day, namespace=self.namespace):
            await self._submit(intent, day)

    def _daily_history(self, day: datetime.date) -> pl.DataFrame:
        from quantide.data.models.calendar import calendar
        from quantide.data.models.daily_bars import daily_bars

        start = calendar.day_shift(day, -self._history_trading_days())
        return daily_bars.get_bars_in_range(
            start, day, assets=list(self.pool), adjust=None, eager_mode=True
        )


def strategy_interval() -> FrameType:
    return FrameType.MONTH


def month_series_closed(series: MonthlySeries) -> int:
    """Expose the closed-month count for tests and diagnostics."""
    return len(series.closed)
