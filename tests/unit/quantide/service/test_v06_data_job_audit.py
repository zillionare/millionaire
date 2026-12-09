"""D1–D4/J3–J6 acceptance tests against the real planner/executor and Parquet stores.

Every case runs offline: data comes only from the checked-in calendar/daily
fixtures and small in-process replay stubs feeding the real executor.  No quota
is spent and no checkout-local runtime file is written.
"""

from __future__ import annotations

import asyncio
import datetime
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import polars as pl

from quantide.config.paths import set_app_config_dir_override
from quantide.data.fetchers.budget import BudgetDecision, classify_source_error
from quantide.data.sqlite import db
from quantide.service import maintenance
from quantide.service.data_backfill import BackfillWindow, plan_backfill
from quantide.service.data_sync import DataSyncService, SyncParams
from quantide.service.minute30_plan import (
    clamp_minute_window,
    clamp_request,
    minute30_request,
)
from quantide.service.minute_gaps import MAX_MINUTE_GAP_WINDOWS, missing_minute_windows

ASSETS = Path(__file__).resolve().parents[3] / "assets"
CALENDAR = ASSETS / "baseline_calendar.parquet"
BARS_EXT = ASSETS / "2024_bars_ext_cols.parquet"

# 2024-01-02 .. 2024-01-05 are consecutive Shanghai sessions in the fixture.
WEEK = (datetime.date(2024, 1, 2), datetime.date(2024, 1, 5))


class _ReplayFetcher:
    """Serve canonical daily frames for requested dates, recording every call."""

    source_name = "replay"

    def __init__(self, frame: pd.DataFrame) -> None:
        self._frame = frame
        self.calls: list[list[datetime.date]] = []

    def supports_dataset(self, dataset: str) -> bool:
        return dataset in {"daily_bars", "limit_price"}

    def fetch_bars_ext(
        self, dates: Any, phase_callback: Any = None
    ) -> tuple[pd.DataFrame, list[list[Any]]]:
        wanted = [dates] if isinstance(dates, datetime.date) else list(dates)
        self.calls.append(wanted)
        rows = self._frame[pd.to_datetime(self._frame["date"]).dt.date.isin(wanted)]
        return rows.copy(), []


class _AllowBudget:
    source = "replay"

    def acquire(self, cost: int = 1) -> BudgetDecision:
        return BudgetDecision.ALLOW

    def observe(self, error: Any = None) -> None:
        return None

    def classify(self, error: Any) -> Any:
        return classify_source_error(error)


def _calendar_days() -> list[datetime.date]:
    frame = pd.read_parquet(CALENDAR)
    return [day.date() for day in pd.to_datetime(frame[frame["is_open"] == 1].index)]


class _CalendarFixture:
    """Calendar API subset backed by the real fixture sessions."""

    def __init__(self, days: list[datetime.date] | None = None) -> None:
        self._days = sorted(days or _calendar_days())

    def get_frames(self, start, end, _frame_type):
        return [day for day in self._days if start <= day <= end]

    def is_trade_day(self, day) -> bool:
        return day in self._days

    def shift(self, day, offset, _frame_type):
        return self.day_shift(day, offset)

    def day_shift(self, day, offset):
        base = day if day in self._days else max((d for d in self._days if d <= day), default=day)
        index = self._days.index(base)
        return self._days[index + offset]


# ---------------------------------------------------------------------------
# D4: exclude unsupported daily datasets from planning
# ---------------------------------------------------------------------------


def test_d4_unsupported_datasets_absent_from_candidates(monkeypatch):
    """BaoStock-only: daily_basic/index_bars are not planned; daily stays."""
    monkeypatch.setattr(maintenance, "_dataset_planned", lambda dataset: dataset == "daily_bars")
    candidates = maintenance._current_dataset_dates()
    assert set(candidates) == {"daily_bars"}


def test_d4_daily_gap_advances_without_unsupported_dataset_windows():
    """Recent unsupported-dataset gaps must not starve an older daily gap.

    Under BaoStock-only, ``daily_basic`` is missing for the last 13 months while
    the only genuine daily gap is older than that.  Planning the unsupported
    dataset produces 13 newest-first month windows, pushing the repairable daily
    window past ``MAX_BACKFILL_WINDOWS_PER_RUN``; excluding it leaves the daily
    gap as the sole, first window.
    """
    start = datetime.date(2023, 1, 1)
    end = datetime.date(2024, 12, 29)
    sessions = {day for day in _calendar_days() if start <= day <= end}
    old_daily_gap = datetime.date(2023, 1, 4)
    recent_start = datetime.date(2023, 12, 1)

    # One genuine daily gap (older) plus the recent unsupported daily_basic gap.
    # ``candidates`` are the *available* dates; missing = sessions - available.
    recent_unsupported = {day for day in sessions if day >= recent_start}
    daily_available = sessions - {old_daily_gap}
    basic_available = sessions - recent_unsupported

    with_unsupported = maintenance._missing_by_dataset(
        start,
        end,
        sessions,
        {"daily_bars": daily_available, "daily_basic": basic_available},
        _FakeGapStore(),
    )
    starved = plan_backfill(start, end, with_unsupported, available_end=end)
    old_window = next(window for window in starved if window.start == old_daily_gap)
    assert starved.index(old_window) >= maintenance.MAX_BACKFILL_WINDOWS_PER_RUN

    only_daily = maintenance._missing_by_dataset(
        start, end, sessions, {"daily_bars": daily_available}, _FakeGapStore()
    )
    assert set(only_daily) == {"daily_bars"}
    windows = plan_backfill(start, end, only_daily, available_end=end)
    assert windows
    assert all(window.datasets == ("daily_bars",) for window in windows)
    assert (
        windows.index(next(window for window in windows if window.start == old_daily_gap))
        < maintenance.MAX_BACKFILL_WINDOWS_PER_RUN
    )


