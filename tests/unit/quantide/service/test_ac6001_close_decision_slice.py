"""AC-6001 slice: the last 30m bucket is read at an explicit, per-surface time.

Three hand-computed fixtures for the last bucket of 2024-01-02:

* the 14:30 closed bucket closes at 10.00 (the wrong proxy);
* the 14:57 forming snapshot of the 15:00 bucket is 10.50 (paper/live input);
* the 15:00 final close is 11.00 (backtest input).

A decision rule that acts at ``>= 10.75`` therefore says HOLD on the 14:30
proxy and on the forming snapshot, and BUY only on the final close.  Forming
and final produce opposite decisions, and a 14:30 proxy is visible as a
different input.  Every expected value below is written by hand; none is
derived from the code under test.

The 30m ``cheat_on_close`` entry guard is intentionally still in place for
this slice (maintainer decision: keep protection until the three surfaces are
aligned).  The timing contract and the data/price ends are therefore exercised
through their real production objects, while ``resolve_execution`` is asserted
to keep rejecting the mode at the public entry points.
"""

from __future__ import annotations

import asyncio
import datetime
from types import SimpleNamespace
from typing import Any

import polars as pl
import pytest

from quantide.core.enums import FrameType
from quantide.data.sqlite import db
from quantide.factors.minute_factors import MINUTE_FACTOR_IDS
from quantide.service.backtest_broker import BacktestBroker
from quantide.service.backtest_options import ExecutionPlan
from quantide.service.bar_views import LiveBarView
from quantide.service.close_decision import (
    close_data_cutoff,
    order_time,
    resolve_close_decision,
)
from quantide.service.shadow_intraday import (
    IntradayShadowRunner,
    latest_closed_session_slot,
    load_closed_bar_frame,
)
from quantide.service.strategy_tracking import TrackingStore, bar_slot_text
from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy

ASSET = "000001.SZ"
ASSET_B = "000002.SZ"
DAY = datetime.date(2024, 1, 2)
CLOSE_1430 = 10.00
FORMING_1457 = 10.50
FINAL_1500 = 11.00
BUY_THRESHOLD = 10.75
SLOTS = [
    datetime.time(10, 0),
    datetime.time(10, 30),
    datetime.time(11, 0),
    datetime.time(11, 30),
    datetime.time(13, 30),
    datetime.time(14, 0),
    datetime.time(14, 30),
    datetime.time(15, 0),
]


def _slot(hour: int, minute: int) -> datetime.datetime:
    return datetime.datetime.combine(DAY, datetime.time(hour, minute))


def _decision(
    now: datetime.datetime, *, backtest: bool, lead: int = 3, mode: str = "cheat_on_close"
):
    return resolve_close_decision(
        now,
        interval="30m",
        execution_mode=mode,
        lead_minutes=lead,
        backtest=backtest,
        calendar=None,
    )


def _minute_frame(close_by_time: dict[datetime.time, float], *, asset: str = ASSET) -> pl.DataFrame:
    """One asset's eight 30m buckets with hand-chosen closes."""
    rows = []
    for slot in SLOTS:
        close = close_by_time.get(slot, 10.0)
        rows.append(
            {
                "date": datetime.datetime.combine(DAY, slot),
                "asset": asset,
                "open": 10.0,
                "high": max(close, 10.0) + 0.1,
                "low": min(close, 10.0) - 0.1,
                "close": close,
                "volume": 100_000.0,
                "amount": close * 100_000.0,
                "up_limit": 12.0,
                "down_limit": 9.0,
            }
        )
    return pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Datetime("ms")))


def _rows_frame(close_by_time: dict[datetime.time, float]) -> pl.DataFrame:
    """Only the requested buckets, so a later close is not silently present."""
    rows = []
    for slot, close in close_by_time.items():
        rows.append(
            {
                "date": datetime.datetime.combine(DAY, slot),
                "asset": ASSET,
                "open": 10.0,
                "high": max(close, 10.0) + 0.1,
                "low": min(close, 10.0) - 0.1,
                "close": close,
                "volume": 100_000.0,
                "amount": close * 100_000.0,
                "up_limit": 12.0,
                "down_limit": 9.0,
            }
        )
    return pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Datetime("ms")))


