"""Regression tests for adjustment-gap rotation and daily maintenance cutoff/yield."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import polars as pl

from quantide.data.fetchers.budget import NoQuotaBudget
from quantide.data.models.stocks import stock_list
from quantide.service import maintenance
from quantide.service.data_backfill import BackfillWindow
from quantide.service.data_gaps import DataGapRecord, DataGapStore
from quantide.service.data_sync import DataSyncService, SyncParams


class _CountingGapStore(DataGapStore):
    """DataGapStore subclass that counts file reads and writes."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.load_count = 0
        self.save_count = 0

    def reset_counts(self) -> None:
        self.load_count = 0
        self.save_count = 0

    def _load(self) -> list[DataGapRecord]:
        self.load_count += 1
        return super()._load()

    def _save(self, records: list[DataGapRecord]) -> None:
        self.save_count += 1
        super()._save(records)


class _FakeDailyBars:
    def __init__(self, end: dt.date | None = None) -> None:
        self.end = end
        self.appended: list[pd.DataFrame] = []

    def get(self, *args: Any, **kwargs: Any) -> Any:
        return None

    def append_data(self, frame: pd.DataFrame) -> None:
        self.appended.append(frame.copy())


class _EventSink:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def record_system_event(self, **kwargs: Any) -> None:
        self.events.append(kwargs)


class _InlineRefetchSync:
    """Minimal DataSyncService stand-in invoking real _refetch_daily_dates."""

    def __init__(self, bars: _FakeDailyBars) -> None:
        self._bars = bars
        self._params: dict[str, SyncParams] = {}

    def create_task(self, params: SyncParams) -> SimpleNamespace:
        task_id = f"task-{len(self._params) + 1}"
        self._params[task_id] = params
        return SimpleNamespace(task_id=task_id)

    def run(self, task_id: str, *, background: bool = False) -> bool:
        DataSyncService._refetch_daily_dates(self._bars, self._params[task_id].daily_refetch_dates)
        return True

    def get_task(self, task_id: str) -> Any:
        return None


def _listed_stocks(assets: list[str]) -> pl.DataFrame:
    return pl.DataFrame({"asset": assets, "list_date": [dt.date(2020, 1, 2)] * len(assets)})


def _patch_calendar_days(
    monkeypatch: Any,
    *,
    sessions: list[dt.date],
    trade_days: set[dt.date],
    prev_map: dict[dt.date, dt.date],
) -> None:
    cal = SimpleNamespace(
        is_trade_day=lambda day: day in trade_days,
        day_shift=lambda day, offset: prev_map[day] if offset < 0 else day,
        get_frames=lambda start, end, _ft: [day for day in sessions if start <= day <= end],
    )
    monkeypatch.setattr(maintenance, "calendar", cal)