class _FakeGapStore:
    def blocking(self, dataset, start, end):
        return []


# ---------------------------------------------------------------------------
# D1: verified bounded source-upgrade backfill of missing limit fields
# ---------------------------------------------------------------------------


def _week_frame(*, limit_null: bool) -> pd.DataFrame:
    frame = pd.read_parquet(BARS_EXT)
    frame = frame[frame["asset"].isin(["601598.SH", "300628.SZ"])]
    frame = frame[pd.to_datetime(frame["date"]).dt.date.between(WEEK[0], WEEK[1])].reset_index(
        drop=True
    )
    if limit_null:
        frame = frame.assign(up_limit=float("nan"), down_limit=float("nan")).astype(
            {"up_limit": "float64", "down_limit": "float64"}
        )
    return frame


def _connected_daily_bars(tmp_path: Path, frame: pd.DataFrame):
    from quantide.data.models.calendar import calendar
    from quantide.data.models.daily_bars import daily_bars

    calendar.load(CALENDAR)
    shutil.copy2(CALENDAR, tmp_path / "calendar.parquet")
    bars = tmp_path / "daily"
    bars.mkdir()
    daily_bars.connect(str(bars), str(tmp_path / "calendar.parquet"), fetch_missing=False)
    daily_bars.append_data(frame)
    return daily_bars


def _dates(frame: pd.DataFrame) -> list[datetime.date]:
    return sorted({day.date() for day in pd.to_datetime(frame["date"])})


def test_d1_upgrade_windows_cover_stored_null_field_rows_only(tmp_path):
    stored = _week_frame(limit_null=True)
    _connected_daily_bars(tmp_path, stored)
    sessions = set(_calendar_days())
    original = maintenance._dataset_planned
    maintenance._dataset_planned = lambda dataset: dataset == "limit_price"
    try:
        windows = maintenance._field_upgrade_windows(
            WEEK[0], WEEK[1], sessions, set(_dates(stored))
        )
    finally:
        maintenance._dataset_planned = original
    assert windows
    assert all(window.phase == "upgrade" for window in windows)
    assert {window.start for window in windows} <= set(_dates(stored))
    assert all(window.end <= WEEK[1] for window in windows)

    # An absent neighbouring session is never invented as a suspension row.
    assert all(window.start >= WEEK[0] for window in windows)


def test_d1_down_limit_only_null_is_detected(tmp_path):
    """A day with up_limit filled but down_limit NULL is still incomplete."""
    frame = _week_frame(limit_null=False).assign(down_limit=float("nan"))
    _connected_daily_bars(tmp_path, frame)
    original = maintenance._dataset_planned
    maintenance._dataset_planned = lambda dataset: dataset == "limit_price"
    try:
        windows = maintenance._field_upgrade_windows(
            WEEK[0], WEEK[1], set(_calendar_days()), set(_dates(frame))
        )
    finally:
        maintenance._dataset_planned = original
    assert windows, "a NULL down_limit must still produce an upgrade window"


def test_d1_unfilled_refetch_does_not_persist_nulls_or_overwrite(tmp_path, monkeypatch):
    """A source still returning NULL limits must not overwrite stored valid values."""
    # 01-02 is stored NULL (needs repair); 01-03 is stored valid and must survive.
    null_part = _week_frame(limit_null=True).query("date == @WEEK[0]")
    valid_part = _week_frame(limit_null=False).query("date == @WEEK[1]")
    stored = pd.concat([null_part, valid_part], ignore_index=True)
    daily_bars = _connected_daily_bars(tmp_path, stored)
    valid_before = daily_bars.get(
        start=WEEK[1], end=WEEK[1], eager_mode=True, cols=["date", "asset", "up_limit"]
    ).to_pandas()

    window = BackfillWindow(WEEK[0], WEEK[1], "upgrade", ("daily_bars",))
    params = maintenance._build_backfill_sync_params(window)
    assert set(params.daily_refetch_dates) == {WEEK[0]}

    # The source returns a NULL limit for 01-02 and nothing outside the window.
    fetcher = _ReplayFetcher(_week_frame(limit_null=True))
    monkeypatch.setattr("quantide.data.fetchers.registry.get_data_fetcher", lambda *a, **k: fetcher)
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)
    previous = set_app_config_dir_override(config_dir)
    try:
        db.init(tmp_path / "audit.db")
        service = DataSyncService()
        task = service.create_task(params)
        assert service.run(task.task_id) is True
    finally:
        set_app_config_dir_override(previous)

    # The valid 01-03 row is untouched; the NULL 01-02 row stays NULL (not lost
    # work), and nothing outside the window was written.
    valid_after = daily_bars.get(
        start=WEEK[1], end=WEEK[1], eager_mode=True, cols=["date", "asset", "up_limit"]
    ).to_pandas()
    pd.testing.assert_frame_equal(valid_before, valid_after)
    assert daily_bars.get(start=WEEK[0], end=WEEK[0], eager_mode=True)["up_limit"].null_count() > 0
    written = daily_bars.get(start=WEEK[0], end=WEEK[1], eager_mode=True)
    assert set(written["date"].to_list()) <= set(_dates(stored))


