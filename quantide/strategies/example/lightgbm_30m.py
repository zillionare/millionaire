"""30-minute LightGBM ranking strategy (``LightGBM30mStrategy``).

A complete intraday strategy: every closed slot scores the pool with a
cross-sectional LightGBM ranker, holds the top ``k``, and respects A-share
T+1 at the *fill* moment — never relying on the broker to reject a bad sell.

Design points that come straight from the v0.5-003 contract:

* **Same code path everywhere** (story §3.2.1): backtest, shadow-run and paper
  all call :meth:`LightGBM30mStrategy.on_bar` with closed bars.
* **T+1 labels** (FR-5304): trained on the next-day-first-bar-open exit from
  :mod:`quantide.strategies.example._ml_intraday_labels`, never a same-day
  round trip.
* **Purged training** (FR-5307): only labels whose exit bar already closed at
  the decision instant enter the model, and ``embargo_bars`` additionally
  excludes the newest closed decision slots (default 1) so a label cannot share
  the boundary bar with the decision it trains for.
* **Deterministic** (D-22): single-threaded LightGBM, fixed seed.
* **No silent degradation** (FR-5303): a missing pool bar or a missing model
  skips the slot and records why; the strategy never invents data.
"""

from __future__ import annotations

import datetime
from typing import Any

import polars as pl

from quantide.core.enums import FrameType
from quantide.core.ports.broker import StrategyBroker
from quantide.core.strategy import BaseStrategy
from quantide.data.datasets.example_pool import EXAMPLE_POOL_30M
from quantide.data.datasets.schema import DatasetId
from quantide.service.close_decision import (
    CloseDecision,
    close_data_cutoff,
    order_time,
    resolve_close_decision,
)
from quantide.strategies.example._ml_intraday import (
    DEFAULT_DAILY_FEATURES,
    MINUTE_LABEL_SPEC,
    DecisionExplanationContext,
    ExplanationUnavailable,
    InsufficientMinuteTrainingData,
    MinuteRankModel,
    bind_feature_columns,
    build_minute_panel,
    cross_interval_missing,
    explain_slot,
    rank_cross_section,
    standardize_panel,
    training_rows,
)
from quantide.strategies.example._ml_intraday_labels import available_to_sell
from quantide.strategies.templates._pending import has_pending_order

#: Datasets this strategy cannot run without (FR-5307).
REQUIRED_DATASETS_30M: tuple[DatasetId, ...] = (
    "bars:1d",
    "bars:30m",
    "security_list",
    "st_status",
    "limit_price",
    "adj_factor",
)
#: Pool-size bounds from FR-5302.2; out-of-range is rejected, never truncated.
POOL_MIN = 20
POOL_MAX = 50
#: Sessions of history the replay must sign before the window (R-09): the 480-bar
#: training window is ~60 sessions, plus a factor warm-up, plus margin.
WARMUP_SESSIONS = 80
#: 30m decision slots per trading session (10:00 … 15:00, lunch excluded).
SLOTS_PER_SESSION = 8
#: Daily-factor warm-up.  ``ma20_slope`` (20-session mean shifted 5 sessions)
#: and ``vol_ratio_5_20`` fix a floor of ~25 sessions before the first window bar.
DAILY_WARMUP_SESSIONS = 25