class _MinuteModel:
    """The minimal persisted-minute port the broker/view needs."""

    def __init__(self, frame: pl.DataFrame) -> None:
        self._frame = frame

    def get_bars(self, count, end=None, assets=None, adjust=None, **kwargs):
        frame = self._frame
        if assets:
            frame = frame.filter(pl.col("asset").is_in(assets))
        if end is not None:
            end = end.replace(tzinfo=None) if end.tzinfo is not None else end
            frame = frame.filter(pl.col("date") <= end)
        return frame.sort("date").tail(int(count))

    def get_bars_in_range(self, start, end=None, assets=None, adjust=None, eager_mode=True):
        frame = self._frame
        if assets:
            frame = frame.filter(pl.col("asset").is_in(assets))
        if end is not None:
            end_dt = (
                datetime.datetime.combine(end, datetime.time(23, 59))
                if isinstance(end, datetime.date)
                else end
            )
            frame = frame.filter(pl.col("date") <= end_dt)
        return frame.sort("date")


class _DailyFeed:
    """Daily reference rows for limits/factors; the minute model does matching."""

    def get_price_for_match(self, asset, tm):
        return pl.DataFrame(
            {
                "date": [DAY],
                "open": [10.0],
                "close": [10.0],
                "up_limit": [12.0],
                "down_limit": [9.0],
            }
        )

    def get_trade_price_limits(self, asset, dt):
        return 9.0, 12.0

    def get_close_adjust_factor(self, assets, start, end):
        return pl.DataFrame({"dt": [DAY], "asset": [ASSET], "close": [10.0], "factor": [1.0]})

    def get_close_factor(self, assets, start, end):
        return self.get_close_adjust_factor(assets, start, end)


def _wants_buy(bars: pl.DataFrame) -> bool:
    """Apply the hand-computed rule: buy only when the last bucket is ≥ 10.75."""
    last = bars.sort("date")["close"].to_list()[-1]
    return bool(last >= BUY_THRESHOLD)


# ---------------------------------------------------------------------------
# The timing contract: three buckets, two surfaces, opposite decisions.
# ---------------------------------------------------------------------------


def test_backtest_reads_final_close_while_paper_reads_the_forming_bucket(calendar):
    """The same last bucket resolves differently on the two surfaces."""
    _ = calendar
    backtest = _decision(_slot(15, 0), backtest=True)
    assert backtest.planned_time == _slot(14, 57)
    assert backtest.callback_time == _slot(15, 0)
    assert backtest.data_bar == _slot(15, 0)
    assert backtest.source == "final_close"
    assert backtest.is_last_slot is True
    assert backtest.decides_now is True
    assert backtest.missed_window is False

    paper = _decision(_slot(14, 57), backtest=False)
    assert paper.planned_time == _slot(14, 57)
    assert paper.callback_time == _slot(14, 57)
    assert paper.data_bar == _slot(15, 0)
    assert paper.source == "forming"
    assert paper.is_last_slot is True
    assert paper.decides_now is True
    assert paper.missed_window is False

    # The 14:30 closed bucket is never the data bar for either surface.
    assert backtest.data_bar != _slot(14, 30)
    assert paper.data_bar != _slot(14, 30)

    # Fill timing follows the source: final close at the boundary, forming at 14:57.
    assert order_time(backtest) == _slot(15, 0)
    assert order_time(paper) == _slot(14, 57)


def test_only_the_final_backtest_boundary_decides(calendar):
    """A 14:30 replay must not read the still-future 15:00 final close."""
    _ = calendar
    early = _decision(_slot(14, 30), backtest=True)
    assert early.planned_time == _slot(14, 57)
    assert early.callback_time == _slot(14, 30)
    assert early.data_bar == _slot(15, 0)
    assert early.decides_now is False
    assert early.missed_window is False

    final = _decision(_slot(15, 0), backtest=True)
    assert final.decides_now is True
    assert final.missed_window is False

    before = _decision(_slot(14, 56), backtest=False)
    assert before.decides_now is False
    assert before.missed_window is False

    for late in (_slot(15, 0), _slot(15, 1)):
        missed = _decision(late, backtest=False)
        assert missed.decides_now is False
        assert missed.missed_window is True


@pytest.mark.parametrize(
    ("lead", "expected"),
    [(1, datetime.time(14, 59)), (15, datetime.time(14, 45)), (29, datetime.time(14, 31))],
)
def test_in_range_lead_lands_inside_the_last_bucket(calendar, lead, expected):
    """n=1/15/29 stay strictly inside 14:30–15:00 and read the 15:00 bucket."""
    _ = calendar
    decision = _decision(_slot(15, 0), backtest=True, lead=lead)
    assert decision.planned_time.time() == expected
    assert decision.callback_time == _slot(15, 0)
    assert decision.data_bar == _slot(15, 0)
    assert decision.is_last_slot is True