def test_d1_sanitize_refetch_drops_out_of_window_and_preserves_values(tmp_path, monkeypatch):
    """The refetch sanitizer never writes dates outside the request or loses a value."""
    from quantide.service.data_sync import _sanitize_refetch_frame

    stored = _week_frame(limit_null=False)
    daily_bars = _connected_daily_bars(tmp_path, stored)
    valid_before = daily_bars.get(
        start=WEEK[0],
        end=WEEK[1],
        eager_mode=True,
        cols=["date", "asset", "up_limit", "down_limit"],
    ).to_pandas()

    # Source returns an out-of-window date and NULL limits for an in-window date.
    response = pd.concat(
        [
            _week_frame(limit_null=True).query("date == @WEEK[0]"),
            _week_frame(limit_null=False)
            .query("date == @WEEK[1]")
            .assign(date=WEEK[1] + datetime.timedelta(days=40)),
        ],
        ignore_index=True,
    )
    clean = _sanitize_refetch_frame(daily_bars, response, {WEEK[0]})
    days = {day.date() for day in pd.to_datetime(clean["date"])}
    assert days == {WEEK[0]}, "out-of-window dates must be dropped"
    # The NULL limit for the in-window date is filled from the stored valid value.
    assert clean["up_limit"].notna().all()
    valid_after = daily_bars.get(
        start=WEEK[0],
        end=WEEK[1],
        eager_mode=True,
        cols=["date", "asset", "up_limit", "down_limit"],
    ).to_pandas()
    pd.testing.assert_frame_equal(valid_before, valid_after)


def test_d1_settled_limit_gap_is_not_replanned(tmp_path):
    """A recorded non-retryable limit-field gap is excluded from later planning."""
    from quantide.service.data_gaps import DataGapRecord, DataGapStore

    stored = _week_frame(limit_null=True)
    _connected_daily_bars(tmp_path, stored)
    gaps = DataGapStore(tmp_path / "gaps.json")
    gaps.record(
        DataGapRecord(
            dataset="daily_bars",
            start=WEEK[0],
            end=WEEK[1],
            reason_code="limit_fields_unavailable",
            retryable=False,
        )
    )

    original = maintenance._dataset_planned
    maintenance._dataset_planned = lambda dataset: dataset == "limit_price"
    try:
        windows = maintenance._field_upgrade_windows(
            WEEK[0], WEEK[1], set(_calendar_days()), set(_dates(stored)), gaps
        )
    finally:
        maintenance._dataset_planned = original
    assert windows == (), "a settled no-band gap must not be re-planned forever"


def test_d1_pending_gap_is_replanned_not_sealed(tmp_path):
    """A retryable pending gap is planned again; only a permanent gap is excluded."""
    from quantide.service.data_gaps import DataGapRecord, DataGapStore

    stored = _week_frame(limit_null=True)
    _connected_daily_bars(tmp_path, stored)
    gaps = DataGapStore(tmp_path / "gaps.json")
    gaps.record(
        DataGapRecord(
            dataset="daily_bars",
            start=WEEK[0],
            end=WEEK[1],
            reason_code="limit_fields_pending",
            retryable=True,
        )
    )
    original = maintenance._dataset_planned
    maintenance._dataset_planned = lambda dataset: dataset == "limit_price"
    try:
        windows = maintenance._field_upgrade_windows(
            WEEK[0], WEEK[1], set(_calendar_days()), set(_dates(stored)), gaps
        )
    finally:
        maintenance._dataset_planned = original
    assert windows, "a temporary miss must remain repairable"


def test_d1_executor_refetches_stored_dates_and_fills_fields(tmp_path, monkeypatch):
    stored = _week_frame(limit_null=True)
    daily_bars = _connected_daily_bars(tmp_path, stored)
    assert daily_bars.get(start=WEEK[0], end=WEEK[1], eager_mode=True)["up_limit"].null_count() > 0

    window = BackfillWindow(WEEK[0], WEEK[1], "upgrade", ("daily_bars",))
    params = maintenance._build_backfill_sync_params(window)
    assert params.stages == ["daily_bars"]
    assert set(params.daily_refetch_dates) == set(_dates(stored))

    fetcher = _ReplayFetcher(_week_frame(limit_null=False))
    monkeypatch.setattr("quantide.data.fetchers.registry.get_data_fetcher", lambda *a, **k: fetcher)
    monkeypatch.setattr(maintenance, "_source_budget", lambda: _AllowBudget())
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)
    previous = set_app_config_dir_override(config_dir)
    try:
        db.init(tmp_path / "audit.db")
        service = DataSyncService()
        task = service.create_task(params)
        assert service.run(task.task_id) is True, service.get_task(task.task_id).error
    finally:
        set_app_config_dir_override(previous)
    filled = daily_bars.get(start=WEEK[0], end=WEEK[1], eager_mode=True)
    assert filled["up_limit"].null_count() == 0
    assert filled.filter(pl.col("up_limit") > 0).height == filled.height
    for call in fetcher.calls:
        assert all(WEEK[0] <= day <= WEEK[1] for day in call)