class LightGBM30mStrategy(BaseStrategy):
    """30 分钟截面机器学习策略：每个已闭合槽位对池内标的打分排序，持有排名靠前的少数标的。"""

    BAR_INTERVAL = "30m"
    STRATEGY_ID = "LightGBM30mStrategy"
    VERSION = "2.0.0"
    DISPLAY_NAME = "30 分钟机器学习选股"
    fill_mode = "next_open"
    REQUIRED_DATASETS: tuple[DatasetId, ...] = REQUIRED_DATASETS_30M
    #: History sessions the local replay must sign before the window (R-09).
    WARMUP_SESSIONS = WARMUP_SESSIONS
    #: D-40: accept preset-selected factors (30m + daily), like the 1d strategy.
    SUPPORTS_FEATURE_SELECTION = True
    #: Narrow reproducible TreeSHAP interface (actual run model + frozen slot).
    #: Strict source-interval ablation captures these explanations at decision
    #: time through ``quantide.service.decision_attribution``; the legacy
    #: date-based report path still has no slot and stays ``decision_slot_only``.
    DECISION_ATTRIBUTION = "treeshap"
    #: How many recent decision slots keep their model instance and frozen input
    #: for the interactive ``explain_decision`` interface.  The ablation collector
    #: is separate and bounded by its own explicit record cap.
    EXPLANATION_SLOT_LIMIT = 32
    DEFAULT_FEATURES: tuple[str, ...] = (
        "m30_open_return",
        "m30_vwap_dev",
        "m30_volume_ratio",
        "m30_realized_vol",
        "m30_limit_distance",
        *DEFAULT_DAILY_FEATURES,
    )
    PARAMS: dict[str, Any] = {
        "pool": list(EXAMPLE_POOL_30M),
        "top_k": 3,
        "invest_amount": 100_000,
        "train_window_bars": 480,
        "retrain_bars": 40,
        "embargo_bars": 1,
        "min_history_bars": 60,
        "fill_mode": "next_open",
        "slippage": 0.001,
    }

    @staticmethod
    def default_config() -> dict[str, Any]:
        return dict(LightGBM30mStrategy.PARAMS)

    def __init__(
        self,
        broker: StrategyBroker,
        config: dict[str, Any] | None = None,
        *,
        model: MinuteRankModel | None = None,
        execution: Any | None = None,
    ) -> None:
        merged = {**self.default_config(), **(config or {})}
        super().__init__(broker, merged)
        if config and str(config.get("bar_interval", "30m")) != "30m":
            raise ValueError("LightGBM30mStrategy only supports the 30m interval")
        #: The shared execution contract.  ``execution`` is injectable so the
        #: close-decision timing can be tested before the 30m cheat_on_close
        #: guard is lifted; production construction still resolves (and is
        #: rejected by) the same guard.
        self.execution = execution or _resolve_execution(self.config, type(self))
        self.pool = tuple(dict.fromkeys(str(asset) for asset in merged["pool"]))
        if not POOL_MIN <= len(self.pool) <= POOL_MAX:
            raise ValueError(
                f"30 分钟标的池规模必须在 {POOL_MIN}–{POOL_MAX} 之间，当前 {len(self.pool)}"
            )
        self.top_k = max(1, int(merged["top_k"]))
        self.invest_amount = float(merged["invest_amount"])
        self.train_window_bars = max(1, int(merged["train_window_bars"]))
        self.retrain_bars = max(1, int(merged["retrain_bars"]))
        #: Decision slots reserved between the newest training exit and the
        #: decision instant (interfaces §9, default 1).  See ``training_rows``.
        self.embargo_bars = max(0, int(merged.get("embargo_bars", 0)))
        self.min_history_bars = max(2, int(merged["min_history_bars"]))
        self._minute_features, self._daily_features = self._split_feature_ids(merged)
        self._bindings = bind_feature_columns(self._minute_features, self._daily_features)
        self.feature_ids = tuple(binding.input_column for binding in self._bindings)
        self._cross_interval_columns = tuple(
            binding.input_column for binding in self._bindings if binding.cross_interval
        )
        self._model = model
        self._panel: pl.DataFrame | None = None
        self._earliest_bar: datetime.datetime | None = None
        self._last_retrain_slot: datetime.datetime | None = None
        self._retrain_reason = ""
        self._decision: dict[str, Any] | None = None
        # Bounded in-memory capture of the model instance and the exact frozen
        # input used for recent slots.  Models are never persisted, so a later
        # slot can still be explained without a replayed look-alike.
        self._decision_contexts: dict[str, DecisionExplanationContext] = {}
        self._data_missing = False
        self._panel_enabled = True

    async def init(self) -> None:
        self.log(
            f"LightGBM30mStrategy initialized: pool={len(self.pool)} top_k={self.top_k} "
            f"train_window_bars={self.train_window_bars}"
        )

    @staticmethod
    def _split_feature_ids(config: dict[str, Any]) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Split config/preset factors into 30m and 1d lists by source interval (N-2, D-40)."""
        requested = config.get("features")
        if not requested:
            from quantide.factors.minute_factors import MINUTE_FACTOR_IDS

            return tuple(MINUTE_FACTOR_IDS), DEFAULT_DAILY_FEATURES
        from quantide.factors.registry import factor_intervals_map, resolve_feature_selection

        selected = resolve_feature_selection(list(requested), "30m")
        if tuple(requested) == LightGBM30mStrategy.DEFAULT_FEATURES and set(selected) == set(
            LightGBM30mStrategy.DEFAULT_FEATURES
        ):
            from quantide.factors.minute_factors import MINUTE_FACTOR_IDS

            return tuple(MINUTE_FACTOR_IDS), DEFAULT_DAILY_FEATURES
        intervals = factor_intervals_map(selected)
        minute = tuple(name for name in selected if intervals.get(name) == "30m")
        daily = tuple(name for name in selected if intervals.get(name) != "30m")
        return minute, daily

    @staticmethod
    def _resolve_feature_ids(config: dict[str, Any]) -> tuple[str, ...]:
        """Resolve model input columns (30m IDs + ``*_d1`` daily panel columns)."""
        minute, daily = LightGBM30mStrategy._split_feature_ids(config)
        return tuple(binding.input_column for binding in bind_feature_columns(minute, daily))

    # --------------------------------------------------------------- data
    def _session_start(self, tm: datetime.datetime) -> datetime.datetime:
        """Earliest bar of the current session, used to bound the fetch."""
        return datetime.datetime.combine(tm.date(), datetime.time(9, 30))

    def _history_window(self, tm: datetime.datetime) -> datetime.datetime:
        """Fetch enough closed bars for the training window (8 slots/day)."""
        days = max(2, self.train_window_bars // 8 + self.min_history_bars // 8 + 2)
        return tm - datetime.timedelta(days=days)

    def _history_bars(self) -> int:
        """Bars per asset to fetch so the matured window can be filled.

        The window is counted in distinct decision timestamps across the whole
        pool, and its most recent labels mature only after the next session's
        first bar.  Fetching exactly ``train_window_bars`` bars per asset would
        leave the purge short of that count, so add the label-maturity lag plus
        the factor warm-up; the per-timestamp window then trims any surplus.
        An ``embargo_bars > 0`` gap additionally drops the newest closed slots
        (a retrain at 10:00 excludes the whole ~8-bar batch exiting there), so
        fetch that many extra bars plus one session of margin.
        """
        headroom = self.train_window_bars + self.min_history_bars + SLOTS_PER_SESSION
        if self.embargo_bars > 0:
            headroom += SLOTS_PER_SESSION + self.embargo_bars
        return headroom

    def load_pool_bars(
        self,
        tm: datetime.datetime,
        *,
        include_forming_bar: bool = False,
        data_bar: datetime.datetime | None = None,
    ) -> pl.DataFrame:
        """Read every pool asset's closed 30m bars up to the decision's data bar.

        ``include_forming_bar`` is true only for the paper/live last-slot
        ``cheat_on_close`` decision: the view then appends the bucket that is
        still forming at ``tm`` (14:57), labelled with its would-be close
        (15:00).  ``data_bar`` is that bucket label; a backtest instead reads
        the stored final bar.  The previous closed bucket (14:30) is never
        returned as a substitute for either.
        """
        frames = []
        count = self._history_bars()
        for asset in self.pool:
            history = self.get_bars(
                asset,
                count=count,
                end_dt=tm,
                frame_type=FrameType.MIN30,
                include_forming_bar=include_forming_bar,
            )
            if history is not None and not history.is_empty():
                frames.append(history.with_columns(pl.lit(asset).alias("asset")))
        if not frames:
            self._earliest_bar = None
            return pl.DataFrame()
        frame = pl.concat(frames)
        # The minute view may hand back the bar close time; keep it a timestamp
        # so the T+1 label can address "this bar" explicitly.
        if frame.schema["date"] == pl.Date:
            frame = frame.with_columns(pl.col("date").cast(pl.Datetime("ms")))
        cutoff = _naive(data_bar) if data_bar is not None else _naive(tm)
        frame = frame.filter(pl.col("date") <= cutoff)
        earliest = frame["date"].min()
        # Anchor the daily-factor warm-up on the bar-count fetch's real span.
        self._earliest_bar = earliest if isinstance(earliest, datetime.datetime) else None
        return frame.sort(["date", "asset"])

    def load_daily_bars(
        self, tm: datetime.datetime, *, include_forming_bar: bool = False
    ) -> pl.DataFrame:
        """Read the daily factors' source bars (closed ``d-1`` bars only).

        The fetch must reach back far enough that the *oldest* minute bar in the
        training window still sees warm daily factors: several defaults
        (``ma20_slope`` = 20-session mean shifted 5 days, ``vol_ratio_5_20`` =
        20-session mean) need ~25 sessions before they are defined.  The minute
        window is fetched by *bar count*, which can reach further back than a
        calendar-day estimate, so the daily start is anchored on the earliest
        fetched minute bar (falling back to ``_history_window`` when unknown).
        """
        del include_forming_bar
        anchor = getattr(self, "_earliest_bar", None)
        base = anchor.date() if anchor is not None else self._history_window(tm).date()
        start = base - datetime.timedelta(days=self._daily_warmup_days())
        broker = self.broker
        getter = getattr(broker, "get_bars_range", None)
        if getter is not None:
            frame = getter(
                list(self.pool),
                start,
                tm.date(),
                adjust=None,
                include_forming_bar=False,
            )
            return pl.DataFrame() if frame is None else frame
        return pl.DataFrame()

    def _daily_warmup_days(self) -> int:
        """Calendar-day history to fetch *before* the training window starts.

        The longest built-in daily default is a 20-session rolling mean shifted by
        5 sessions (``ma20_slope``) and a 5/20-session mean ratio
        (``vol_ratio_5_20``), so the floor is 25 sessions.  Calendar days are
        longer than sessions, so double it and add a holiday margin to keep the
        window's very first decision bar warm.  Plugin daily features may need
        more; documented preset warm-ups are expected to stay within this bound.
        """
        return DAILY_WARMUP_SESSIONS * 2 + 10

    # --------------------------------------------------------------- model
    def _close_decision(self, tm: datetime.datetime) -> CloseDecision:
        """Resolve this callback's decision instant, data bar and source."""
        marker = getattr(self.broker, "_close_data_source", None)
        # Shadow historical replay marks itself ``final_close``; the paper
        # instance carries no marker and reads the forming bucket.  A backtest
        # broker is historical by construction (``_bt_start``).
        historical = marker == "final_close" or (
            marker != "forming" and getattr(self.broker, "_bt_start", None) is not None
        )
        return resolve_close_decision(
            tm,
            interval="30m",
            execution_mode=self.execution.mode,
            lead_minutes=self.execution.lead_minutes,
            backtest=historical,
            calendar=_calendar(),
        )

    def rebuild_panel(self, tm: datetime.datetime) -> pl.DataFrame:
        """Rebuild the minute panel plus daily factors for the current slot."""
        decision = self._close_decision(tm)
        minutes = self.load_pool_bars(
            tm,
            include_forming_bar=decision.source == "forming",
            data_bar=decision.data_bar,
        )
        if minutes.is_empty():
            self._data_missing = True
            return pl.DataFrame()
        daily = (
            self.load_daily_bars(tm, include_forming_bar=False)
            if self._daily_features
            else pl.DataFrame()
        )
        panel = build_minute_panel(
            minutes,
            daily,
            feature_ids=self._minute_features,
            daily_features=self._daily_features,
            execution_mode=self.execution.mode,
            calendar=_calendar(),
            adjusted_minutes=True,
        )
        self._panel = standardize_panel(
            panel,
            feature_ids=self._minute_features,
            daily_features=self._daily_features,
        )
        return self._panel

    def maybe_retrain(self, tm: datetime.datetime, elapsed_bars: int) -> bool:
        """Retrain when the model is missing or the decision-bar clock says it is due."""
        elapsed = decision_bars_since(self._last_retrain_slot, tm, _calendar())
        due = self._model is None or elapsed >= self.retrain_bars
        del elapsed_bars
        if not due or self._panel is None:
            return False
        rows = training_rows(
            self._panel,
            tm,
            train_window_bars=self.train_window_bars,
            feature_ids=self.feature_ids,
            cross_interval_columns=self._cross_interval_columns,
            embargo_bars=self.embargo_bars,
        )
        try:
            self._model = MinuteRankModel(bindings=self._bindings).fit(
                rows, embargo_bars=self.embargo_bars
            )
        except InsufficientMinuteTrainingData as exc:
            self._retrain_reason = str(exc)
            self.log(f"暂不训练：{exc}", level="WARNING")
            return False
        self._last_retrain_slot = tm
        self._retrain_reason = ""
        return True

    # -------------------------------------------------------------- trading
    async def on_bar(self, tm: datetime.datetime) -> None:
        """Decide once per closed slot (backtest) or at close − n (paper/live).

        The shared :func:`resolve_close_decision` contract decides which bucket
        the model reads: the final close of the last slot in a backtest, the
        forming last slot on paper/live, and the closed signal bar for
        ``next_open``.  The previous closed bucket is never substituted.
        """
        self._decision = None
        self._data_missing = False
        if not self._panel_enabled:
            return
        decision = self._close_decision(tm)
        if decision.missed_window:
            # The close window is gone: never back-date a read, substitute the
            # previous closed bucket, or send a post-close catch-up order.
            self.log(
                f"收盘前决策窗口已错过（计划 {decision.planned_time:%H:%M}），本次不补发",
                level="WARNING",
            )
            return
        if not decision.decides_now:
            # A cheat_on_close backtest is replayed at every closed bucket; only
            # the final boundary carries the final close this contract reads.
            return
        panel = self.rebuild_panel(tm)
        if panel.is_empty():
            self._publish(decision, "awaiting_data", [], reason="本次槽位没有可用的 30 分钟行情")
            return
        slot = panel.filter(pl.col("date") == decision.data_bar)
        if slot.is_empty():
            # The feed did not provide the bar this decision must read.
            self._publish(decision, "awaiting_data", [], reason="决策所需槽位没有行情")
            return
        if self._daily_features and cross_interval_missing(slot, self._daily_features):
            # D-39: all daily factors null is a data gap, never a zero score.
            self._data_missing = True
            self.log("跨周期日线因子缺失，本槽位不决策", level="WARNING")
            self._publish(decision, "awaiting_data", [], reason="跨周期日线因子缺失")
            return
        if self._model is None or self._retrain_due(decision.data_bar):
            self.maybe_retrain(decision.data_bar, 0)
        if self._model is None:
            self._publish(
                decision, "awaiting_data", [], reason=self._retrain_reason or "模型尚未就绪"
            )
            return
        # Score the exact frozen slot frame and remember the model instance that
        # produced it, so an explanation can never substitute a retrained model.
        scores = self._model.score(slot)
        self._remember_decision_context(decision.data_bar, slot)
        ranked = rank_cross_section(slot, scores)
        targets = [row["asset"] for row in ranked[: self.top_k]]
        self._publish(decision, "ready" if ranked else "empty", ranked, targets=targets)
        # Capture from this exact model + frozen slot at decision time.  The
        # collector is bounded and independent of EXPLANATION_SLOT_LIMIT, so a
        # long run is never silently reduced to its last 32 slots.
        from quantide.service.decision_attribution import capture_decision

        capture_decision(self._model, slot, _naive(decision.data_bar), targets)
        await self._rebalance(ranked, set(targets), order_time(decision))

    def _remember_decision_context(self, tm: datetime.datetime, slot: pl.DataFrame) -> None:
        """Bind this slot to its actual model instance and frozen input."""
        if self._model is None:
            return
        key = _naive(tm).isoformat()
        self._decision_contexts[key] = DecisionExplanationContext(
            slot=_naive(tm),
            model=self._model,
            cross_section=slot.clone(),
        )
        while len(self._decision_contexts) > self.EXPLANATION_SLOT_LIMIT:
            self._decision_contexts.pop(next(iter(self._decision_contexts)))

    def explain_decision(
        self, asset: str, slot: datetime.datetime | str | None = None
    ) -> dict[str, Any]:
        """Explain one asset using the actual model that scored ``slot``.

        This is the narrow interface for the reproducible TreeSHAP slice: it
        only ever reads a context captured during this run.  When the model is
        untrained or the slot/input cannot be matched it raises
        :class:`ExplanationUnavailable` — it never retrains, never uses a linear
        stand-in and never invents a ``model_ref``.
        """
        if not self._decision_contexts:
            raise ExplanationUnavailable("no_decision", "本次运行尚未产生可解释的槽位")
        if slot is None:
            key = max(self._decision_contexts)
        else:
            requested = (
                _naive(slot)
                if isinstance(slot, datetime.datetime)
                else _naive(datetime.datetime.fromisoformat(str(slot)))
            )
            key = requested.isoformat()
        context = self._decision_contexts.get(key)
        if context is None:
            raise ExplanationUnavailable("slot_mismatch", f"槽位 {key} 未被本次运行的同一模型捕获")
        return explain_slot(context.model, context.cross_section, asset, slot=context.slot)

    def explanation_slots(self) -> tuple[str, ...]:
        """Slots currently captured for the narrow explanation interface."""
        return tuple(sorted(self._decision_contexts))

    def _retrain_due(self, tm: datetime.datetime) -> bool:
        if self._model is None or self._last_retrain_slot is None:
            return True
        elapsed = decision_bars_since(self._last_retrain_slot, tm, _calendar())
        return elapsed >= self.retrain_bars

    def _publish(
        self,
        decision: CloseDecision,
        status: str,
        ranked: list[dict[str, Any]],
        *,
        targets: list[str] | None = None,
        reason: str = "",
    ) -> None:
        self._decision = {
            "signal_date": decision.data_bar.date().isoformat(),
            "slot": decision.data_bar.isoformat(),
            "planned_time": decision.planned_time.isoformat(),
            "callback_time": decision.callback_time.isoformat(),
            "data_source": decision.source,
            "status": status,
            "candidates": [
                {"asset": row["asset"], "score": row["score"], "rank": row["rank"]}
                for row in ranked
            ],
            "targets": (
                targets if targets is not None else [row["asset"] for row in ranked[: self.top_k]]
            ),
            "data_cutoff": close_data_cutoff(decision).isoformat(),
            "order_time": order_time(decision).isoformat(),
            "engine": "LightGBM",
            "model_ref": "",
            "waiting_on": reason,
        }

    async def _rebalance(
        self, ranked: list[dict[str, Any]], targets: set[str], tm: datetime.datetime
    ) -> None:
        """Sell holdings that fell out of the target set, then fill empty slots."""
        exiting = await self._sell_non_targets(targets, tm)
        await self._buy_targets(ranked, tm, exiting)

    async def _sell_non_targets(self, targets: set[str], tm: datetime.datetime) -> set[str]:
        """Sell unlockable holdings that left the target set; return their assets."""
        exiting: set[str] = set()
        for asset, position in list(self.broker.positions.items()):
            if asset in targets or has_pending_order(self.broker, asset):
                continue
            allowed = available_to_sell(
                {"shares": getattr(position, "shares", 0), "bought_on": None},
                fill_time=_naive(tm),
            )
            # A lot held from a previous session is sellable; a lot bought today
            # has avail=0 from the broker and is skipped here, so no illegal
            # order is ever sent (not sent-and-rejected).
            sellable = min(allowed, int(getattr(position, "avail", 0) or 0))
            if sellable <= 0:
                continue
            exiting.add(asset)
            await self.broker.sell(asset, sellable, price=0, order_time=tm)
        return exiting

    async def _buy_targets(
        self,
        ranked: list[dict[str, Any]],
        tm: datetime.datetime,
        exiting: set[str] | None = None,
    ) -> None:
        # A holding whose sell is already queued no longer occupies a slot; a
        # buy in the same slot must not be blocked by it until the fill.
        held = {
            asset
            for asset, position in self.broker.positions.items()
            if float(getattr(position, "shares", 0) or 0) > 0
        } - (exiting or set())
        empty_slots = self.top_k - len(held)
        if empty_slots <= 0:
            return
        cash_share = float(self.broker.cash) * 0.98 / empty_slots
        # ``invest_amount`` is the per-slot ceiling; low cash still splits the
        # available balance evenly across the empty slots.
        budget = min(self.invest_amount, cash_share) if self.invest_amount > 0 else cash_share
        if budget <= 500.0:
            return
        bought = 0
        for row in ranked:
            if bought >= empty_slots:
                break
            asset = row["asset"]
            if asset in held or has_pending_order(self.broker, asset):
                continue
            await self.broker.buy_amount(asset, budget, price=0, order_time=tm)
            bought += 1


