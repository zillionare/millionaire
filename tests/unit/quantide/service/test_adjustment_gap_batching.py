from __future__ import annotations

import datetime as dt
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd

from quantide.service.data_gaps import (
    ADJUSTMENT_GAP_EVENT_TARGET,
    DataGapRecord,
    DataGapStore,
    record_adjustment_gaps,
    resolve_adjustment_gaps,
)
from quantide.service.data_sync import DataSyncService
from quantide.service.runtime_risk import RuntimeRiskControls
from quantide.service.runtime_state import RuntimeStatePersistence


class _CountingGapStore(DataGapStore):
    """DataGapStore subclass that counts file loads and saves."""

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


class _RuntimeEventHost(RuntimeRiskControls, RuntimeStatePersistence):
    """Minimal runtime host exercising real risk-event persistence and cleanup."""

    def __init__(self, state_file: Path) -> None:
        self._lock = threading.RLock()
        self._state_path = state_file
        self._runtime_specs: dict[str, dict[str, Any]] = {}
        self._blocked_accounts: dict[str, dict[str, Any]] = {}
        self._blocked_strategies: dict[str, dict[str, Any]] = {}
        self._risk_events: list[dict[str, Any]] = []

    def _state_file(self) -> Path:
        return self._state_path


class _FakeDailyBars:
    def __init__(self) -> None:
        self.appended: list[pd.DataFrame] = []

    def get(self, *args: Any, **kwargs: Any) -> Any:
        return None

    def append_data(self, frame: pd.DataFrame) -> None:
        self.appended.append(frame.copy())


def test_record_adjustment_gaps_batches_io_and_preserves_details(
    tmp_path: Path, monkeypatch: Any
) -> None:
    host = _RuntimeEventHost(tmp_path / "runtime-state.json")
    monkeypatch.setattr("quantide.service.strategy_runtime.strategy_runtime_manager", host)

    store = _CountingGapStore(tmp_path / "gaps.json")
    day1 = dt.date(2025, 2, 5)
    day2 = dt.date(2025, 2, 6)
    cooldown = dt.datetime(2025, 2, 7, 12, 0, 0)
    resolved_time = dt.datetime(2025, 2, 6, 9, 0, 0)

    store.record_many(
        [
            DataGapRecord(
                dataset="daily_bars",
                start=day1,
                end=day1,
                reason_code="missing_adj_factor",
                asset="300114.SZ",
                source="tushare",
                retryable=True,
                attempts=2,
            ),
            DataGapRecord(
                dataset="daily_bars",
                start=day1,
                end=day1,
                reason_code="missing_adj_factor",
                asset="000001.SZ",
                source="tushare",
                retryable=True,
                attempts=1,
                resolved_at=resolved_time,
            ),
            DataGapRecord(
                dataset="daily_basic",
                start=day1,
                end=day2,
                reason_code="quota_exceeded",
                source="tushare",
                retryable=True,
                attempts=3,
                retry_after=cooldown,
            ),
        ]
    )
    store.reset_counts()

    # Empty batch must do zero I/O.
    assert record_adjustment_gaps([], source="tushare", store=store) == []
    assert store.load_count == 0
    assert store.save_count == 0

    rows = [
        SimpleNamespace(date=day1, asset="300114.SZ"),
        SimpleNamespace(date=day1, asset="300114.SZ"),  # duplicate within same batch
        SimpleNamespace(date=day1, asset="000001.SZ"),
        SimpleNamespace(date=day2, asset="000002.SZ"),
        SimpleNamespace(date=pd.Timestamp("2025-02-06"), asset="600519.SH"),
    ]
    saved = record_adjustment_gaps(rows, source="tushare", store=store)

    assert len(saved) == 4
    assert store.load_count == 1
    assert store.save_count == 1

    persisted = {(r.dataset, r.start, r.end, r.asset): r for r in DataGapStore(store.path).active()}
    assert persisted[("daily_bars", day1, day1, "300114.SZ")].attempts == 3
    assert persisted[("daily_bars", day1, day1, "000001.SZ")].attempts == 2
    assert persisted[("daily_bars", day1, day1, "000001.SZ")].resolved_at is None
    assert persisted[("daily_bars", day2, day2, "000002.SZ")].attempts == 1
    assert persisted[("daily_bars", day2, day2, "600519.SH")].attempts == 1
    assert persisted[("daily_basic", day1, day2, "")].attempts == 3
    assert persisted[("daily_basic", day1, day2, "")].retry_after == cooldown


