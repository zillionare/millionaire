"""Regression tests for overnight paper recovery when prior close snapshots were missed."""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import polars as pl
import pytest

from quantide.data.models import Position
from quantide.data.models.calendar import calendar
from quantide.data.opening_factors import opening_factors
from quantide.data.sqlite import db
from quantide.service import (
    preopen,
    session_factors,
    shadow_broker,
    strategy_runtime,
    strategy_tasks,
)
from quantide.service.daily_selection import _paper_view, recover_paper_selection
from quantide.service.data_readiness import data_readiness_monitor
from quantide.service.discovery import strategy_loader
from quantide.service.market_data_hub import MarketDataHub
from quantide.service.runtime_models import StrategyRuntime
from quantide.service.sim_broker import PaperBroker
from quantide.service.strategy_session import StrategySession
from quantide.service.strategy_signals import store_for
from quantide.service.strategy_tracking import TrackingStore

T_MINUS_1 = dt.date(2024, 1, 4)
T = dt.date(2024, 1, 5)
T_PLUS_1 = dt.date(2024, 1, 8)
NOW = dt.datetime.combine(T_PLUS_1, dt.time(8, 30))
TRADING_DAYS = (T_MINUS_1, T, T_PLUS_1)

ASSET_A = "000001.SZ"
ASSET_B = "000002.SZ"
PORTFOLIO_ID = "p_overnight"
RID = f"paper:{PORTFOLIO_ID}"


class _FakeBars:
    """In-memory daily bars store supporting both bar range and adjust factor queries."""

    def __init__(self, frame: pl.DataFrame, end: dt.date | None) -> None:
        self._frame = frame
        self.end = end
        self.factor_queries: list[tuple[list[str], dt.date, dt.date]] = []

    def get_bars_in_range(
        self,
        start: dt.date,
        end: dt.date | None = None,
        assets: list[str] | None = None,
        adjust: str | None = None,
        eager_mode: bool = True,
    ) -> pl.DataFrame:
        _ = (adjust, eager_mode)
        stop = end or start
        result = self._frame.filter((pl.col("date") >= start) & (pl.col("date") <= stop))
        if assets is not None:
            result = result.filter(pl.col("asset").is_in(assets))
        return result

    def get_close_adjust_factor(
        self, assets: list[str], start: dt.date, end: dt.date
    ) -> pl.DataFrame:
        self.factor_queries.append((list(assets), start, end))
        return self._frame.filter(
            (pl.col("date") >= start) & (pl.col("date") <= end) & (pl.col("asset").is_in(assets))
        ).select(["date", "asset", "close", "adjust"])


class _RotateStrategy:
    """Strategy verifying T-day aligned holdings before enqueueing T+1 rotation intents."""

    def __init__(self, broker: Any, config: dict[str, Any]) -> None:
        self.broker = broker
        self.config = config
        self._decision: dict[str, Any] = {}

    async def init(self) -> None:
        return None

    async def on_bar(self, tm: dt.datetime) -> None:
        assert tm == dt.datetime.combine(T, dt.time(15, 0))
        pos = self.broker.positions[ASSET_A]
        assert pos.dt == T
        assert pos.shares == 200.0
        assert pos.avail == 200.0
        assert pos.price == pytest.approx(5.0)
        assert pos.mv == pytest.approx(1100.0)
        self._decision = {
            "signal_date": tm.date().isoformat(),
            "data_cutoff": tm.date().isoformat(),
            "status": "ready",
            "targets": [ASSET_B],
            "candidates": [{"asset": ASSET_B}],
        }
        await self.broker.sell_percent(ASSET_A, 1.0, order_time=tm)
        await self.broker.buy_amount(ASSET_B, 10000.0, order_time=tm)


def _patch_calendar(monkeypatch: pytest.MonkeyPatch) -> None:
    def is_trade_day(day: dt.date | dt.datetime) -> bool:
        target = day.date() if isinstance(day, dt.datetime) else day
        return target in TRADING_DAYS

    def day_shift(day: dt.date | dt.datetime, offset: int) -> dt.date:
        target = day.date() if isinstance(day, dt.datetime) else day
        if target in TRADING_DAYS:
            idx = TRADING_DAYS.index(target)
            clamped = max(0, min(len(TRADING_DAYS) - 1, idx + offset))
            return TRADING_DAYS[clamped]
        earlier = [d for d in TRADING_DAYS if d < target]
        later = [d for d in TRADING_DAYS if d > target]
        if offset <= 0 and earlier:
            return earlier[-1]
        if offset > 0 and later:
            return later[0]
        return TRADING_DAYS[0]

    monkeypatch.setattr(calendar, "is_trade_day", is_trade_day)
    monkeypatch.setattr(calendar, "day_shift", day_shift)