@pytest.mark.parametrize("lead", [0, 30, 31, -1])
def test_a_lead_outside_the_last_bucket_is_rejected(calendar, lead):
    """n=0/30/31/-1 would read the wrong bucket, so the timing layer refuses it."""
    _ = calendar
    with pytest.raises(ValueError, match="14:30"):
        _decision(_slot(15, 0), backtest=True, lead=lead)


def test_next_open_keeps_the_closed_signal_bar(calendar):
    """next_open never reads a forming bucket; its signal bar stays closed."""
    _ = calendar
    signal = _slot(14, 30)
    decision = _decision(signal, backtest=True, mode="next_open")
    assert decision.planned_time == signal
    assert decision.callback_time == signal
    assert decision.data_bar == signal
    assert decision.is_last_slot is False
    assert decision.missed_window is False
    assert order_time(decision) == signal

    closed = _decision(_slot(15, 0), backtest=False, mode="next_open")
    assert closed.data_bar == _slot(15, 0)


# ---------------------------------------------------------------------------
# Late callback: read and submit at the actually visible instant, never 14:57.
# ---------------------------------------------------------------------------


def test_a_slightly_late_callback_reads_and_orders_at_the_actual_instant(calendar):
    """A 14:58 tick keeps planned=14:57 but reads/orders at 14:58."""
    _ = calendar
    late = _decision(_slot(14, 58), backtest=False)
    assert late.planned_time == _slot(14, 57)
    assert late.callback_time == _slot(14, 58)
    assert late.data_bar == _slot(15, 0)
    assert late.source == "forming"
    assert late.decides_now is True
    assert late.missed_window is False
    assert close_data_cutoff(late) == _slot(14, 58)
    assert order_time(late) == _slot(14, 58)
    # The planned instant is recorded separately; it is never the order time.
    assert order_time(late) != late.planned_time

    latest = _decision(_slot(14, 59), backtest=False)
    assert latest.planned_time == _slot(14, 57)
    assert order_time(latest) == _slot(14, 59)


def test_after_close_explicitly_misses_the_window(calendar):
    """At/after 15:00 no decision may be back-dated or sent late."""
    _ = calendar
    for callback in (_slot(15, 0), _slot(15, 1), _slot(16, 0)):
        missed = _decision(callback, backtest=False)
        assert missed.planned_time == _slot(14, 57)
        assert missed.callback_time == callback
        assert missed.decides_now is False
        assert missed.missed_window is True
        assert order_time(missed) >= _slot(15, 0)


def test_aware_callback_is_normalised_to_shanghai_time(calendar):
    """A UTC-aware instant is converted before the window is evaluated."""
    _ = calendar
    utc = datetime.UTC
    late = _decision(datetime.datetime(2024, 1, 2, 6, 58, tzinfo=utc), backtest=False)
    # 06:58 UTC == 14:58 Asia/Shanghai.
    assert late.callback_time == _slot(14, 58)
    assert late.callback_time.tzinfo is None
    assert late.planned_time == _slot(14, 57)
    assert late.decides_now is True
    assert order_time(late) == _slot(14, 58)

    missed = _decision(datetime.datetime(2024, 1, 2, 7, 0, tzinfo=utc), backtest=False)
    assert missed.callback_time == _slot(15, 0)
    assert missed.missed_window is True


def test_early_close_calendar_moves_the_whole_window(calendar):
    """A 14:00 close plans 13:57 and reads/orders at an actual 13:58."""
    _ = calendar

    class _EarlyClose:
        def session_close_time(self, day):
            return datetime.time(14, 0)

    late = resolve_close_decision(
        _slot(13, 58),
        interval="30m",
        execution_mode="cheat_on_close",
        lead_minutes=3,
        backtest=False,
        calendar=_EarlyClose(),
    )
    assert late.planned_time == _slot(13, 57)
    assert late.callback_time == _slot(13, 58)
    assert late.data_bar == _slot(14, 0)
    assert late.decides_now is True
    assert order_time(late) == _slot(13, 58)


# ---------------------------------------------------------------------------
# Backtest price: the fill uses the 15:00 final close, not the 14:30 proxy.
# ---------------------------------------------------------------------------