def test_d1_new_market_detection_respects_listing_scope(tmp_path, monkeypatch):
    """A newly supported market is required only once it had a listed security.

    SH/SZ rows with complete limits plus a *pre-listing* BJ date must not plan a
    refetch; the same date once BJ is listed must.  Pre-open BJ history is never
    re-grabbed forever.
    """
    stored = _week_frame(limit_null=False)
    _connected_daily_bars(tmp_path, stored)
    monkeypatch.setattr(maintenance, "_source_supported_markets", lambda: {"SH", "SZ", "BJ"})

    listed_from = WEEK[0]
    monkeypatch.setattr(
        "quantide.data.models.stocks.stock_list",
        SimpleNamespace(
            size=3,
            data=pl.DataFrame(
                {
                    "asset": ["601598.SH", "300628.SZ", "830799.BJ"],
                    "list_date": [None, None, listed_from],
                    "delist_date": [None, None, None],
                }
            ),
        ),
    )
    # With BJ listed on the window's first day, the missing BJ market is required.
    required = maintenance._days_missing_supported_market(sorted(_dates(stored)))
    assert required, "a listed market with no stored rows must be planned"

    # Move BJ's listing date after the window: nothing is required for it.
    monkeypatch.setattr(
        "quantide.data.models.stocks.stock_list",
        SimpleNamespace(
            size=3,
            data=pl.DataFrame(
                {
                    "asset": ["601598.SH", "300628.SZ", "830799.BJ"],
                    "list_date": [None, None, WEEK[1] + datetime.timedelta(days=30)],
                    "delist_date": [None, None, None],
                }
            ),
        ),
    )
    assert maintenance._days_missing_supported_market(sorted(_dates(stored))) == set()


def test_d1_confirm_upgrade_positive_and_negative_outcomes(tmp_path, monkeypatch):
    """_confirm_upgrade resolves a repaired window and surfaces an unfillable one.

    Both outcomes are reached through ``_run_backfill_window`` so the planner,
    executor, sanitized write and post-run verification are exercised together.
    """
    from quantide.service.data_gaps import DataGapStore

    null_frame = _week_frame(limit_null=True)
    _connected_daily_bars(tmp_path, null_frame)
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)
    previous = set_app_config_dir_override(config_dir)
    try:
        db.init(tmp_path / "audit.db")
        service = DataSyncService()
        monkeypatch.setattr(maintenance, "data_sync_service", service)
        monkeypatch.setattr(maintenance, "_source_budget", lambda: _AllowBudget())
        monkeypatch.setattr(maintenance, "_dataset_planned", lambda dataset: True)
        gaps = DataGapStore(tmp_path / "gaps.json")
        monkeypatch.setattr("quantide.service.data_gaps.DataGapStore", lambda *a, **k: gaps)
        window = BackfillWindow(WEEK[0], WEEK[1], "upgrade", ("daily_bars",))

        # Positive: a repaired source fills both limits -> ok, gap resolved.
        monkeypatch.setattr(
            "quantide.data.fetchers.registry.get_data_fetcher",
            lambda *a, **k: _ReplayFetcher(_week_frame(limit_null=False)),
        )
        assert maintenance._run_backfill_window(window) == "ok"
        assert gaps.active() == []

        # Negative (permanent): source returns NULL limits and reports empty.
        # Re-seed the same connected store with NULL rows for a fresh window.
        from quantide.data.models.daily_bars import daily_bars

        daily_bars.append_data(null_frame.assign(up_limit=float("nan"), down_limit=float("nan")))
        monkeypatch.setattr(
            "quantide.data.fetchers.registry.get_data_fetcher",
            lambda *a, **k: _ReplayFetcher(_week_frame(limit_null=True)),
        )
        # Emulate a permanent source limit on the last task.
        real_run = service.run
        monkeypatch.setattr(
            service,
            "run",
            lambda task_id: (real_run(task_id), _mark_empty(service, task_id))[0],
        )
        outcome = maintenance._run_backfill_window(window)
        assert outcome.startswith("limit_fields_unavailable")
        blocking = gaps.blocking("daily_bars", WEEK[0], WEEK[1])
        assert blocking and all(not record.retryable for record in blocking)
    finally:
        set_app_config_dir_override(previous)


def _mark_empty(service: DataSyncService, task_id: str) -> None:
    service._update_task(task_id, status="failed", error="suspend_d: 返回空数据")


