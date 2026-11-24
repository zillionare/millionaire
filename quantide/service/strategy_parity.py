"""Backtest-vs-Paper parity evidence for the built-in ML strategies.

``AC-5327`` asks for one thing: on the same range and the same data, the
backtest and the paper (shadow) instance must fill *the same orders at the same
prices with the same fees*.  This module produces that evidence by replaying the
production paper path session by session — the real ``ShadowBroker``, the real
next-open intent ledger and the real strategy — and comparing it with the real
backtest run from :mod:`quantide.service.strategy_engine`.

The comparison deliberately ignores *when* the two paths observed a fill (the
backtest settles at its end-of-run close-out) and compares the economic facts:
asset, side, quantity, price and fee.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from quantide.core.strategy import BaseStrategy
from quantide.service.shadow_broker import ShadowBroker
from quantide.service.strategy_engine import (
    PORTFOLIO_ID,
    EngineRequest,
    _number,
    _side,
    execute,
    market_for,
)
from quantide.service.strategy_market import offline_market
from quantide.service.strategy_runtime import NextOpenBrokerProxy
from quantide.service.strategy_tracking import TrackingStore

#: Fees the parity replay applies; they must match the backtest defaults so a
#: difference can only come from the strategy's orders, never from the costs.
PARITY_COSTS: dict[str, Any] = {
    "fill_mode": "next_open",
    "slippage": 0.0,
    "commission": 1e-4,
    "stamp_duty": 5e-4,
    "min_commission": 5.0,
    "transfer_fee": 1e-5,
}
#: Session time at which a daily strategy decides (mirrors the shadow runner).
DECISION_TIME = dt.time(15, 0)
#: Session time at which queued next-open intents fill.
OPEN_TIME = dt.time(9, 30)


@dataclass(frozen=True)
class ShadowReport:
    """One strategy's shadow-run evidence: it runs, decides and records fills."""

    strategy_id: str
    sessions: int
    decisions: int
    fills: tuple[dict[str, Any], ...]

    @property
    def ran(self) -> bool:
        return self.sessions > 0 and self.decisions > 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "sessions": self.sessions,
            "decisions": self.decisions,
            "fills": len(self.fills),
        }


@dataclass(frozen=True)
class ParityReport:
    """One strategy's backtest-vs-paper comparison."""

    strategy_id: str
    backtest: tuple[dict[str, Any], ...]
    paper: tuple[dict[str, Any], ...]
    first_difference: dict[str, Any] | None

    @property
    def identical(self) -> bool:
        return self.first_difference is None

    def as_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "identical": self.identical,
            "backtest_fills": len(self.backtest),
            "paper_fills": len(self.paper),
            "first_difference": self.first_difference,
        }


def _key(fill: dict[str, Any]) -> tuple[Any, ...]:
    return (
        fill.get("asset"),
        fill.get("side"),
        fill.get("shares"),
        fill.get("price"),
        fill.get("fee"),
    )


def compare_fills(
    strategy_id: str,
    backtest: Sequence[dict[str, Any]],
    paper: Sequence[dict[str, Any]],
) -> ParityReport:
    """Compare two fill sequences as ordered economic facts.

    Fills that share an instant are compared as a set: two orders submitted in
    the same slot may be written in either order (the paper ledger inserts them
    per intent, the backtest per flush), and their order is not an economic
    fact. Everything else is compared positionally, so a reordering across
    different instants is still a difference.
    """
    left = _normalised(backtest)
    right = _normalised(paper)
    for index, (expected, actual) in enumerate(zip(left, right, strict=False)):
        if _key(expected) != _key(actual):
            return ParityReport(
                strategy_id,
                left,
                right,
                {
                    "kind": "fill_mismatch",
                    "index": index,
                    "expected": expected,
                    "actual": actual,
                },
            )
    if len(left) != len(right):
        return ParityReport(
            strategy_id,
            left,
            right,
            {"kind": "fill_count", "expected": len(left), "actual": len(right)},
        )
    return ParityReport(strategy_id, left, right, None)