def test_data_gap_store_keeps_resolved_and_retry_after_fields(tmp_path: Path) -> None:
    store = DataGapStore(tmp_path / "gaps.json")
    day = dt.date(2025, 2, 5)
    retry_after = dt.datetime.now() + dt.timedelta(hours=2)

    store.record_many(
        [
            DataGapRecord(
                dataset="daily_bars",
                start=day,
                end=day,
                reason_code="missing_adj_factor",
                asset="300114.SZ",
                source="tushare",
                retryable=True,
                retry_after=retry_after,
            ),
            DataGapRecord(
                dataset="daily_bars",
                start=day,
                end=day,
                reason_code="missing_adj_factor",
                asset="000001.SZ",
                source="tushare",
                retryable=True,
                retry_after=retry_after,
            ),
        ]
    )

    resolved = store.resolve_many(
        "daily_bars",
        [(day, "300114.SZ")],
        reason_code="missing_adj_factor",
    )
    assert len(resolved) == 1
    assert resolved[0].asset == "300114.SZ"
    assert resolved[0].resolved_at is not None
    assert resolved[0].retry_after == retry_after

    all_records = {r.asset: r for r in store._load()}
    assert set(all_records) == {"300114.SZ", "000001.SZ"}
    assert all_records["300114.SZ"].attempts == 1
    assert all_records["300114.SZ"].resolved_at is not None
    assert all_records["300114.SZ"].retry_after == retry_after
    assert all_records["000001.SZ"].resolved_at is None
    assert all_records["000001.SZ"].retry_after == retry_after


def test_data_gap_store_shares_lock_across_instances(tmp_path: Path) -> None:
    path = tmp_path / "shared-gaps.json"
    store_a = DataGapStore(path)
    store_b = DataGapStore(str(path))
    assert store_a._lock is store_b._lock

    day = dt.date(2025, 2, 5)
    barrier = threading.Barrier(4)
    errors: list[BaseException] = []

    def _worker(worker_id: int) -> None:
        try:
            barrier.wait()
            for index in range(15):
                DataGapStore(path).record(
                    DataGapRecord(
                        dataset="daily_bars",
                        start=day,
                        end=day,
                        reason_code="missing_adj_factor",
                        asset=f"{worker_id:02d}{index:04d}.SZ",
                        source="tushare",
                        retryable=True,
                    )
                )
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(idx,)) for idx in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    active = DataGapStore(path).active()
    assert len(active) == 60