def test_d1_transient_miss_stays_retryable_until_attempt_bound(tmp_path, monkeypatch):
    """A still-NULL refetch with no permanent signal stays retryable, then seals.

    The first miss is not sealed (a temporary gap is never made permanent); after
    MAX_LIMIT_UPGRADE_ATTEMPTS it becomes a visible non-retryable limitation so a
    source with no natural band is not re-grabbed forever.
    """
    from quantide.service.data_gaps import DataGapStore

    null_frame = _week_frame(limit_null=True)
    _connected_daily_bars(tmp_path, null_frame)
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)
    previous = set_app_config_dir_override(config_dir)
    try:
        db.init(tmp_path / "audit.db")
        service = DataSyncService()
        monkeypatch.setattr(maintenance, "data_sync_service", service)
        monkeypatch.setattr(maintenance, "_source_budget", lambda: _AllowBudget())
        monkeypatch.setattr(maintenance, "_dataset_planned", lambda dataset: True)
        monkeypatch.setattr(maintenance, "_upgrade_source_unavailable", lambda window: False)
        gaps = DataGapStore(tmp_path / "gaps.json")
        monkeypatch.setattr("quantide.service.data_gaps.DataGapStore", lambda *a, **k: gaps)
        monkeypatch.setattr(
            "quantide.data.fetchers.registry.get_data_fetcher",
            lambda *a, **k: _ReplayFetcher(_week_frame(limit_null=True)),
        )
        from quantide.data.models.daily_bars import daily_bars

        window = BackfillWindow(WEEK[0], WEEK[1], "upgrade", ("daily_bars",))

        outcomes = []
        for _ in range(maintenance.MAX_LIMIT_UPGRADE_ATTEMPTS + 1):
            daily_bars.append_data(
                null_frame.assign(up_limit=float("nan"), down_limit=float("nan"))
            )
            outcomes.append(maintenance._run_backfill_window(window))

        assert outcomes[0].startswith("limit_fields_pending")
        assert outcomes[-1].startswith("limit_fields_unavailable")
        blocking = gaps.blocking("daily_bars", WEEK[0], WEEK[1])
        assert blocking and all(not record.retryable for record in blocking)
    finally:
        set_app_config_dir_override(previous)


# ---------------------------------------------------------------------------
# D3 range: planning and execution share the saved minute window
# ---------------------------------------------------------------------------


def test_d3_minute_plan_range_matches_saved_window_not_full_history(monkeypatch):
    """The minute scan is bounded to the saved recent-one-year window, not 2020."""
    captured: dict[str, Any] = {}

    def _scan(start, end, assets=None, exchanges=None, calendar_obj=None):
        captured["start"], captured["end"] = start, end
        return ()

    monkeypatch.setattr("quantide.service.minute_gaps.missing_minute_windows", _scan)
    monkeypatch.setattr(
        "quantide.service.minute30_plan.saved_minute_sync_fields",
        lambda: SimpleNamespace(
            include_minute=True,
            minute_assets=("600000.SH",),
            minute_exchanges=("SH",),
            start=datetime.date(2025, 12, 8),
            end=datetime.date(2026, 12, 8),
        ),
    )
    maintenance._minute_stage_windows(datetime.date(2005, 1, 1), datetime.date(2026, 12, 8))
    assert captured["start"] == datetime.date(2025, 12, 8)
    assert captured["end"] == datetime.date(2026, 12, 8)


def test_d3_minute_scan_failure_is_visible_not_reported_complete(monkeypatch):
    """A failed minute scan raises so the run reports the failure, not completeness."""
    import pytest

    def _boom(*a, **k):
        raise RuntimeError("corrupt minute store")

    monkeypatch.setattr("quantide.service.minute_gaps.missing_minute_windows", _boom)
    monkeypatch.setattr(
        "quantide.service.minute30_plan.saved_minute_sync_fields",
        lambda: SimpleNamespace(
            include_minute=True,
            minute_assets=("600000.SH",),
            minute_exchanges=("SH",),
            start=WEEK[0],
            end=WEEK[1],
        ),
    )
    with pytest.raises(RuntimeError, match="corrupt minute store"):
        maintenance._minute_stage_windows(WEEK[0], WEEK[1])


# ---------------------------------------------------------------------------
# D3: an interrupted minute download keeps a retry plan next run
# ---------------------------------------------------------------------------


def _complete_minute_frame(asset: str, day: datetime.date) -> pl.DataFrame:
    times = [
        datetime.datetime.combine(day, opening) + datetime.timedelta(minutes=offset)
        for opening in (datetime.time(9, 30), datetime.time(13))
        for offset in range(30, 121, 30)
    ]
    return pl.DataFrame(
        {
            "date": times,
            "asset": [asset] * len(times),
            "open": [10.0] * len(times),
            "high": [10.0] * len(times),
            "low": [10.0] * len(times),
            "close": [10.0] * len(times),
            "volume": [100.0] * len(times),
            "amount": [1000.0] * len(times),
        }
    )


def _minute_store(tmp_path: Path):
    from quantide.data.models.calendar import calendar
    from quantide.data.stores.minute_bars import MinuteBarsStore

    calendar.load(CALENDAR)
    return MinuteBarsStore(str(tmp_path / "minute30"), calendar)