def _isolate_opening_factors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opening_factors, "_root", tmp_path / "factors")
    monkeypatch.setattr(opening_factors, "_cache", {})


def _factor_frame(day: dt.date, values: dict[str, float]) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "asset": list(values),
            "date": [day] * len(values),
            "adjust": list(values.values()),
        }
    )


def _bars_frame(*, adjust_t: float | None = 2.0) -> pl.DataFrame:
    rows: list[dict[str, Any]] = [
        dict(
            date=T_MINUS_1,
            asset=ASSET_A,
            open=10.0,
            high=10.5,
            low=9.5,
            close=10.0,
            volume=100000.0,
            adjust=1.0,
            up_limit=11.0,
            down_limit=9.0,
        ),
        dict(
            date=T_MINUS_1,
            asset=ASSET_B,
            open=20.0,
            high=20.5,
            low=19.5,
            close=20.0,
            volume=100000.0,
            adjust=1.0,
            up_limit=22.0,
            down_limit=18.0,
        ),
        dict(
            date=T,
            asset=ASSET_B,
            open=20.0,
            high=20.5,
            low=19.5,
            close=20.0,
            volume=100000.0,
            adjust=1.0,
            up_limit=22.0,
            down_limit=18.0,
        ),
    ]
    if adjust_t is not None:
        rows.append(
            dict(
                date=T,
                asset=ASSET_A,
                open=5.0,
                high=5.6,
                low=4.9,
                close=5.5,
                volume=200000.0,
                adjust=adjust_t,
                up_limit=5.5,
                down_limit=4.5,
            )
        )
    return pl.DataFrame(rows)


def _bind_bars(monkeypatch: pytest.MonkeyPatch, bars: _FakeBars) -> None:
    for module in (strategy_runtime, shadow_broker, session_factors):
        monkeypatch.setattr(module, "daily_bars", bars)
    monkeypatch.setattr(data_readiness_monitor, "_daily_obj", lambda: bars)


def _make_runtime(broker: Any) -> StrategyRuntime:
    return StrategyRuntime(
        RID,
        "paper",
        "RotateStrategy",
        "s1",
        PORTFOLIO_ID,
        "sim",
        "running",
        {"fill_mode": "next_open"},
        principal=100000.0,
        broker=broker,
    )


def _make_session(store: TrackingStore, broker: Any) -> Any:
    runtime = _make_runtime(broker)
    return SimpleNamespace(
        runtime=runtime,
        manager=SimpleNamespace(tracking_store=store),
        strategy=_RotateStrategy(broker, {}),
    )