def _minute_broker(frame: pl.DataFrame) -> BacktestBroker:
    return BacktestBroker(
        bt_start=DAY,
        bt_end=datetime.date(2024, 1, 10),
        portfolio_id="ac6001-price",
        data_feed=_DailyFeed(),
        minute_bars=_MinuteModel(frame),
        match_level="minute",
        principal=1_000_000,
        commission=0.0,
        stamp_duty=0.0,
        min_commission=0.0,
        transfer_fee=0.0,
        slippage=0.0,
    )


def _exchange(moment: datetime.datetime) -> datetime.datetime:
    from quantide.config.settings import DEFAULT_TIMEZONE

    return moment.replace(tzinfo=DEFAULT_TIMEZONE)


def test_backtest_fill_uses_the_last_buckets_final_close(calendar):
    """10.00 at 14:30 vs 11.00 at 15:00: the decision's data bar is 15:00."""
    _ = calendar
    db.init(":memory:")
    frame = _minute_frame({datetime.time(14, 30): CLOSE_1430, datetime.time(15, 0): FINAL_1500})
    broker = _minute_broker(frame)
    decision = _decision(_slot(15, 0), backtest=True)

    result = asyncio.run(broker.buy(ASSET, 100, 0, order_time=_exchange(order_time(decision))))

    assert len(result.trades) == 1
    assert result.trades[0].price == FINAL_1500
    assert result.trades[0].tm.replace(tzinfo=None) == _slot(15, 0)


def test_the_1430_proxy_would_have_produced_a_different_fill(calendar):
    """Keeping the discriminator explicit: matching at 14:57 reads 14:30 (10.00)."""
    _ = calendar
    db.init(":memory:")
    frame = _minute_frame({datetime.time(14, 30): CLOSE_1430, datetime.time(15, 0): FINAL_1500})
    broker = _minute_broker(frame)

    proxy = asyncio.run(broker.buy(ASSET, 100, 0, _exchange(_slot(14, 57))))

    assert proxy.trades[0].price == CLOSE_1430
    assert proxy.trades[0].price != FINAL_1500


# ---------------------------------------------------------------------------
# Paper forming data: the 14:57 read appends the unclosed 15:00 bucket.
# ---------------------------------------------------------------------------


class _Aggregator:
    """Minimal MinuteBarAggregator surface for LiveBarView's minute path."""

    def __init__(self, forming_close: float) -> None:
        self._forming_close = forming_close

    def subscribe(self, assets):
        return None

    def completed(self, asset, end=None):
        return []

    def forming(self, asset, now=None):
        end = now.replace(tzinfo=None) if now is not None and now.tzinfo else now
        if end is not None and end >= _slot(15, 0):
            return None
        return {
            "date": _slot(15, 0),
            "asset": asset,
            "open": 10.0,
            "high": self._forming_close,
            "low": 9.9,
            "close": self._forming_close,
            "volume": 50_000.0,
            "amount": self._forming_close * 50_000.0,
        }


class _Limits:
    @staticmethod
    def get_limits(asset):
        return 9.0, 12.0


def test_paper_1457_read_contains_the_forming_1500_bucket(calendar):
    """The real LiveBarView labels the forming bucket 15:00 with the 14:57 close."""
    _ = calendar
    frame = _rows_frame({datetime.time(14, 30): CLOSE_1430})
    view = LiveBarView(
        bars=object(),
        market_data=_Limits(),
        today_func=lambda: DAY,
        minute_aggregator=_Aggregator(FORMING_1457),
    )
    view._minute_bars = _MinuteModel(frame)

    forming = view.get_minute_history(
        ASSET,
        100,
        end_dt=_slot(14, 57),
        frame_type=FrameType.MIN30,
        include_forming_bar=True,
    )
    assert forming["date"].to_list()[-1] == _slot(15, 0)
    assert forming["close"].to_list()[-1] == FORMING_1457

    closed_only = view.get_minute_history(
        ASSET,
        100,
        end_dt=_slot(14, 57),
        frame_type=FrameType.MIN30,
        include_forming_bar=False,
    )
    assert closed_only["date"].to_list()[-1] == _slot(14, 30)
    assert closed_only["close"].to_list()[-1] == CLOSE_1430


# ---------------------------------------------------------------------------
# Strategy wiring: the resolved triple is what the production strategy reads.
# ---------------------------------------------------------------------------