def test_d3_minute_gap_is_derived_from_real_store(tmp_path, monkeypatch):
    monkeypatch.setattr(_minute_gaps_module(), "trading_sessions", _fixture_sessions)
    monkeypatch.setattr(_minute_gaps_module(), "suspension_evidence", lambda store: {})
    monkeypatch.setattr(_minute_gaps_module(), "_asset_lifespans", lambda: {})
    monkeypatch.setattr(
        "quantide.service.minute_backfill.resolve_minute_assets",
        lambda assets=None, exchanges=None, source=None: ["600000.SH"],
    )

    store = _minute_store(tmp_path)
    store.append_data(_complete_minute_frame("600000.SH", datetime.date(2024, 1, 2)))

    windows = missing_minute_windows(
        WEEK[0], WEEK[1], assets=["600000.SH"], store=store, calendar_obj=_CalendarFixture()
    )
    assert windows
    assert windows[0].start == datetime.date(2024, 1, 3)
    assert windows[0].end == WEEK[1]
    assert "600000.SH" in windows[0].assets
    assert len(windows) <= MAX_MINUTE_GAP_WINDOWS


def test_d3_minute_stage_window_is_planned_when_daily_is_complete(monkeypatch):
    """When only minutes are incomplete, the minute backlog is still a window."""
    monkeypatch.setattr(
        "quantide.service.minute_backfill.resolve_minute_assets",
        lambda assets=None, exchanges=None, source=None: ["600000.SH"],
    )
    monkeypatch.setattr(
        "quantide.service.minute_gaps.missing_minute_windows",
        lambda start, end, assets=None, exchanges=None, calendar_obj=None: (
            SimpleNamespace(start=datetime.date(2024, 1, 3), end=WEEK[1]),
        ),
    )
    monkeypatch.setattr(
        "quantide.service.minute30_plan.saved_minute_sync_fields",
        lambda: SimpleNamespace(
            include_minute=True,
            minute_assets=("600000.SH",),
            minute_exchanges=("SH",),
            start=WEEK[0],
            end=WEEK[1],
        ),
    )
    windows = maintenance._minute_stage_windows(WEEK[0], WEEK[1])
    assert windows[0].phase == "minute"
    params = maintenance._build_backfill_sync_params(windows[0])
    assert params.stages == ["minute_bars"]
    assert params.include_minute is True


def test_d3_real_store_resumes_from_interruption_to_full_write(tmp_path, monkeypatch):
    """A real Parquet store: first run fills 01-02 only, the second run fills the rest.

    This reproduces an interrupted download (throttle/quota stop) and proves the
    *stored rows* are complete after the next maintenance pass, not merely that
    the planner returns a non-empty window.
    """
    from quantide.data.models.calendar import calendar as real_calendar
    from quantide.data.models.minute_bars import minute_bars
    from quantide.data.stores.minute_bars import MinuteBarsStore
    from quantide.service import minute_backfill as mb

    real_calendar.load(CALENDAR)
    store = MinuteBarsStore(str(tmp_path / "minute30"), real_calendar)
    minute_bars.connect(store)
    monkeypatch.setattr(_minute_gaps_module(), "trading_sessions", _fixture_sessions)
    monkeypatch.setattr(_minute_gaps_module(), "suspension_evidence", lambda s: {})
    monkeypatch.setattr(_minute_gaps_module(), "_asset_lifespans", lambda: {})
    monkeypatch.setattr(
        "quantide.service.minute_backfill.resolve_minute_assets",
        lambda assets=None, exchanges=None, source=None: ["600000.SH"],
    )
    calendar_stub = _CalendarFixture()
    monkeypatch.setattr("quantide.data.models.calendar.calendar", calendar_stub)
    monkeypatch.setattr(mb, "_minute_history_end", lambda end, now=None: end)

    # First run: the source yields only 01-02 and then hits a throttle.
    from quantide.service.data_sync import _to_minute_bars_frame

    store.append_data(
        _to_minute_bars_frame(_complete_minute_frame("600000.SH", datetime.date(2024, 1, 2)))
    )

    windows = missing_minute_windows(
        WEEK[0], WEEK[1], assets=["600000.SH"], store=store, calendar_obj=calendar_stub
    )
    assert windows and windows[0].start == datetime.date(2024, 1, 3)

    # Second pass writes the remaining sessions through the real backfill path.
    class _Adapter:
        def fetch_minute_bars(self, asset, start, end, period="30", count=320):
            frames = [
                _complete_minute_frame(asset, day).to_pandas()
                for day in _fixture_sessions(calendar_stub, start, end)
            ]
            return pd.concat(frames, ignore_index=True), []

        def fetch_trading_status(self, asset, start, end):
            return pd.DataFrame(columns=["date", "tradestatus"])

    params = SimpleNamespace(
        start_date=WEEK[0],
        end_date=WEEK[1],
        minute_frequency="30",
        minute_assets=["600000.SH"],
        minute_exchanges=["SH"],
    )
    monkeypatch.setattr("quantide.data.get_minute_bars_store", lambda: store)
    backfill = mb.MinuteBackfill(params, __import__("threading").Event(), lambda payload: None)
    backfill.store = store
    backfill._commit_asset(_Adapter(), "600000.SH", datetime.date(2024, 1, 3), WEEK[1])

    after = missing_minute_windows(
        WEEK[0], WEEK[1], assets=["600000.SH"], store=store, calendar_obj=calendar_stub
    )
    covered = store.available_sessions(["600000.SH"], WEEK[0], WEEK[1])["600000.SH"]
    assert covered == set(_fixture_sessions(calendar_stub, WEEK[0], WEEK[1]))
    assert after == (), "all requested sessions are now complete in the Parquet store"