def session_bars_since(last: datetime.datetime | None, current: datetime.datetime) -> int:
    """Count closed 30m bars between two instants (8 per session, calendar days).

    Retained for callers that only have wall-clock days; the strategy's retrain
    clock uses :func:`decision_bars_since`, which counts trading sessions.
    """
    if last is None:
        return 1 << 30
    days = max(0, (current.date() - last.date()).days)
    same_day = 0
    if days == 0 and current > last:
        same_day = int((current - last).total_seconds() // 1800)
    return days * 8 + same_day


def slot_index(moment: datetime.datetime) -> int:
    """Return the decision-slot ordinal (0–7) a 30m instant belongs to.

    Slots skip the lunch break, so a *natural* half-hour delta is wrong:
    ``11:30`` and ``13:30`` are one decision bar apart, not four.  A close-minus-n
    decision (``14:57``) maps to the closing ``15:00`` slot, i.e. the same slot as
    a final-close decision, so both surfaces advance the bar clock identically.
    """
    from quantide.service.local_minute_snapshot import MINUTE_SLOT_TIMES

    wall = _naive(moment).time()
    for index, slot in enumerate(MINUTE_SLOT_TIMES):
        if wall <= slot:
            return index
    return len(MINUTE_SLOT_TIMES) - 1


def decision_bars_since(
    last: datetime.datetime | None,
    current: datetime.datetime,
    calendar: Any = None,
) -> int:
    """Count 30m decision bars between two instants.

    A decision bar is an actual session slot, counted across **trading** sessions
    and **slot ordinals**, not wall-clock time: the lunch break adds no bar
    (``11:30 → 13:30`` is 1), and a weekend/holiday adds no bar either
    (``Fri 15:00 → Mon 10:00`` is 1).  The exchange calendar supplies the session
    delta; when it is unavailable the count falls back to calendar days rather
    than silently treating a multi-day gap as zero.
    """
    if last is None:
        return 1 << 30
    last_wall = _naive(last)
    current_wall = _naive(current)
    last_slot = slot_index(last_wall)
    current_slot = slot_index(current_wall)
    if calendar is None:
        day_gap = max(0, (current_wall.date() - last_wall.date()).days)
        return max(0, day_gap * SLOTS_PER_SESSION + (current_slot - last_slot))
    try:
        prior_session = calendar.day_shift(last_wall.date(), 0)
        current_session = calendar.day_shift(current_wall.date(), 0)
        session_gap = calendar.count_trading_days(prior_session, current_session) - 1
    except Exception:
        session_gap = max(0, (current_wall.date() - last_wall.date()).days)
    session_gap = max(0, int(session_gap))
    return max(0, session_gap * SLOTS_PER_SESSION + (current_slot - last_slot))


def _naive(tm: datetime.datetime) -> datetime.datetime:
    """Exchange-local naive instant; persisted slots carry +08:00, bars do not."""
    if tm.tzinfo is None:
        return tm
    return tm.astimezone(datetime.timezone(datetime.timedelta(hours=8))).replace(tzinfo=None)


def _resolve_execution(config: dict[str, Any], strategy_cls: type[Any]) -> Any:
    """Resolve the shared execution plan (D-39 needs ``mode`` for alignment)."""
    from quantide.service.backtest_options import resolve_execution

    return resolve_execution(config, strategy_cls)


def _calendar() -> Any:
    """Return the exchange calendar used to decide the daily factor source day."""
    from quantide.data.models.calendar import calendar

    return calendar


__all__ = [
    "DEFAULT_DAILY_FEATURES",
    "LightGBM30mStrategy",
    "MINUTE_LABEL_SPEC",
    "POOL_MAX",
    "POOL_MIN",
    "REQUIRED_DATASETS_30M",
    "decision_bars_since",
    "session_bars_since",
    "slot_index",
]