def test_overnight_recovery_aligns_stale_holding_copy_and_matches_shadow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_calendar(monkeypatch)
    _isolate_opening_factors(tmp_path, monkeypatch)
    bars = _FakeBars(_bars_frame(adjust_t=2.0), end=T)
    _bind_bars(monkeypatch, bars)
    monkeypatch.setattr(
        strategy_loader, "load_from_cache", lambda: {"RotateStrategy": _RotateStrategy}
    )

    store = TrackingStore(tmp_path / "track.db")
    store.ensure_run(RID, PORTFOLIO_ID, start_date=T_MINUS_1, fill_timing="next_open")
    store.update_run(RID, last_tracking_date=T_MINUS_1.isoformat())
    prev_pos = [dict(asset=ASSET_A, shares=100.0, avail=100.0, price=10.0, mv=1000.0)]
    for source in ("actual", "dry_run"):
        store.save_daily(
            runtime_id=RID,
            portfolio_id=PORTFOLIO_ID,
            day=T_MINUS_1,
            source=source,
            cash=90000.0,
            nav=91000.0,
            market_value=1000.0,
            positions=prev_pos,
        )
    store.save_shadow_state(RID, PORTFOLIO_ID, cash=90000.0, positions=prev_pos)

    manager = strategy_runtime.StrategyRuntimeManager(store)
    monkeypatch.setattr(strategy_runtime, "strategy_runtime_manager", manager)
    monkeypatch.setattr(strategy_tasks, "tracking_store", store)
    monkeypatch.setattr(strategy_tasks, "msg_hub", Mock())
    monkeypatch.setattr(strategy_tasks, "scheduler", Mock())
    monkeypatch.setattr(strategy_tasks, "market_now", lambda: NOW)

    db.init(tmp_path / "account.db")
    hub = MarketDataHub()
    hub.preopen = preopen.preopen
    broker: PaperBroker | None = None
    try:
        t1_clock = SimpleNamespace(now=lambda: dt.datetime.combine(T_MINUS_1, dt.time(15, 0)))
        initial = PaperBroker.create(
            PORTFOLIO_ID,
            principal=91000.0,
            market_data=hub,
            clock=t1_clock,
            commission=0.0,
            min_commission=0.0,
        )
        initial._positions[ASSET_A] = Position(
            PORTFOLIO_ID, T_MINUS_1, ASSET_A, 100.0, 0.0, 10.0, 0.0, 1000.0
        )
        initial._cash = 90000.0
        asyncio.run(initial.on_day_close({ASSET_A: 10.0}))
        initial.close()

        broker = PaperBroker.load(
            PORTFOLIO_ID,
            market_data=hub,
            clock=SimpleNamespace(now=lambda: NOW),
        )
        assert broker._strict_factors is True
        assert broker.positions[0].dt == T_MINUS_1
        assert broker.positions[0].shares == 100.0

        runtime = _make_runtime(broker)
        manager._strategy_runtimes[RID] = runtime
        session = StrategySession(
            manager,
            runtime,
            cast(Any, _RotateStrategy(broker, {})),
            [],
            broker,
            "1d",
            "next_open",
            (
                strategy_runtime.NextOpenBrokerProxy,
                strategy_runtime.NextOpenBarBrokerProxy,
            ),
        )

        seen_factor_days: list[dt.date] = []
        original_read = opening_factors.read

        def spy_read(day: dt.date) -> dict[str, float]:
            seen_factor_days.append(day)
            return original_read(day)

        monkeypatch.setattr(opening_factors, "read", spy_read)

        asyncio.run(recover_paper_selection(session, NOW))

        assert session.last_decision == T
        assert seen_factor_days and all(day <= T for day in seen_factor_days)
        assert bars.factor_queries and all(end <= T for _, _, end in bars.factor_queries)
        assert broker.cash == 90000.0
        assert broker.positions[0].dt == T_MINUS_1
        assert broker.positions[0].shares == 100.0
        assert broker.positions[0].price == 10.0
        persisted = db.get_positions(portfolio_id=PORTFOLIO_ID).to_dicts()
        assert persisted[0]["dt"] == T_MINUS_1
        assert persisted[0]["shares"] == 100.0

        tasks = strategy_tasks.StrategyTaskManager()
        tasks.attach(runtime)
        assert tasks.recover_daily(RID) is True

        rows = store.list_next_open_intents()
        paper_orders = [
            (r["method"], r["args"], r["target_date"]) for r in rows if r["runtime_id"] == RID
        ]
        shadow_orders = [
            (r["method"], r["args"], r["target_date"])
            for r in rows
            if r["runtime_id"] == f"{RID}:shadow"
        ]
        expected = [
            ("sell_percent", [ASSET_A, 1.0], T_PLUS_1.isoformat()),
            ("buy_amount", [ASSET_B, 10000.0], T_PLUS_1.isoformat()),
        ]
        assert paper_orders == expected
        assert shadow_orders == expected
        signals = store_for(store.path).list_for_slot(RID, slot=T.isoformat())
        assert set(signals) == {"actual", "shadow"}
    finally:
        if broker is not None:
            broker.close()
        db.close()


def test_paper_view_defers_when_historical_factor_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_calendar(monkeypatch)
    _isolate_opening_factors(tmp_path, monkeypatch)
    bars = _FakeBars(_bars_frame(adjust_t=None), end=T)
    _bind_bars(monkeypatch, bars)

    store = TrackingStore(tmp_path / "track.db")
    store.save_daily(
        runtime_id=RID,
        portfolio_id=PORTFOLIO_ID,
        day=T_MINUS_1,
        source="actual",
        cash=90000.0,
        nav=91000.0,
        market_value=1000.0,
        positions=[dict(asset=ASSET_A, shares=100.0, avail=100.0, price=10.0, mv=1000.0)],
    )
    pos = Position(PORTFOLIO_ID, T_MINUS_1, ASSET_A, 100.0, 100.0, 10.0, 0.0, 1000.0)
    broker = SimpleNamespace(cash=90000.0, positions=[pos])
    session = _make_session(store, broker)

    assert _paper_view(session, T) is None
    assert pos.dt == T_MINUS_1
    assert pos.shares == 100.0