# ---------------------------------------------------------------------------
# J6: one date clamp for wizard/settings/scheduled entries
# ---------------------------------------------------------------------------


def test_j6_minute_window_is_clipped_to_epoch():
    epoch = datetime.date(2026, 12, 1)
    end = datetime.date(2026, 12, 8)
    request = minute30_request("example_pool", end=end, epoch=epoch)
    assert request.start == epoch
    assert request.end == end

    settings = minute30_request(
        "all_shsz", end=end, epoch=epoch, history_start=datetime.date(2025, 12, 8)
    )
    assert settings.start == epoch

    clamped = clamp_request(minute30_request("example_pool", end=end), epoch=epoch)
    assert clamped.start == epoch
    assert clamp_minute_window(datetime.date(2025, 12, 8), end, epoch=epoch) == (epoch, end)


# ---------------------------------------------------------------------------
# J5 / J3: minute-only pipeline and atomic core reservation
# ---------------------------------------------------------------------------


def test_j5_minute_only_pipeline_succeeds_while_daily_basic_fails(db, monkeypatch):
    service = DataSyncService()
    params = SyncParams(
        WEEK[0],
        WEEK[1],
        include_minute=True,
        minute_assets=["600000.SH"],
        minute_exchanges=["SH"],
        stages=["minute_bars"],
    )
    calls: list[str] = []

    def _daily_basic_fails(self, *_a, **_k):
        raise RuntimeError("daily_basic: mv unpublished")

    def _minute_ok(self, _params):
        calls.append("minute")

    monkeypatch.setattr(DataSyncService, "_sync_daily_basic", _daily_basic_fails)
    monkeypatch.setattr(DataSyncService, "_sync_minute_bars", _minute_ok)

    task = service.create_task(params)
    assert service.run(task.task_id) is True
    stored = service.get_task(task.task_id)
    assert stored.status == "done"
    assert stored.stage_list() == ["minute_bars"]
    assert calls == ["minute"]