class _StrategyBroker:
    kind = "paper"
    portfolio_id = "ac6001"
    _bt_start = None
    _bt_end = None

    def __init__(
        self,
        closed: pl.DataFrame,
        forming: pl.DataFrame | dict[datetime.datetime, pl.DataFrame],
        *,
        backtest: bool,
    ) -> None:
        self._closed = closed
        #: A plain frame is the forming snapshot at any callback; a mapping
        #: gives each callback instant its own visible snapshot.
        self._forming = forming
        self.cash = 1_000_000.0
        self.positions: dict[str, object] = {}
        self.calls: list[tuple[datetime.datetime | None, bool]] = []
        if backtest:
            self._bt_start = datetime.datetime(2024, 1, 2, 9, 30)
            self._bt_end = datetime.datetime(2024, 1, 3, 16, 0)

    def get_history(
        self,
        asset,
        count,
        end_dt=None,
        frame_type=None,
        *,
        include_forming_bar=True,
    ):
        self.calls.append((end_dt, bool(include_forming_bar)))
        if isinstance(self._forming, dict):
            if not include_forming_bar:
                return self._closed.filter(pl.col("asset") == asset)
            frame = self._forming[end_dt]
        else:
            frame = self._forming if include_forming_bar else self._closed
        return frame.filter(pl.col("asset") == asset)


def _cheat_plan() -> ExecutionPlan:
    return ExecutionPlan(
        mode="cheat_on_close",
        variant="cheat_on_close",
        queued=False,
        decision_time=(14, 57),
        explicit=True,
        lead_minutes=3,
    )


def _strategy(broker: _StrategyBroker) -> LightGBM30mStrategy:
    assets = [f"{index:06d}.SZ" for index in range(20)]
    strategy = LightGBM30mStrategy(
        broker,  # type: ignore[arg-type]
        {"pool": assets, "features": list(MINUTE_FACTOR_IDS)},
        execution=_cheat_plan(),
    )
    # The pool contract is 20–50; the fixture only needs one asset's frame.
    strategy.pool = (ASSET,)
    return strategy


def test_paper_strategy_reads_forming_at_1457_for_the_1500_slot():
    forming = _minute_frame({datetime.time(14, 30): CLOSE_1430, datetime.time(15, 0): FORMING_1457})
    closed = _minute_frame({datetime.time(14, 30): CLOSE_1430, datetime.time(15, 0): FINAL_1500})
    broker = _StrategyBroker(closed, forming, backtest=False)
    strategy = _strategy(broker)

    decision = strategy._close_decision(_slot(14, 57))
    bars = strategy.load_pool_bars(
        _slot(14, 57), include_forming_bar=True, data_bar=decision.data_bar
    )

    assert decision.source == "forming"
    assert decision.data_bar == _slot(15, 0)
    assert broker.calls[-1] == (_slot(14, 57), True)
    assert bars["date"].to_list()[-1] == _slot(15, 0)
    assert bars["close"].to_list()[-1] == FORMING_1457
    assert _wants_buy(bars) is False


def test_backtest_strategy_reads_closed_final_at_1500_for_the_same_slot():
    forming = _minute_frame({datetime.time(14, 30): CLOSE_1430, datetime.time(15, 0): FORMING_1457})
    closed = _minute_frame({datetime.time(14, 30): CLOSE_1430, datetime.time(15, 0): FINAL_1500})
    broker = _StrategyBroker(closed, forming, backtest=True)
    strategy = _strategy(broker)

    decision = strategy._close_decision(_slot(15, 0))
    bars = strategy.load_pool_bars(
        _slot(15, 0), include_forming_bar=False, data_bar=decision.data_bar
    )

    assert decision.source == "final_close"
    assert decision.data_bar == _slot(15, 0)
    assert broker.calls[-1] == (_slot(15, 0), False)
    assert bars["close"].to_list()[-1] == FINAL_1500
    assert _wants_buy(bars) is True