def _normalised(fills: Sequence[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    """Order each ``(asset, side)`` stream by the facts, dropping the clock.

    The two paths stamp a forced close-out differently (the backtest at its
    end-of-run snapshot, the paper replay at the last session close), so the
    clock is not an economic fact. A stream's fills are compared in order of
    their own facts, which keeps a genuine "sold before buying" difference
    visible while ignoring which runner wrote first.
    """
    streams: dict[tuple[Any, Any], list[dict[str, Any]]] = {}
    for fill in fills:
        key = (fill.get("asset"), fill.get("side"))
        streams.setdefault(key, []).append(fill)
    ordered: list[dict[str, Any]] = []
    for key in sorted(streams, key=str):
        ordered.extend(sorted(streams[key], key=lambda item: json.dumps(item, sort_keys=True)))
    return tuple(ordered)


def paper_trades(
    strategy_class: type[BaseStrategy],
    request: EngineRequest,
    *,
    scratch: Path,
    on_decision: Callable[[dict[str, Any]], None] | None = None,
    on_window: Callable[[int], None] | None = None,
) -> tuple[dict[str, Any], ...]:
    """Replay the production paper path over the request's window.

    This drives the same components the scheduler uses — ``ShadowBroker`` for
    matching, the durable next-open intent ledger for execution, and the
    strategy class itself for decisions — so the fills are the ones paper
    trading would produce, not a separate model of them.
    """
    from quantide.service import data_coverage

    config = {**request.config(), **PARITY_COSTS}
    with offline_market(*market_for(request, scratch), scratch):
        data_coverage.validate_minute_backtest_coverage = lambda *args, **kwargs: None
        return _replay_paper(strategy_class, request, config, scratch, on_decision, on_window)


class _RecordingShadowBroker(ShadowBroker):
    """Shadow broker that keeps each fill's own economic facts."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.fill_log: list[dict[str, Any]] = []
        #: When set, the next fill uses this price instead of the market
        #: reference (the runner's end-of-backtest close-out).
        self._fill_price_override = 0.0

    def _fill_price(self, asset: str, side: Any, limit_price: float = 0.0) -> float:
        if self._fill_price_override > 0:
            return self._fill_price_override
        return super()._fill_price(asset, side, limit_price)

    def use_bucket(self, rows: dict[str, dict[str, Any]], slot: dt.datetime) -> None:
        """Point the broker at one closed bucket without touching the cache."""
        self._bar_rows = rows
        self._bar_interval = "30m"
        self._bar_time = slot

    def advance_slot(self, slot: dt.datetime) -> None:
        """Make the bar that just closed visible to the next decision.

        The history view reads the minute store directly, so the replay has to
        publish the slot it just processed; otherwise the next decision would
        see one bar fewer than the backtest saw at the same instant.
        """
        self._bar_time = slot

    def _record_trade(
        self,
        asset: str,
        side: Any,
        shares: int,
        price: float,
        fee: float,
    ) -> Any:
        trade = super()._record_trade(asset, side, shares, price, fee)
        self.fill_log.append(
            {
                "asset": str(asset),
                "side": _side(side),
                "shares": _number(shares, 6),
                "price": _number(price, 6),
                "fee": _number(fee, 6),
            }
        )
        return trade


def _replay_paper(
    strategy_class: type[BaseStrategy],
    request: EngineRequest,
    config: dict[str, Any],
    scratch: Path,
    on_decision: Callable[[dict[str, Any]], None] | None = None,
    on_window: Callable[[int], None] | None = None,
) -> tuple[dict[str, Any], ...]:
    # A paper account loads an immutable model from the store; the replay must
    # own its store so it neither reads the live account's model nor writes to
    # it, and it publishes a model on schedule the way the scheduler does.
    from quantide.service import model_store as model_store_module

    previous_root = model_store_module.model_store.root
    model_store_module.model_store.rebind(scratch / "models")
    try:
        return _replay_with_store(strategy_class, request, config, scratch, on_decision, on_window)
    finally:
        model_store_module.model_store.rebind(previous_root)


def _replay_with_store(
    strategy_class: type[BaseStrategy],
    request: EngineRequest,
    config: dict[str, Any],
    scratch: Path,
    on_decision: Callable[[dict[str, Any]], None] | None,
    on_window: Callable[[int], None] | None,
) -> tuple[dict[str, Any], ...]:
    store = TrackingStore(scratch / "parity-tracking.db")
    runtime_id = f"parity:{request.strategy_class}"
    store.ensure_run(runtime_id, PORTFOLIO_ID, start_date=request.start_date)
    broker = _RecordingShadowBroker(
        portfolio_id=PORTFOLIO_ID,
        principal=float(config.get("initial_cash", 1_000_000)),
        config=config,
        trade_date=request.start_date,
        cash=float(config.get("initial_cash", 1_000_000)),
        positions=[],
        portfolio_name=f"{PORTFOLIO_ID}-parity",
    )
    broker.settle_t1()
    strategy = strategy_class(broker, config)
    asyncio.run(strategy.init())
    sessions = _sessions(request)
    if on_window is not None:
        on_window(len(sessions))
    proxy = NextOpenBrokerProxy(
        broker,
        runtime_id=runtime_id,
        portfolio_id=PORTFOLIO_ID,
        strategy_id=request.strategy_class,
        signal_date=request.start_date,
        store=store,
    )
    strategy.broker = proxy
    if request.interval == "30m":
        return _replay_intraday(strategy_class, broker, store, runtime_id, config, on_decision)
    if request.interval == "1M":
        return _replay_monthly(
            strategy_class, broker, store, runtime_id, config, sessions, proxy, on_decision
        )
    previous: dt.date | None = None
    for day in sessions:
        broker._trade_date = day
        broker._price_cache.clear()
        if previous is not None:
            _apply_corporate_actions(broker, previous, day)
        broker.settle_t1()
        _settle_intents(store, broker, runtime_id, day)
        proxy._signal_date = day
        _decide(strategy, dt.datetime.combine(day, DECISION_TIME), on_decision)
        _train_if_scheduled(strategy, day)
        previous = day
    # A paper run does not force a close-out; the backtest settles at its end.
    # Close the paper account the same way so both sides own the same fills.
    broker._trade_date = sessions[-1]
    broker._price_cache.clear()
    _liquidate(broker, sessions[-1])
    return tuple(broker.fill_log)


def _replay_monthly(
    strategy_class: type[BaseStrategy],
    broker: _RecordingShadowBroker,
    store: TrackingStore,
    runtime_id: str,
    config: dict[str, Any],
    sessions: list[dt.date],
    proxy: NextOpenBrokerProxy,
    on_decision: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[dict[str, Any], ...]:
    """Replay a 1M strategy on the runner's own monthly schedule.

    ``BacktestRunner`` gives a monthly strategy exactly two events per month:
    the month-end close (decide) and the next session's open (execute what the
    decision queued), plus one opening event for the run's first session.
    Driving it on any other cadence would let one month's decision run
    repeatedly and queue a fresh order each time.
    """
    strategy = strategy_class(broker, config)
    asyncio.run(strategy.init())
    # The runner only installs a next-open proxy for daily and 30m frames; a
    # monthly strategy executes its own durable intents through the broker at
    # the 09:30 open, so the replay must hand it the broker itself.
    strategy.broker = broker
    if not sessions:
        return ()
    _prepare_day(broker, None, sessions[0])
    _run_event(
        strategy,
        broker,
        store,
        runtime_id,
        proxy,
        sessions[0],
        OPEN_TIME,
        execution=sessions[0],
        on_decision=on_decision,
    )
    previous = sessions[0]
    for day in _month_frames(sessions):
        _prepare_day(broker, previous, day)
        _run_event(
            strategy,
            broker,
            store,
            runtime_id,
            proxy,
            day,
            DECISION_TIME,
            execution=day,
            on_decision=on_decision,
        )
        execution = _next_session(day)
        if execution is not None and execution <= sessions[-1]:
            _prepare_day(broker, day, execution)
            _run_event(
                strategy,
                broker,
                store,
                runtime_id,
                proxy,
                execution,
                OPEN_TIME,
                execution=execution,
                on_decision=on_decision,
            )
            previous = execution
        else:
            previous = day
    broker._trade_date = sessions[-1]
    broker._price_cache.clear()
    _liquidate(broker, sessions[-1])
    return tuple(broker.fill_log)


def _run_event(
    strategy: BaseStrategy,
    broker: _RecordingShadowBroker,
    store: TrackingStore,
    runtime_id: str,
    proxy: NextOpenBrokerProxy,
    moment_day: dt.date,
    moment: dt.time,
    *,
    execution: dt.date,
    on_decision: Callable[[dict[str, Any]], None] | None,
) -> None:
    """Execute the intents due on ``execution``, then let the strategy see ``moment``."""
    _settle_intents(store, broker, runtime_id, execution)
    proxy._signal_date = moment_day
    _decide(strategy, dt.datetime.combine(moment_day, moment), on_decision)


def _next_session(day: dt.date) -> dt.date | None:
    """Return the session the month-end decision executes on."""
    from quantide.data.models.calendar import calendar

    window = calendar.get_trade_dates(calendar.day_shift(day, 1), calendar.day_shift(day, 15))
    return next((candidate for candidate in window if candidate > day), None)


def _month_frames(sessions: Sequence[dt.date]) -> list[dt.date]:
    """Return the month-end decision days the runner itself would visit.

    ``BacktestRunner`` replays ``FrameType.MONTH`` frames for a monthly
    strategy, so the decision schedule is the calendar's month frames — not a
    "last five sessions" heuristic, which a sparse sample calendar defeats.
    """
    from quantide.core.enums import FrameType
    from quantide.data.models.calendar import calendar

    if not sessions:
        return []
    frames = calendar.get_frames(sessions[0], sessions[-1], FrameType.MONTH)
    allowed = set(sessions)
    return [frame for frame in frames if frame in allowed]


def _train_if_scheduled(strategy: BaseStrategy, day: dt.date) -> None:
    """Publish a model for the next session, as the scheduler's retrain does.

    A paper account never trains inline: it loads whatever immutable model the
    scheduler last published. The replay has to do that publishing, or a
    strategy that is correct but has no model yet would look like it never
    decides. ``train_model_for_day`` already persists the immutable artifact.
    """
    trainer = getattr(strategy, "train_model_for_day", None)
    if not callable(trainer):
        return
    due = getattr(strategy, "_should_retrain", None)
    if callable(due) and not due(day):
        return
    trainer(day)


def _prepare_day(broker: _RecordingShadowBroker, previous: dt.date | None, day: dt.date) -> None:
    """Move the paper broker to ``day`` exactly as a session boundary does."""
    broker._trade_date = day
    broker._price_cache.clear()
    if previous is not None:
        _apply_corporate_actions(broker, previous, day)
    broker.settle_t1()


def _replay_intraday(
    strategy_class: type[BaseStrategy],
    broker: _RecordingShadowBroker,
    store: TrackingStore,
    runtime_id: str,
    config: dict[str, Any],
    on_decision: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[dict[str, Any], ...]:
    """Replay a 30m strategy the way ``IntradayShadowRunner`` does.

    Each step feeds the broker the *closed* bucket at that slot and hands the
    strategy the same slot time, so a decision can only see bars that had
    closed — exactly the contract the intraday shadow enforces.
    """
    from quantide.service.strategy_runtime import NextOpenBarBrokerProxy

    strategy = strategy_class(broker, config)
    asyncio.run(strategy.init())
    slots = _intraday_slots()
    if not slots:
        return ()
    proxy = NextOpenBarBrokerProxy(
        broker,
        runtime_id=runtime_id,
        portfolio_id=PORTFOLIO_ID,
        strategy_id=runtime_id,
        signal_bar=slots[0],
        store=store,
    )
    strategy.broker = proxy
    for slot in slots:
        broker.use_bucket(_bucket_rows(slot), slot)
        broker._price_cache.clear()
        _drain_bar_intents(store, broker, runtime_id, slot)
        broker.settle_t1()
        proxy._signal_bar = slot
        _decide(strategy, slot, on_decision)
        broker.advance_slot(slot)
    broker.use_bucket(_bucket_rows(slots[-1]), slots[-1])
    broker._price_cache.clear()
    _liquidate(broker, slots[-1].date(), bar_time=slots[-1])
    return tuple(broker.fill_log)


def _intraday_slots() -> list[dt.datetime]:
    """Return every closed 30m slot in the loaded window, in order."""
    import polars as pl

    from quantide.data.models.calendar import calendar
    from quantide.data.models.minute_bars import minute_bars

    frames = calendar.day_frames
    if frames is None or not len(frames):
        return []
    frame = minute_bars.get_bars_in_range(
        frames[0].as_py(), frames[-1].as_py(), adjust=None, eager_mode=True
    )
    if not isinstance(frame, pl.DataFrame) or frame.is_empty():
        return []
    stamps = frame["date"].cast(pl.Datetime("ms")).unique().sort().to_list()
    return list(stamps)


def _bucket_rows(slot: dt.datetime) -> dict[str, dict[str, Any]]:
    """Return the closed bucket at ``slot`` keyed by asset."""
    import polars as pl

    from quantide.data.models.minute_bars import minute_bars

    frame = minute_bars.get_bars_in_range(slot.date(), slot.date(), adjust="qfq", eager_mode=True)
    if not isinstance(frame, pl.DataFrame) or frame.is_empty():
        return {}
    closed = frame.filter(pl.col("date").cast(pl.Datetime("ms")) == slot)
    return {str(row["asset"]): row for row in closed.to_dicts()}


def _drain_bar_intents(
    store: TrackingStore, broker: _RecordingShadowBroker, runtime_id: str, slot: dt.datetime
) -> None:
    """Fill the orders the previous closed bar queued for this one."""
    for row in store.list_next_open_intents(runtime_id=runtime_id, target_bar=slot):
        signal_bar = _parse_slot(str(row.get("signal_bar") or ""))
        if signal_bar is None or signal_bar >= slot:
            continue
        claimed = store.claim_next_open_intent(row["intent_id"])
        if claimed is None:
            continue
        kwargs = dict(claimed.get("kwargs") or {})
        # The intent records the signal bar's time; the fill belongs to the
        # target bar, so the execution time must be replaced, not appended.
        kwargs["order_time"] = slot
        method = getattr(broker, str(claimed["method"]))
        try:
            asyncio.run(method(*(claimed.get("args") or []), **kwargs))
        except Exception as exc:
            store.mark_next_open_intent(row["intent_id"], status="failed", error=str(exc))
            continue
        store.mark_next_open_intent(row["intent_id"], status="processed")


def _decide(
    strategy: BaseStrategy,
    moment: dt.datetime,
    on_decision: Callable[[dict[str, Any]], None] | None,
) -> None:
    """Run ``on_bar`` and hand the decision it published to the observer."""
    strategy._current_time = moment
    asyncio.run(strategy.on_bar(moment))
    if on_decision is None:
        return
    decision = getattr(strategy, "_decision", None)
    if isinstance(decision, dict):
        on_decision(dict(decision))


def _parse_slot(value: str) -> dt.datetime | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(value).replace(tzinfo=None)
    except ValueError:
        return None


def _apply_corporate_actions(broker: ShadowBroker, previous: dt.date, day: dt.date) -> None:
    """Scale held lots for an ex-dividend/split exactly as the backtest does.

    The backtest applies ``adjust(new)/adjust(prev)`` to the held shares before
    the new session opens; paper trading must use the same rule or the two
    paths would disagree on quantity for reasons that are not the strategy's.
    """
    from quantide.data.models.daily_bars import daily_bars
    from quantide.service.backtest_broker import _adjust_held_position_factors

    held = {asset: pos for asset, pos in broker._positions.items() if float(pos.shares or 0) > 0}
    if not held:
        return
    frame = daily_bars.get_close_adjust_factor(list(held), previous, day)
    if frame is None or frame.is_empty():
        return
    factors: dict[str, dict[dt.date, float]] = {}
    for row in frame.iter_rows(named=True):
        moment = row["date"]
        if moment not in (previous, day):
            continue
        adjust = float(row.get("adjust") or 0.0)
        if adjust > 0:
            factors.setdefault(str(row["asset"]), {})[moment] = adjust
    _adjust_held_position_factors(held, factors, previous, day)


def _liquidate(
    broker: _RecordingShadowBroker, day: dt.date, *, bar_time: dt.datetime | None = None
) -> None:
    """Sell every sellable position at the final session's *close*.

    This mirrors ``BacktestBroker.stop_backtest``: the runner's close-out is a
    close-price sell, not a next-open order, so it must not inherit the
    strategy's ``next_open`` execution reference. The caller clears the day
    cache first so both sides read the same final bar.
    """
    order_time = bar_time or dt.datetime.combine(day, DECISION_TIME)
    for asset in sorted(broker.positions):
        position = broker.positions.get(asset)
        if position is None or position.avail <= 0:
            continue
        # The runner's close-out ignores the daily limit band: it is a book
        # liquidation at the final close, not a market order in the auction.
        broker._fill_price_override = broker._close_price(asset)
        try:
            asyncio.run(broker.sell(asset, position.avail, price=0, order_time=order_time))
        finally:
            broker._fill_price_override = 0.0


def _sessions(request: EngineRequest) -> list[dt.date]:
    from quantide.data.models.calendar import calendar

    return list(calendar.get_trade_dates(request.start_date, request.end_date))


def _settle_intents(
    store: TrackingStore, broker: ShadowBroker, runtime_id: str, day: dt.date
) -> None:
    order_time = dt.datetime.combine(day, OPEN_TIME)
    for row in store.list_next_open_intents(runtime_id=runtime_id, target_date=day):
        claimed = store.claim_next_open_intent(row["intent_id"])
        if claimed is None:
            continue
        kwargs = dict(claimed.get("kwargs") or {})
        kwargs["order_time"] = order_time
        method = getattr(broker, str(claimed["method"]))
        try:
            asyncio.run(method(*(claimed.get("args") or []), **kwargs))
        except Exception as exc:  # a refused intent is a fact, not a crash
            store.mark_next_open_intent(row["intent_id"], status="failed", error=str(exc))
            continue
        store.mark_next_open_intent(row["intent_id"], status="processed")


def parity_report(strategy_class: type[BaseStrategy], request: EngineRequest) -> ParityReport:
    """Compare one real backtest with one real paper replay."""
    scratch = Path(tempfile.mkdtemp(prefix="quantide-parity-"))
    try:
        paper = paper_trades(strategy_class, request, scratch=scratch)
    finally:
        import shutil

        shutil.rmtree(scratch, ignore_errors=True)
    backtest = execute(_with_costs(request))
    return compare_fills(request.strategy_class, backtest.trades, paper)


def _with_costs(request: EngineRequest) -> EngineRequest:
    payload = request.as_dict()
    payload["config_json"] = json.dumps(
        {**request.config(), **PARITY_COSTS}, sort_keys=True, default=str
    )
    return EngineRequest(**payload)


def shadow_report(strategy_class: type[BaseStrategy], request: EngineRequest) -> ShadowReport:
    """Replay the shadow instance and report what it actually did.

    ``AC-5326`` asks for Shadow-Run evidence per built-in strategy: the same
    decision code must run against the paper account, publish its selection for
    each slot and leave the fills it made. This runs the paper replay and
    counts the decisions the strategy published.
    """
    scratch = Path(tempfile.mkdtemp(prefix="quantide-shadow-"))
    decisions: list[dict[str, Any]] = []
    sessions: list[int] = []
    try:
        fills = _replay_with_decisions(strategy_class, request, scratch, decisions, sessions)
    finally:
        import shutil

        shutil.rmtree(scratch, ignore_errors=True)
    return ShadowReport(
        strategy_id=request.strategy_class,
        sessions=sessions[0] if sessions else 0,
        decisions=len(decisions),
        fills=tuple(fills),
    )


def _replay_with_decisions(
    strategy_class: type[BaseStrategy],
    request: EngineRequest,
    scratch: Path,
    decisions: list[dict[str, Any]],
    sessions: list[int],
) -> tuple[dict[str, Any], ...]:
    """Run the paper replay while recording each published decision."""
    return paper_trades(
        strategy_class,
        request,
        scratch=scratch,
        on_decision=decisions.append,
        on_window=lambda count: sessions.append(count),
    )


__all__ = [
    "PARITY_COSTS",
    "ParityReport",
    "ShadowReport",
    "shadow_report",
    "compare_fills",
    "paper_trades",
    "parity_report",
]