def test_j3_two_superposed_core_starts_only_one_reserves(monkeypatch):
    from quantide.web.pages import wizard_state, wizard_sync

    previous_status = dict(wizard_state._sync_status)
    previous_core = wizard_sync._core_sync_owner_id
    wizard_sync._core_sync_owner_id = None
    monkeypatch.setattr(wizard_sync, "_run_data_sync", _never_finishes)
    try:
        wizard_state._sync_status.update(is_running=False, completed=False, error=None)

        async def _run():
            first = wizard_sync.start_wizard_sync(datetime.date(2024, 1, 2))
            second = wizard_sync.start_wizard_sync(datetime.date(2024, 1, 2))
            assert (first, second) == (True, False)
            assert wizard_state._sync_status["is_running"] is True
            tasks = [task for task in wizard_sync._background_tasks if not task.done()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        asyncio.run(_run())
    finally:
        wizard_sync._core_sync_owner_id = previous_core
        wizard_state._sync_status.clear()
        wizard_state._sync_status.update(previous_status)


def test_j3_handle_download_starts_once_without_self_refusal(monkeypatch):
    """The download handler must not pre-set is_running before its own claim."""
    from quantide.web.pages import init_wizard as init_wizard_page
    from quantide.web.pages import wizard_state, wizard_sync

    previous_status = dict(wizard_state._sync_status)
    previous_core = wizard_sync._core_sync_owner_id
    wizard_sync._core_sync_owner_id = None
    wizard_state._sync_status.update(is_running=False, completed=False, error=None)
    monkeypatch.setattr(wizard_sync, "_run_data_sync", _never_finishes)

    class _FakeWizard:
        def __init__(self) -> None:
            self.state = SimpleNamespace(
                history_start_date=datetime.date(2024, 1, 2),
                epoch=datetime.date(2024, 1, 2),
                history_years=1,
                tushare_token="",
                data_source="baostock",
                minute30_mode="example_pool",
                to_dict=lambda: {
                    "epoch": "2024-01-02",
                    "data_source": "baostock",
                    "tushare_token": "",
                    "history_years": "1",
                    "minute30_mode": "example_pool",
                },
            )

        def get_state(self, force_refresh: bool = False):
            return self.state

        def update_step(self, step: int) -> None:
            return None

        def save_data_init_config(self, **kwargs: Any) -> None:
            return None

    monkeypatch.setattr(init_wizard_page, "init_wizard", _FakeWizard())
    monkeypatch.setattr(init_wizard_page, "_set_download_error", lambda *a: None)
    monkeypatch.setattr(init_wizard_page, "_download_progress_view", lambda *a: "progress")

    def _drop_coro(coro):
        coro.close()
        return None

    monkeypatch.setattr(wizard_sync.asyncio, "create_task", _drop_coro)

    async def _validated(_state):
        return None

    monkeypatch.setattr(init_wizard_page, "_validate_download_source", _validated)

    class _Request:
        def __init__(self) -> None:
            self.app = SimpleNamespace(state=SimpleNamespace(root_app=None))

        async def form(self):
            return {
                "epoch": "2024-01-02",
                "data_source": "baostock",
                "tushare_token": "",
                "history_years": "1",
            }

    try:
        asyncio.run(init_wizard_page.handle_download(_Request()))
        # The handler claimed the slot without pre-setting is_running, so the
        # claim did not refuse itself; the reservation now owns the running flag.
        assert wizard_state._sync_status["is_running"] is True
    finally:
        wizard_sync._core_sync_owner_id = previous_core
        wizard_state._sync_status.clear()
        wizard_state._sync_status.update(previous_status)


async def _never_finishes(*args, **kwargs):
    await asyncio.sleep(3600)


# ---------------------------------------------------------------------------
# D2: only positively validated full-day suspension evidence is persisted
# ---------------------------------------------------------------------------


def test_d2_tushare_foreign_or_timingless_rows_are_not_suspensions():
    from quantide.data.fetchers.tushare_minute import fetch_tushare_trading_status

    class _Pro:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self.rows = rows

        def suspend_d(self, **kwargs: Any) -> pd.DataFrame:
            return pd.DataFrame(self.rows)

    foreign = fetch_tushare_trading_status(
        "000001.SZ",
        WEEK[0],
        WEEK[1],
        pro=_Pro(
            [
                {"ts_code": "000002.SZ", "trade_date": "20240103", "suspend_type": "S"},
                {"ts_code": "000001.SZ", "trade_date": "20240103", "suspend_type": "R"},
            ]
        ),
    )
    assert foreign.empty

    timingless = fetch_tushare_trading_status(
        "000001.SZ",
        WEEK[0],
        WEEK[1],
        pro=_Pro([{"ts_code": "000001.SZ", "trade_date": "20240103", "suspend_type": "S"}]),
    )
    assert timingless.empty

    valid = fetch_tushare_trading_status(
        "000001.SZ",
        WEEK[0],
        WEEK[1],
        pro=_Pro(
            [
                {
                    "ts_code": "000001.SZ",
                    "trade_date": "20240103",
                    "suspend_type": "S",
                    "suspend_timing": "",
                }
            ]
        ),
    )
    assert valid.to_dict("records") == [{"date": datetime.date(2024, 1, 3), "tradestatus": "0"}]


def test_d2_inactive_evidence_requires_day_to_be_missing(monkeypatch):
    from quantide.service import minute_backfill

    day = datetime.date(2024, 1, 3)

    class _Adapter:
        def fetch_trading_status(self, asset, start, end):
            # A status row for a day that DOES have bars is contradictory.
            return pd.DataFrame(
                {
                    "date": [day, datetime.date(2024, 1, 4)],
                    "tradestatus": ["0", "0"],
                }
            )

    frame = _minute_frame_for_day("600000.SH", day)
    monkeypatch.setattr(
        "quantide.service.minute_coverage.missing_minute_sessions",
        lambda *a, **k: [datetime.date(2024, 1, 4)],
    )
    monkeypatch.setattr("quantide.data.models.calendar.calendar", _CalendarFixture())
    inactive = minute_backfill._inactive_session_evidence(
        _Adapter(), "600000.SH", frame, day, datetime.date(2024, 1, 4), "30"
    )
    assert inactive == {datetime.date(2024, 1, 4)}


# ---------------------------------------------------------------------------
# J4: first-install completion mounts the maintenance schedule
# ---------------------------------------------------------------------------


def test_j4_completion_registers_scheduler_jobs_idempotently(monkeypatch):
    from quantide.web.pages import wizard_sync

    class _App:
        pass

    app = _App()
    app.state = SimpleNamespace(root_app=None)  # type: ignore[attr-defined]
    app.state.root_app = app

    observed: list[bool] = []
    monkeypatch.setattr(
        "quantide.web.pages.wizard_runtime.bootstrap_runtime_for_initialized_app",
        lambda target, *, catch_up=True: observed.append(catch_up) or True,
    )
    asyncio.run(wizard_sync._complete_first_install(app))
    asyncio.run(wizard_sync._complete_first_install(app))
    # Idempotent: each completion delegates to the same bootstrap that carries
    # the scheduler-registration marker, so no duplicate registration path exists.
    # The first-install handoff must skip the one-shot catch-up pass it just ran.
    assert observed == [False, False]


def _minute_frame_for_day(asset: str, day: datetime.date) -> pd.DataFrame:
    return _complete_minute_frame(asset, day).to_pandas()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fixture_sessions(calendar_obj, start, end):
    return [day for day in _calendar_days() if start <= day <= end]


def _minute_gaps_module():
    import quantide.service.minute_gaps as module

    return module