def test_paper_view_defers_when_cached_and_history_factor_bases_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_calendar(monkeypatch)
    _isolate_opening_factors(tmp_path, monkeypatch)
    opening_factors.publish(T_MINUS_1, _factor_frame(T_MINUS_1, {ASSET_A: 2.0}))
    bars = _FakeBars(_bars_frame(adjust_t=2.0), end=T)
    _bind_bars(monkeypatch, bars)

    store = TrackingStore(tmp_path / "track.db")
    pos = Position(PORTFOLIO_ID, T_MINUS_1, ASSET_A, 100.0, 100.0, 10.0, 0.0, 1000.0)
    broker = SimpleNamespace(cash=90000.0, positions=[pos])
    session = _make_session(store, broker)

    assert _paper_view(session, T) is None
    assert pos.dt == T_MINUS_1
    assert pos.shares == 100.0


def test_paper_view_rejects_future_position_or_future_actual_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_calendar(monkeypatch)
    _isolate_opening_factors(tmp_path, monkeypatch)
    bars = _FakeBars(_bars_frame(adjust_t=2.0), end=T)
    _bind_bars(monkeypatch, bars)

    store = TrackingStore(tmp_path / "track.db")
    mixed = [
        Position(PORTFOLIO_ID, T_MINUS_1, ASSET_A, 100.0, 100.0, 10.0, 0.0, 1000.0),
        Position(PORTFOLIO_ID, T_PLUS_1, ASSET_B, 100.0, 0.0, 20.0, 0.0, 2000.0),
    ]
    session_mixed = _make_session(store, SimpleNamespace(cash=70000.0, positions=mixed))
    assert _paper_view(session_mixed, T) is None
    assert not bars.factor_queries

    store.save_daily(
        runtime_id=RID,
        portfolio_id=PORTFOLIO_ID,
        day=T_PLUS_1,
        source="actual",
        cash=80000.0,
        nav=81000.0,
        market_value=1000.0,
        positions=[dict(asset=ASSET_A, shares=100.0, avail=100.0, price=10.0, mv=1000.0)],
    )
    stale_only = [Position(PORTFOLIO_ID, T_MINUS_1, ASSET_A, 100.0, 100.0, 10.0, 0.0, 1000.0)]
    session_future = _make_session(store, SimpleNamespace(cash=90000.0, positions=stale_only))
    assert _paper_view(session_future, T) is None
    assert not bars.factor_queries


def test_paper_view_never_reads_future_opening_factors_even_when_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_calendar(monkeypatch)
    _isolate_opening_factors(tmp_path, monkeypatch)
    opening_factors.publish(T_MINUS_1, _factor_frame(T_MINUS_1, {ASSET_A: 1.0}))
    opening_factors.publish(T, _factor_frame(T, {ASSET_A: 1.0}))
    opening_factors.publish(T_PLUS_1, _factor_frame(T_PLUS_1, {ASSET_A: 5.0}))
    bars = _FakeBars(_bars_frame(adjust_t=1.0), end=T)
    _bind_bars(monkeypatch, bars)

    seen_days: list[dt.date] = []
    original_read = opening_factors.read

    def spy_read(day: dt.date) -> dict[str, float]:
        seen_days.append(day)
        return original_read(day)

    monkeypatch.setattr(opening_factors, "read", spy_read)

    store = TrackingStore(tmp_path / "track.db")
    pos = Position(PORTFOLIO_ID, T_MINUS_1, ASSET_A, 100.0, 100.0, 10.0, 0.0, 1000.0)
    broker = SimpleNamespace(cash=90000.0, positions=[pos])
    session = _make_session(store, broker)

    view = _paper_view(session, T)
    assert view is not None
    assert view.positions[ASSET_A].dt == T
    assert view.positions[ASSET_A].shares == 100.0
    assert view.positions[ASSET_A].price == pytest.approx(10.0)
    assert pos.dt == T_MINUS_1
    assert pos.shares == 100.0
    assert T_PLUS_1 not in seen_days
    assert set(seen_days) == {T_MINUS_1, T}