def test_omitted_asset_increments_attempts_and_rotates_to_older_gap(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Omitting the gapped symbol on D2 must increment attempts so D1 is not starved."""
    d1, d2 = dt.date(2025, 2, 5), dt.date(2025, 2, 6)
    store = _CountingGapStore(tmp_path / "gaps.json")
    store.record_many(
        [
            DataGapRecord(
                "daily_bars", d2, d2, "missing_adj_factor", asset="000001.SZ", retryable=True
            ),
            DataGapRecord(
                "daily_bars", d1, d1, "missing_adj_factor", asset="000002.SZ", retryable=True
            ),
        ]
    )
    store.reset_counts()

    fetched: list[list[dt.date]] = []

    class _Fetcher:
        def fetch_bars_ext(self, dates: list[dt.date]) -> tuple[pd.DataFrame, list[Any]]:
            fetched.append(list(dates))
            if dates == [d2]:
                # Returns another symbol on D2, omitting 000001.SZ completely.
                return (
                    pd.DataFrame(
                        {
                            "date": [d2],
                            "asset": ["600519.SH"],
                            "close": [1500.0],
                            "adjust": [1.0],
                            "up_limit": [1650.0],
                            "down_limit": [1350.0],
                        }
                    ),
                    [],
                )
            return (
                pd.DataFrame(
                    {
                        "date": [d1],
                        "asset": ["000002.SZ"],
                        "close": [10.0],
                        "adjust": [1.0],
                        "up_limit": [11.0],
                        "down_limit": [9.0],
                    }
                ),
                [],
            )

    fake_bars = _FakeDailyBars(end=d2)
    monkeypatch.setattr(
        stock_list, "_data", _listed_stocks(["000001.SZ", "000002.SZ", "600519.SH"])
    )
    monkeypatch.setattr("quantide.service.data_gaps.DataGapStore", lambda: store)
    monkeypatch.setattr("quantide.service.strategy_runtime.strategy_runtime_manager", _EventSink())
    monkeypatch.setattr("quantide.data.fetchers.registry.get_data_fetcher", lambda: _Fetcher())
    monkeypatch.setattr("quantide.config.settings.get_data_source", lambda: "tushare")
    monkeypatch.setattr("quantide.data.models.daily_bars.daily_bars", fake_bars)
    monkeypatch.setattr(maintenance, "get_settings", lambda: SimpleNamespace(epoch=d1))
    monkeypatch.setattr(maintenance, "market_now", lambda: dt.datetime(2025, 2, 6, 18, 0))
    monkeypatch.setattr(maintenance, "daily_sync_ready_time", lambda: dt.time(17, 35))
    _patch_calendar_days(monkeypatch, sessions=[d1, d2], trade_days={d1, d2}, prev_map={d2: d1})
    monkeypatch.setattr(maintenance, "_current_dataset_dates", lambda: {"daily_bars": {d1, d2}})
    monkeypatch.setattr(maintenance, "_field_upgrade_windows", lambda *a, **kw: ())
    monkeypatch.setattr(maintenance, "_minute_stage_windows", lambda *a, **kw: ())
    monkeypatch.setattr(maintenance, "_source_budget", lambda: NoQuotaBudget("tushare"))
    monkeypatch.setattr(maintenance, "data_sync_service", _InlineRefetchSync(fake_bars))
    monkeypatch.setattr(maintenance, "_trigger_factor_refresh", lambda: None)

    first = maintenance.maintain_data()
    assert fetched == [[d2]]
    assert first.status == "partial"
    assert first.completed_windows == 0
    assert first.reason_code == "skipped_windows"
    active_after_first = {(r.start, r.asset): r for r in store.active()}
    assert active_after_first[(d2, "000001.SZ")].attempts == 2
    assert active_after_first[(d2, "000001.SZ")].resolved_at is None
    assert active_after_first[(d1, "000002.SZ")].attempts == 1

    second = maintenance.maintain_data()
    assert fetched == [[d2], [d1]]
    assert second.status == "completed"
    assert second.completed_windows == 1
    active_after_second = {(r.start, r.asset): r for r in store.active()}
    assert set(active_after_second) == {(d2, "000001.SZ")}


def test_empty_refetch_counts_attempts_in_one_io_and_never_reports_repaired(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Empty source response must count attempts in one I/O and never report repaired."""
    d1, d2 = dt.date(2025, 2, 5), dt.date(2025, 2, 6)
    store = _CountingGapStore(tmp_path / "gaps.json")
    store.record_many(
        [
            DataGapRecord(
                "daily_bars", d2, d2, "missing_adj_factor", asset="000001.SZ", retryable=True
            ),
            DataGapRecord(
                "daily_bars", d1, d1, "missing_adj_factor", asset="000002.SZ", retryable=True
            ),
        ]
    )
    store.reset_counts()

    class _EmptyFetcher:
        def fetch_bars_ext(self, dates: list[dt.date]) -> tuple[pd.DataFrame, list[Any]]:
            return pd.DataFrame(), []

    monkeypatch.setattr(stock_list, "_data", _listed_stocks(["000001.SZ", "000002.SZ"]))
    monkeypatch.setattr("quantide.service.data_gaps.DataGapStore", lambda: store)
    monkeypatch.setattr("quantide.service.strategy_runtime.strategy_runtime_manager", _EventSink())
    monkeypatch.setattr("quantide.data.fetchers.registry.get_data_fetcher", lambda: _EmptyFetcher())
    monkeypatch.setattr("quantide.config.settings.get_data_source", lambda: "tushare")

    fake_bars = _FakeDailyBars(end=d2)
    DataSyncService._refetch_daily_dates(fake_bars, [d2])

    assert fake_bars.appended == []
    assert store.load_count == 1
    assert store.save_count == 1

    active = {(r.start, r.asset): r for r in DataGapStore(store.path).active()}
    assert set(active) == {(d2, "000001.SZ"), (d1, "000002.SZ")}
    assert active[(d2, "000001.SZ")].attempts == 2
    assert active[(d1, "000002.SZ")].attempts == 1

    outcome = maintenance._check_asset_gap_retry(
        BackfillWindow(d2, d2, "gap_retry", ("daily_bars",))
    )
    assert outcome.startswith("missing_adj_factor:")
    next_windows = maintenance._asset_gap_windows(store, d1, d2)
    assert [w.start for w in next_windows] == [d1]


def test_mixed_refetch_reconciles_invalid_repaired_and_omitted_in_single_io(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Invalid, repaired, and omitted assets on one date reconcile in one load/save."""
    day = dt.date(2025, 2, 6)
    store = _CountingGapStore(tmp_path / "gaps.json")
    store.record_many(
        [
            DataGapRecord(
                "daily_bars", day, day, "missing_adj_factor", asset="000001.SZ", retryable=True
            ),
            DataGapRecord(
                "daily_bars", day, day, "missing_adj_factor", asset="000002.SZ", retryable=True
            ),
            DataGapRecord(
                "daily_bars", day, day, "missing_adj_factor", asset="300114.SZ", retryable=True
            ),
        ]
    )
    store.reset_counts()

    class _MixedFetcher:
        def fetch_bars_ext(self, dates: list[dt.date]) -> tuple[pd.DataFrame, list[Any]]:
            return (
                pd.DataFrame(
                    {
                        "date": [day, day],
                        "asset": ["000001.SZ", "000002.SZ"],
                        "close": [10.0, 20.0],
                        "adjust": [1.0, float("nan")],
                        "up_limit": [11.0, 22.0],
                        "down_limit": [9.0, 18.0],
                    }
                ),
                [],
            )

    monkeypatch.setattr(
        stock_list, "_data", _listed_stocks(["000001.SZ", "000002.SZ", "300114.SZ"])
    )
    monkeypatch.setattr("quantide.service.data_gaps.DataGapStore", lambda: store)
    monkeypatch.setattr("quantide.service.strategy_runtime.strategy_runtime_manager", _EventSink())
    monkeypatch.setattr("quantide.data.fetchers.registry.get_data_fetcher", lambda: _MixedFetcher())
    monkeypatch.setattr("quantide.config.settings.get_data_source", lambda: "tushare")

    fake_bars = _FakeDailyBars(end=day)
    DataSyncService._refetch_daily_dates(fake_bars, [day])

    assert store.load_count == 1
    assert store.save_count == 1
    assert len(fake_bars.appended) == 1
    assert fake_bars.appended[0]["asset"].tolist() == ["000001.SZ"]

    active = {r.asset: r for r in DataGapStore(store.path).active()}
    assert set(active) == {"000002.SZ", "300114.SZ"}
    assert active["000002.SZ"].attempts == 2
    assert active["300114.SZ"].attempts == 2


def test_small_backlog_yields_before_daily_sync_deadline(monkeypatch: Any) -> None:
    """Even <=12 historical windows must set a yield deadline before the 17:35 main sync."""
    today = dt.date(2026, 6, 1)
    prev = dt.date(2026, 5, 29)
    windows = (
        BackfillWindow(dt.date(2025, 10, 1), dt.date(2025, 10, 31), "historical", ("daily_bars",)),
        BackfillWindow(dt.date(2025, 9, 1), dt.date(2025, 9, 30), "historical", ("daily_bars",)),
    )
    clock = [dt.datetime(2026, 6, 1, 17, 26)]
    seen_ends: list[dt.date] = []
    ran: list[dt.date] = []

    monkeypatch.setattr(
        maintenance, "get_settings", lambda: SimpleNamespace(epoch=dt.date(2025, 1, 1))
    )
    monkeypatch.setattr(maintenance, "market_now", lambda: clock[0])
    monkeypatch.setattr(maintenance, "daily_sync_ready_time", lambda: dt.time(17, 35))
    _patch_calendar_days(
        monkeypatch, sessions=[prev, today], trade_days={prev, today}, prev_map={today: prev}
    )

    def _plan(_epoch: dt.date, end: dt.date) -> tuple[BackfillWindow, ...]:
        seen_ends.append(end)
        return windows

    def _run(window: BackfillWindow) -> str:
        ran.append(window.start)
        return "ok"

    monkeypatch.setattr(maintenance, "_backfill_windows", _plan)
    monkeypatch.setattr(maintenance, "_run_backfill_window", _run)
    monkeypatch.setattr(maintenance, "_trigger_factor_refresh", lambda: None)

    blocked = maintenance.maintain_data()
    assert seen_ends == [prev]
    assert ran == []
    assert blocked.status == "blocked"
    assert blocked.reason_code == "daily_due"
    assert blocked.remaining_windows == 2

    # Starting at 17:20 runs window 1, then yields before window 2 once clock passes 17:25.
    clock[0] = dt.datetime(2026, 6, 1, 17, 20)

    def _run_and_advance(window: BackfillWindow) -> str:
        ran.append(window.start)
        clock[0] = dt.datetime(2026, 6, 1, 17, 26)
        return "ok"

    monkeypatch.setattr(maintenance, "_run_backfill_window", _run_and_advance)
    partial = maintenance.maintain_data()
    assert ran == [dt.date(2025, 10, 1)]
    assert partial.status == "partial"
    assert partial.completed_windows == 1
    assert partial.remaining_windows == 1
    assert partial.reason_code == "daily_due"


def test_maintain_data_uses_published_history_end_between_1730_and_1735(monkeypatch: Any) -> None:
    """At 17:31 end must stay on previous trading day; at 17:35 today runs without daily_due."""
    today = dt.date(2026, 6, 1)
    prev = dt.date(2026, 5, 29)
    windows = tuple(
        BackfillWindow(
            dt.date(2025, month, 1), dt.date(2025, month, 28), "historical", ("daily_bars",)
        )
        for month in range(1, 13)
    ) + (BackfillWindow(today, today, "tail", ("daily_bars",)),)
    clock = [dt.datetime(2026, 6, 1, 17, 31)]
    seen_ends: list[dt.date] = []
    ran: list[BackfillWindow] = []

    monkeypatch.setattr(
        maintenance, "get_settings", lambda: SimpleNamespace(epoch=dt.date(2025, 1, 1))
    )
    monkeypatch.setattr(maintenance, "market_now", lambda: clock[0])
    monkeypatch.setattr(maintenance, "daily_sync_ready_time", lambda: dt.time(17, 35))
    _patch_calendar_days(
        monkeypatch, sessions=[prev, today], trade_days={prev, today}, prev_map={today: prev}
    )

    def _plan(_epoch: dt.date, end: dt.date) -> tuple[BackfillWindow, ...]:
        seen_ends.append(end)
        return windows

    def _run(window: BackfillWindow) -> str:
        ran.append(window)
        return "ok"

    monkeypatch.setattr(maintenance, "_backfill_windows", _plan)
    monkeypatch.setattr(maintenance, "_run_backfill_window", _run)
    monkeypatch.setattr(maintenance, "_trigger_factor_refresh", lambda: None)

    before_ready = maintenance.maintain_data()
    assert seen_ends == [prev]
    assert ran == []
    assert before_ready.status == "blocked"
    assert before_ready.reason_code == "daily_due"

    clock[0] = dt.datetime(2026, 6, 1, 17, 35)
    at_ready = maintenance.maintain_data()
    assert seen_ends == [prev, today]
    assert len(ran) == maintenance.MAX_BACKFILL_WINDOWS_PER_RUN
    assert at_ready.status == "partial"
    assert at_ready.completed_windows == maintenance.MAX_BACKFILL_WINDOWS_PER_RUN
    assert at_ready.remaining_windows == 1
    assert at_ready.reason_code == "window_limit"


def test_maintain_data_follows_configured_daily_sync_cron(monkeypatch: Any) -> None:
    """Cutoff date and yield deadline must both follow configured daily_bars_sync cron."""
    from quantide.web.pages.system import job_definitions

    today = dt.date(2026, 6, 1)
    prev = dt.date(2026, 5, 29)
    windows = (
        BackfillWindow(dt.date(2025, 10, 1), dt.date(2025, 10, 31), "historical", ("daily_bars",)),
    )
    clock = [dt.datetime(2026, 6, 1, 17, 36)]
    seen_ends: list[dt.date] = []

    monkeypatch.setitem(job_definitions.PREDEFINED_JOBS["daily_bars_sync"], "cron", "50 17 * * 1-5")
    monkeypatch.setattr(
        maintenance, "get_settings", lambda: SimpleNamespace(epoch=dt.date(2025, 1, 1))
    )
    monkeypatch.setattr(maintenance, "market_now", lambda: clock[0])
    _patch_calendar_days(
        monkeypatch, sessions=[prev, today], trade_days={prev, today}, prev_map={today: prev}
    )

    def _plan(_epoch: dt.date, end: dt.date) -> tuple[BackfillWindow, ...]:
        seen_ends.append(end)
        return windows

    monkeypatch.setattr(maintenance, "_backfill_windows", _plan)
    monkeypatch.setattr(maintenance, "_run_backfill_window", lambda _w: "ok")
    monkeypatch.setattr(maintenance, "_trigger_factor_refresh", lambda: None)

    assert maintenance.daily_sync_ready_time() == dt.time(17, 50)

    early = maintenance.maintain_data()
    assert seen_ends == [prev]
    assert early.status == "completed"
    assert early.completed_windows == 1

    clock[0] = dt.datetime(2026, 6, 1, 17, 42)
    yielding = maintenance.maintain_data()
    assert seen_ends == [prev, prev]
    assert yielding.status == "blocked"
    assert yielding.reason_code == "daily_due"

    clock[0] = dt.datetime(2026, 6, 1, 17, 50)
    published = maintenance.maintain_data()
    assert seen_ends == [prev, prev, today]
    assert published.status == "completed"
    assert published.completed_windows == 1


def test_history_deadline_skips_non_trading_weekday_holiday(monkeypatch: Any) -> None:
    """A weekday holiday has no EOD publication, so historical backfill need not yield."""
    holiday = dt.date(2026, 10, 1)
    _patch_calendar_days(monkeypatch, sessions=[], trade_days=set(), prev_map={})
    monkeypatch.setattr(maintenance, "daily_sync_ready_time", lambda: dt.time(17, 35))
    assert maintenance._history_deadline(dt.datetime(2026, 10, 1, 17, 28)) is None
    assert holiday.weekday() < 5