def test_published_decision_records_its_own_surface_timing():
    """Metadata separates the plan instant from the actual read/order instant."""
    forming = _minute_frame({datetime.time(14, 30): CLOSE_1430, datetime.time(15, 0): FORMING_1457})
    closed = _minute_frame({datetime.time(14, 30): CLOSE_1430, datetime.time(15, 0): FINAL_1500})

    paper = _strategy(_StrategyBroker(closed, forming, backtest=False))
    paper_decision = paper._close_decision(_slot(14, 57))
    paper._publish(paper_decision, "empty", [])
    assert paper._decision is not None
    assert paper._decision["slot"] == _slot(15, 0).isoformat()
    assert paper._decision["planned_time"] == _slot(14, 57).isoformat()
    assert paper._decision["callback_time"] == _slot(14, 57).isoformat()
    assert paper._decision["data_source"] == "forming"
    assert paper._decision["data_cutoff"] == _slot(14, 57).isoformat()
    assert paper._decision["order_time"] == _slot(14, 57).isoformat()

    late = _strategy(_StrategyBroker(closed, forming, backtest=False))
    late_decision = late._close_decision(_slot(14, 58))
    late._publish(late_decision, "empty", [])
    assert late._decision is not None
    assert late._decision["planned_time"] == _slot(14, 57).isoformat()
    assert late._decision["callback_time"] == _slot(14, 58).isoformat()
    assert late._decision["data_cutoff"] == _slot(14, 58).isoformat()
    assert late._decision["order_time"] == _slot(14, 58).isoformat()

    backtest = _strategy(_StrategyBroker(closed, forming, backtest=True))
    backtest_decision = backtest._close_decision(_slot(15, 0))
    backtest._publish(backtest_decision, "empty", [])
    assert backtest._decision is not None
    assert backtest._decision["slot"] == _slot(15, 0).isoformat()
    assert backtest._decision["planned_time"] == _slot(14, 57).isoformat()
    assert backtest._decision["callback_time"] == _slot(15, 0).isoformat()
    assert backtest._decision["data_source"] == "final_close"
    # The backtest reads the 15:00 final close, so that is its data cutoff.
    assert backtest._decision["data_cutoff"] == _slot(15, 0).isoformat()
    assert backtest._decision["order_time"] == _slot(15, 0).isoformat()


def test_threshold_rule_flips_between_forming_and_final_close():
    """The hand-computed oracle: 10.50 HOLD, 11.00 BUY, 10.00 HOLD."""
    assert (FORMING_1457 >= BUY_THRESHOLD) is False
    assert (FINAL_1500 >= BUY_THRESHOLD) is True
    assert (CLOSE_1430 >= BUY_THRESHOLD) is False


def test_non_final_slots_never_read_the_forming_bucket():
    """Test-plan item 3: no forming read before the last slot's window."""
    forming = _minute_frame({datetime.time(14, 30): CLOSE_1430, datetime.time(15, 0): FORMING_1457})
    closed = _minute_frame({datetime.time(14, 30): CLOSE_1430, datetime.time(15, 0): FINAL_1500})

    for backtest in (False, True):
        broker = _StrategyBroker(closed, forming, backtest=backtest)
        strategy = _strategy(broker)
        for tm in (_slot(10, 30), _slot(13, 30), _slot(14, 30), _slot(14, 56)):
            asyncio.run(strategy.on_bar(tm))
        assert broker.calls == [], f"read bars on a non-final slot (backtest={backtest})"
        assert strategy._decision is None


class _CloseScoreModel:
    """Score each candidate by its close, so the ranking flips with the input."""

    def score(self, frame: pl.DataFrame) -> list[float]:
        return [float(value) for value in frame["close"].to_list()]


class _OrderStrategy(LightGBM30mStrategy):
    """Reuse the real close decision + loader, but skip factor-panel building."""

    def rebuild_panel(self, tm: datetime.datetime) -> pl.DataFrame:
        decision = self._close_decision(tm)
        return self.load_pool_bars(
            tm,
            include_forming_bar=decision.source == "forming",
            data_bar=decision.data_bar,
        )


def _two_asset_frame(close_a: float, close_b: float) -> pl.DataFrame:
    return pl.concat(
        [
            _minute_frame({datetime.time(14, 30): CLOSE_1430, datetime.time(15, 0): close_a}),
            _minute_frame(
                {datetime.time(14, 30): CLOSE_1430, datetime.time(15, 0): close_b}, asset=ASSET_B
            ),
        ]
    )


def _order_strategy(broker: _StrategyBroker) -> tuple[_OrderStrategy, list[tuple[Any, Any]]]:
    strategy = _OrderStrategy(
        broker,  # type: ignore[arg-type]
        {
            "pool": [f"{index:06d}.SZ" for index in range(20)],
            "features": list(MINUTE_FACTOR_IDS),
            "top_k": 1,
            "retrain_bars": 1_000,
        },
        execution=_cheat_plan(),
    )
    # The pool contract is 20–50; the fixture only needs two assets' frames.
    strategy.pool = (ASSET, ASSET_B)
    strategy._model = _CloseScoreModel()  # type: ignore[assignment]
    strategy._last_retrain_slot = _slot(15, 0)
    placed: list[tuple[Any, Any]] = []

    async def _record(ranked, targets, tm):
        placed.append((tuple(targets), tm))

    strategy._rebalance = _record  # type: ignore[method-assign]
    return strategy, placed


