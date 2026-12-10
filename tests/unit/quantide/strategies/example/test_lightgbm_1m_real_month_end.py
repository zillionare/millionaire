"""FR-6002 / AC-6003: the real calendar gates the monthly decision.

These tests exercise the production ``LightGBM1MStrategy`` methods directly:
``_is_month_end`` is *not* overridden, and the real trading-calendar fixture is
loaded into the process-wide calendar.  A mid-month session must never become a
month-end sample or a new month-end intent, while the true last trading day
must sample that close and still execute due intents.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import math

import polars as pl
import pytest

from quantide.data.models.calendar import calendar
from quantide.strategies.example._ml_monthly import (
    month_end_factor_features,
    monthly_intent_payload,
)
from quantide.strategies.example.lightgbm_1m import LightGBM1MStrategy

POOL = ("A", "B", "C", "D")
MID_MONTH = dt.date(2024, 2, 20)
MONTH_END = dt.date(2024, 2, 29)


@pytest.fixture
def real_calendar(asset_dir):
    """Load the repository's real trading calendar and restore it afterwards."""
    calendar.load(asset_dir / "baseline_calendar.parquet", fetch_missing=False)
    return calendar


class _Broker:
    kind = "bt"
    portfolio_id = "p1"

    def __init__(self) -> None:
        self.positions: dict[str, object] = {}
        self.orders: list[tuple[str, str, float]] = []

    async def buy(self, asset, shares, *, price=0, order_time=None):  # noqa: ANN001
        self.orders.append(("buy", asset, float(shares)))
        return type("Order", (), {"qt_oid": f"buy-{asset}"})()

    async def buy_amount(self, asset, amount, *, price=0, order_time=None):  # noqa: ANN001
        self.orders.append(("buy_amount", asset, float(amount)))
        return type("Order", (), {"qt_oid": f"buy-{asset}"})()

    async def sell(self, asset, shares, *, price=0, order_time=None):  # noqa: ANN001
        self.orders.append(("sell", asset, float(shares)))
        return type("Order", (), {"qt_oid": f"sell-{asset}"})()


class _Store:
    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.due_rows: list[dict] = []

    def seen(self, key: str) -> bool:
        return any(row["key"] == key for row in self.rows)

    def enqueue(self, intent: dict) -> None:
        self.rows.append(intent)

    def due(self, day: dt.date, namespace=None) -> list[dict]:  # noqa: ANN001
        return [row for row in self.due_rows if row["execute_date"] <= day.isoformat()]

    def complete(self, key: str) -> None:
        self.rows = [row for row in self.rows if row["key"] != key]


def _frame(sessions: tuple[dt.date, ...]) -> pl.DataFrame:
    """Daily bars where 2/20 is a 100% trap and 2/29 is the real 20% close."""
    rows = []
    for index, day in enumerate(sessions):
        for asset_index, asset in enumerate(POOL):
            open_price = 10.0
            if asset == "A" and day == MID_MONTH:
                close_price = 20.0  # +100%: must never be sampled
            elif asset == "A" and day == MONTH_END:
                close_price = 12.0  # +20%: the true month-end sample
            else:
                close_price = open_price * (1.0 + 0.0005 * index + 0.001 * asset_index)
            rows.append(
                {
                    "date": day,
                    "asset": asset,
                    "open": open_price,
                    "high": max(open_price, close_price),
                    "low": min(open_price, close_price),
                    "close": close_price,
                    "volume": 1_000_000.0 + index,
                    "amount": close_price * (1_000_000.0 + index),
                }
            )
    return pl.DataFrame(rows).sort(["date", "asset"])


def _session_slice(real_calendar, start: dt.date, end: dt.date) -> tuple[dt.date, ...]:
    return tuple(real_calendar.get_trade_dates(start, end))


def _strategy(real_calendar, frame: pl.DataFrame) -> LightGBM1MStrategy:
    """Build the real production strategy; ``_is_month_end`` is not overridden."""
    return LightGBM1MStrategy(
        _Broker(),
        {"pool": list(POOL), "top_k": 2, "features": ["intraday_ret"], "min_history_months": 2},
        store=_Store(),
        history_loader=lambda day: frame.filter(pl.col("date") <= day),
    )


async def _decide(strategy: LightGBM1MStrategy, day: dt.date) -> None:
    await strategy.on_bar(dt.datetime.combine(day, dt.time(15, 1)))


def test_real_calendar_month_end_gate_rejects_the_midmonth_session(real_calendar) -> None:
    frame = _frame(_session_slice(real_calendar, dt.date(2024, 1, 1), dt.date(2024, 3, 31)))
    strategy = _strategy(real_calendar, frame)

    assert strategy._is_month_end(MID_MONTH) is False
    assert strategy._is_month_end(MONTH_END) is True


def test_real_calendar_midmonth_as_of_never_samples_the_partial_month(real_calendar) -> None:
    sessions = _session_slice(real_calendar, dt.date(2024, 1, 1), dt.date(2024, 3, 31))
    frame = _frame(sessions)

    mid = month_end_factor_features(frame, sessions, ["intraday_ret"], as_of=MID_MONTH)
    assert dt.date(2024, 2, 1) not in mid

    end = month_end_factor_features(frame, sessions, ["intraday_ret"], as_of=MONTH_END)
    assert end[dt.date(2024, 2, 1)]["A"]["intraday_ret"] == pytest.approx(0.2)
    assert math.isfinite(end[dt.date(2024, 2, 1)]["A"]["intraday_ret"])


def test_real_strategy_rejects_midmonth_signal_but_executes_due_intents(
    real_calendar,
) -> None:
    sessions = _session_slice(real_calendar, dt.date(2023, 6, 1), MONTH_END)
    strategy = _strategy(real_calendar, _frame(sessions))
    due = monthly_intent_payload(
        strategy,
        key="due-1",
        order_id="due-1",
        asset="B",
        signal_date=dt.date(2024, 1, 31),
        execute_date=MID_MONTH,
        direction="buy",
        amount=1_000.0,
        shares=0,
    )
    strategy._store.due_rows.append(due)

    asyncio.run(_decide(strategy, MID_MONTH))

    assert strategy._decision is None
    assert strategy._factor_panel == {}
    assert strategy._store.rows == []
    # The maturing intent still reaches the broker on the mid-month day.
    assert ("buy_amount", "B", 1_000.0) in strategy.broker.orders


def test_real_strategy_samples_only_the_true_month_end(real_calendar) -> None:
    sessions = _session_slice(real_calendar, dt.date(2023, 6, 1), MONTH_END)
    strategy = _strategy(real_calendar, _frame(sessions))

    asyncio.run(_decide(strategy, MONTH_END))

    assert strategy._decision is not None
    assert strategy._decision["signal_date"] == MONTH_END.isoformat()
    assert strategy._decision["feature_source"] == "preset"
    assert strategy._decision_features["A"]["intraday_ret"] == pytest.approx(0.2)

    new_intents = [
        row for row in strategy._store.rows if row["signal_date"] == MONTH_END.isoformat()
    ]
    assert new_intents
    assert all(row["execute_date"] == "2024-03-01" for row in new_intents)
    assert not any(row["signal_date"] == MID_MONTH.isoformat() for row in strategy._store.rows)