def test_refetch_daily_dates_resolves_only_batch_and_leaves_others_untouched(
    tmp_path: Path, monkeypatch: Any
) -> None:
    host = _RuntimeEventHost(tmp_path / "runtime-state.json")
    store = _CountingGapStore(tmp_path / "gaps.json")
    day1 = dt.date(2025, 2, 5)
    day2 = dt.date(2025, 2, 6)

    store.record_many(
        [
            DataGapRecord(
                "daily_bars", day1, day1, "missing_adj_factor", asset="000001.SZ", retryable=True
            ),
            DataGapRecord(
                "daily_bars", day1, day1, "missing_adj_factor", asset="000002.SZ", retryable=True
            ),
            DataGapRecord(
                "daily_bars", day1, day1, "missing_adj_factor", asset="300114.SZ", retryable=True
            ),
            DataGapRecord(
                "daily_bars", day2, day2, "missing_adj_factor", asset="000001.SZ", retryable=True
            ),
            DataGapRecord(
                "daily_bars", day1, day1, "missing_limits", asset="600000.SH", retryable=True
            ),
            DataGapRecord("daily_bars", day1, day1, "missing_limits", asset="", retryable=True),
            DataGapRecord("daily_basic", day1, day1, "quota_exceeded", asset="", retryable=True),
        ]
    )
    store.reset_counts()

    class _Fetcher:
        def fetch_bars_ext(self, dates: list[dt.date]) -> tuple[pd.DataFrame, list[Any]]:
            # Returns day1 repaired rows plus an extra day2 row outside requested `refetch`.
            return (
                pd.DataFrame(
                    {
                        "date": [day1, day1, day1, day2],
                        "asset": ["000001.SZ", "000002.SZ", "600000.SH", "000001.SZ"],
                        "close": [10.0, 20.0, 30.0, 10.5],
                        "adjust": [1.0, 1.0, 1.0, 1.0],
                        "up_limit": [11.0, 22.0, 33.0, 11.5],
                        "down_limit": [9.0, 18.0, 27.0, 9.5],
                    }
                ),
                [],
            )

    monkeypatch.setattr("quantide.service.strategy_runtime.strategy_runtime_manager", host)
    monkeypatch.setattr("quantide.service.data_gaps.DataGapStore", lambda: store)
    monkeypatch.setattr("quantide.data.fetchers.registry.get_data_fetcher", lambda: _Fetcher())
    monkeypatch.setattr("quantide.config.settings.get_data_source", lambda: "tushare")
    monkeypatch.setattr(
        "quantide.data.coverage.require_date_coverage",
        lambda frame, dates, dataset: None,
    )

    fake_bars = _FakeDailyBars()
    DataSyncService._refetch_daily_dates(fake_bars, [day1])

    assert len(fake_bars.appended) == 1
    assert store.load_count == 1
    assert store.save_count == 1

    active_keys = {
        (r.dataset, r.start, r.end, r.asset, r.reason_code)
        for r in DataGapStore(store.path).active()
    }
    assert active_keys == {
        ("daily_bars", day1, day1, "300114.SZ", "missing_adj_factor"),
        ("daily_bars", day2, day2, "000001.SZ", "missing_adj_factor"),
        ("daily_bars", day1, day1, "600000.SH", "missing_limits"),
        ("daily_bars", day1, day1, "", "missing_limits"),
        ("daily_basic", day1, day1, "", "quota_exceeded"),
    }

    # Summary event stays open because 2 adjustment gaps still remain.
    summary_events = [
        item
        for item in host.list_risk_events(limit=100)
        if item["target_id"] == ADJUSTMENT_GAP_EVENT_TARGET
    ]
    assert len(summary_events) == 1
    assert summary_events[0]["blocked"] is True
    assert "2 条" in summary_events[0]["message"]
    assert summary_events[0]["action_href"] == "/system/jobs/retry-data-gap"