def test_on_bar_orders_at_the_surfaces_own_time_and_decision():
    """Same bucket, opposite pick: paper sees 10.50 vs 10.75, backtest 11.00 vs 10.75."""
    # A=000001.SZ, B=000002.SZ; B is flat at 10.75 on both surfaces.
    forming = _two_asset_frame(FORMING_1457, BUY_THRESHOLD)
    closed = _two_asset_frame(FINAL_1500, BUY_THRESHOLD)

    paper, paper_orders = _order_strategy(_StrategyBroker(closed, forming, backtest=False))
    asyncio.run(paper.on_bar(_slot(14, 57)))
    # Forming: 10.75 (B) beats 10.50 (A), and the order is placed at 14:57.
    assert paper_orders == [((ASSET_B,), _slot(14, 57))]
    assert paper._decision is not None
    assert paper._decision["data_source"] == "forming"
    assert paper._decision["targets"] == [ASSET_B]

    backtest, backtest_orders = _order_strategy(_StrategyBroker(closed, forming, backtest=True))
    asyncio.run(backtest.on_bar(_slot(15, 0)))
    # Final close: 11.00 (A) beats 10.75 (B), and the order is placed at 15:00.
    assert backtest_orders == [((ASSET,), _slot(15, 0))]
    assert backtest._decision is not None
    assert backtest._decision["data_source"] == "final_close"
    assert backtest._decision["targets"] == [ASSET]


def test_late_callback_reads_the_actually_visible_quote_and_orders_then():
    """Three counterexamples: 14:57, 14:58 with changed quotes, 15:00 no-send.

    The real strategy + forming view are used throughout.  A slightly late tick
    must read the quote visible at *that* instant, record it truthfully as
    14:58, and keep 14:57 only as the planned instant — never back-date the read
    or the order.  At 15:00 the window is gone: no read, no order, no publish.
    """
    # A=000001.SZ, B=000002.SZ.  At 14:57 A=10.50 < B=10.75, so B wins.
    # At 14:58 A has moved to 11.00 > B=10.75, so the same strategy flips to A.
    forming = {
        _slot(14, 57): _two_asset_frame(FORMING_1457, BUY_THRESHOLD),
        _slot(14, 58): _two_asset_frame(11.00, BUY_THRESHOLD),
    }
    closed = _two_asset_frame(FINAL_1500, BUY_THRESHOLD)

    # 1) On time: read and order at 14:57, pick B from the 14:57 quote.
    on_time, on_time_orders = _order_strategy(
        _StrategyBroker(closed, forming, backtest=False)  # type: ignore[arg-type]
    )
    asyncio.run(on_time.on_bar(_slot(14, 57)))
    assert on_time_orders == [((ASSET_B,), _slot(14, 57))]
    assert on_time._decision is not None
    assert on_time._decision["planned_time"] == _slot(14, 57).isoformat()
    assert on_time._decision["callback_time"] == _slot(14, 57).isoformat()
    assert on_time._decision["data_cutoff"] == _slot(14, 57).isoformat()
    assert on_time._decision["order_time"] == _slot(14, 57).isoformat()
    assert on_time._decision["targets"] == [ASSET_B]

    # 2) One minute late: read the 14:58 quote (A=11.00) and order at 14:58.
    late, late_orders = _order_strategy(
        _StrategyBroker(closed, forming, backtest=False)  # type: ignore[arg-type]
    )
    asyncio.run(late.on_bar(_slot(14, 58)))
    assert late_orders == [((ASSET,), _slot(14, 58))]
    assert late._decision is not None
    assert late._decision["planned_time"] == _slot(14, 57).isoformat()
    assert late._decision["callback_time"] == _slot(14, 58).isoformat()
    assert late._decision["data_cutoff"] == _slot(14, 58).isoformat()
    assert late._decision["order_time"] == _slot(14, 58).isoformat()
    assert late._decision["targets"] == [ASSET]

    # 3) At the close the window is gone: no read, no order, no published fact.
    missed, missed_orders = _order_strategy(
        _StrategyBroker(closed, forming, backtest=False)  # type: ignore[arg-type]
    )
    asyncio.run(missed.on_bar(_slot(15, 0)))
    assert missed_orders == []
    assert missed._decision is None
    assert missed.broker.calls == []


# ---------------------------------------------------------------------------
# Shadow: closed buckets only, actual and historical keep their own facts.
# ---------------------------------------------------------------------------


def test_shadow_does_not_replay_the_unclosed_last_bucket(calendar):
    """At 14:57 the latest closed slot is 14:30; 15:00 only exists after close."""
    _ = calendar
    assert latest_closed_session_slot(_slot(14, 57)) == _slot(14, 30)
    assert latest_closed_session_slot(_slot(15, 0)) == _slot(15, 0)


def test_shadow_history_uses_the_closed_final_bar_only():
    """The historical replay reads exactly the closed slot, never a later bucket."""
    frame = pl.concat(
        [
            _rows_frame({datetime.time(14, 30): CLOSE_1430, datetime.time(15, 0): FINAL_1500}),
            _rows_frame({datetime.time(15, 0): FORMING_1457}).with_columns(
                (pl.col("date") + pl.duration(minutes=30)).alias("date")
            ),
        ]
    )

    class _Minutes:
        @staticmethod
        def get_bars_in_range(*_args, **_kwargs):
            return frame

    loaded = load_closed_bar_frame(_slot(15, 0), [ASSET], minute_model=_Minutes())
    assert loaded is not None
    assert loaded["date"].to_list() == [_slot(15, 0)]
    # The closed final bar wins: 11.00, never the 14:57 forming value.
    assert loaded["close"].to_list() == [FINAL_1500]


def test_shadow_actual_and_historical_keep_separate_facts(tmp_path):
    """The actual side keeps the paper fact; the dry-run side keeps its own."""
    store = TrackingStore(tmp_path / "ac6001-shadow.db")
    slot = _slot(15, 0)
    store.ensure_run(
        "paper:p1",
        "p1",
        start_date=DAY,
        bar_interval="30m",
        start_slot=bar_slot_text(_slot(14, 30)),
    )
    for source, nav in (("actual", 10_500.0), ("dry_run", 11_000.0)):
        store.save_bar(
            runtime_id="paper:p1",
            portfolio_id="p1",
            bar_slot=bar_slot_text(slot),
            bar_interval="30m",
            source=source,
            nav=nav,
            cash=nav,
            market_value=0.0,
            positions=[],
            trades=[],
            model_hash="",
        )
    runtime = SimpleNamespace(
        runtime_id="paper:p1",
        portfolio_id="p1",
        strategy_name="Dummy30m",
        strategy_id="s1",
        mode="paper",
        status="running",
        interval="30m",
        symbols=[ASSET],
        config={},
        principal=100_000.0,
        broker=None,
    )
    runner = IntradayShadowRunner(store)

    assert runner._actual_bar(runtime, slot)["nav"] == 10_500.0
    assert runner._actual_bar(runtime, slot)["nav"] != 11_000.0


def test_shadow_replay_broker_is_explicitly_historical():
    """The historical replay marks itself final_close; paper carries no marker."""
    from quantide.service.shadow_broker import ShadowBroker

    assert ShadowBroker._close_data_source == "final_close"

    class _ReplayBroker(_StrategyBroker):
        _close_data_source = "final_close"

    forming = _minute_frame({datetime.time(14, 30): CLOSE_1430, datetime.time(15, 0): FORMING_1457})
    closed = _minute_frame({datetime.time(14, 30): CLOSE_1430, datetime.time(15, 0): FINAL_1500})
    broker = _ReplayBroker(closed, forming, backtest=False)
    decision = _strategy(broker)._close_decision(_slot(15, 0))

    assert decision.source == "final_close"
    assert decision.data_bar == _slot(15, 0)
    assert order_time(decision) == _slot(15, 0)


# ---------------------------------------------------------------------------
# Protection retained for this slice.
# ---------------------------------------------------------------------------


def test_the_30m_cheat_on_close_entry_guard_is_still_in_place():
    """Until the three surfaces are aligned, the public resolver keeps refusing."""
    from quantide.service.backtest_options import resolve_execution

    class _Strategy30m:
        BAR_INTERVAL = "30m"

    with pytest.raises(ValueError, match="暂不支持"):
        resolve_execution(
            {"fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": 3},
            _Strategy30m,
        )