def test_summary_event_replaces_same_target_cleans_legacy_and_closes_on_last(
    tmp_path: Path, monkeypatch: Any
) -> None:
    host = _RuntimeEventHost(tmp_path / "runtime-state.json")
    monkeypatch.setattr("quantide.service.strategy_runtime.strategy_runtime_manager", host)

    # Seed legacy per-asset adjustment events plus unrelated events that must survive.
    host._risk_events = [
        {
            "event_id": "leg00001",
            "scope": "system",
            "target_id": "data:gap:daily_bars:2025-02-05:2025-02-05:300114.SZ",
            "title": "历史数据缺口待处理",
            "message": "daily_bars[300114.SZ] 2025-02-05~2025-02-05 无法从 tushare 补齐：missing_adj_factor",
            "severity": "warning",
            "blocked": True,
            "action_href": "/system/jobs/retry-data-gap",
            "created_at": "2025-02-05T16:00:00",
        },
        {
            "event_id": "leg00002",
            "scope": "system",
            "target_id": "data:gap:daily_bars:2025-02-05:2025-02-05:000001.SZ",
            "title": "历史数据缺口已补齐",
            "message": "daily_bars 2025-02-05~2025-02-05 已补齐。",
            "severity": "info",
            "blocked": False,
            "created_at": "2025-02-05T16:01:00",
        },
        {
            "event_id": "keep0001",
            "scope": "system",
            "target_id": "close_reconcile",
            "title": "收盘校正完成",
            "message": "今日收盘校正正常。",
            "severity": "info",
            "blocked": False,
            "created_at": "2025-02-05T15:35:00",
        },
        {
            "event_id": "keep0002",
            "scope": "system",
            "target_id": "data:gap:daily_basic:2025-02-05:2025-02-05",
            "title": "历史数据缺口待处理",
            "message": "daily_basic 2025-02-05~2025-02-05 无法从 tushare 补齐：quota_exceeded",
            "severity": "warning",
            "blocked": True,
            "action_href": "/system/jobs/retry-data-gap",
            "created_at": "2025-02-05T15:30:00",
        },
        {
            "event_id": "keep0003",
            "scope": "system",
            "target_id": "data:gap:daily_bars:2025-02-05:2025-02-05:600000.SH",
            "title": "历史数据缺口待处理",
            "message": "daily_bars[600000.SH] 2025-02-05~2025-02-05 无法从 tushare 补齐：missing_limits",
            "severity": "warning",
            "blocked": True,
            "action_href": "/system/jobs/retry-data-gap",
            "created_at": "2025-02-05T15:25:00",
        },
        {
            "event_id": "keep0004",
            "scope": "account",
            "target_id": "paper:acc1",
            "title": "账户已封锁",
            "message": "风控测试封锁",
            "severity": "critical",
            "blocked": True,
            "created_at": "2025-02-05T15:20:00",
        },
    ]

    store = DataGapStore(tmp_path / "gaps.json")
    days = [dt.date(2025, 2, 5), dt.date(2025, 2, 6), dt.date(2025, 2, 7), dt.date(2025, 2, 10)]
    record_adjustment_gaps(
        [
            SimpleNamespace(date=days[0], asset="000001.SZ"),
            SimpleNamespace(date=days[1], asset="000002.SZ"),
            SimpleNamespace(date=days[2], asset="300114.SZ"),
            SimpleNamespace(date=days[3], asset="600519.SH"),
        ],
        source="tushare",
        store=store,
    )

    events = host.list_risk_events(limit=100)
    ids = {item["event_id"] for item in events}
    assert "leg00001" not in ids
    assert "leg00002" in ids  # Recovery text alone cannot identify the original gap reason.
    assert {"keep0001", "keep0002", "keep0003", "keep0004"} <= ids

    summaries = [item for item in events if item["target_id"] == ADJUSTMENT_GAP_EVENT_TARGET]
    assert len(summaries) == 1
    first_summary = summaries[0]
    assert first_summary["blocked"] is True
    assert first_summary["severity"] == "warning"
    assert first_summary["action_href"] == "/system/jobs/retry-data-gap"
    assert "4 条" in first_summary["message"]
    assert "000001.SZ" in first_summary["message"]
    assert "2025-02-05" in first_summary["message"]

    # Adding another gap replaces the same-target event rather than appending a second one.
    record_adjustment_gaps(
        [SimpleNamespace(date=days[0], asset="300114.SZ")],
        source="tushare",
        store=store,
    )
    events = host.list_risk_events(limit=100)
    summaries = [item for item in events if item["target_id"] == ADJUSTMENT_GAP_EVENT_TARGET]
    assert len(summaries) == 1
    assert "5 条" in summaries[0]["message"]
    assert summaries[0]["blocked"] is True

    # Resolving part of the gaps updates the count but keeps the summary alert open.
    resolve_adjustment_gaps(
        [(days[0], "000001.SZ"), (days[1], "000002.SZ"), (days[2], "300114.SZ")],
        store=store,
    )
    events = host.list_risk_events(limit=100)
    summaries = [item for item in events if item["target_id"] == ADJUSTMENT_GAP_EVENT_TARGET]
    assert len(summaries) == 1
    assert summaries[0]["blocked"] is True
    assert summaries[0]["action_href"] == "/system/jobs/retry-data-gap"
    assert "2 条" in summaries[0]["message"]
    assert "300114.SZ" in summaries[0]["message"]
    assert "600519.SH" in summaries[0]["message"]

    # Only after the very last adjustment gap is resolved does the summary event close.
    resolve_adjustment_gaps(
        [(days[3], "600519.SH"), (days[0], "300114.SZ")],
        store=store,
    )
    events = host.list_risk_events(limit=100)
    summaries = [item for item in events if item["target_id"] == ADJUSTMENT_GAP_EVENT_TARGET]
    assert len(summaries) == 1
    assert summaries[0]["blocked"] is False
    assert summaries[0]["severity"] == "info"
    assert summaries[0].get("resolved_at")
    assert {"keep0001", "keep0002", "keep0003", "keep0004"} <= {item["event_id"] for item in events}
    # Only the 3 unrelated open events remain blocked.
    assert host.risk_summary()["open_events"] == 3
