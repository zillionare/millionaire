"""Calendar prefix merging must match the built-in providers' date-index layout.

Tushare and BaoStock both return ``set_index("date")`` frames, and the calendar
Parquet file round-trips that layout through pandas metadata.  These tests build
the real provider shape, persist it, and refresh through ``Calendar.update`` with
an upstream answer that starts later than the local table but earlier than the
configured start (partial old prefix).  Missing days inside the refreshed range
must still be refused.
"""

from __future__ import annotations

import datetime
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq
import pytest

from quantide.data.models import calendar as calendar_module
from quantide.data.models.calendar import Calendar
from quantide.data.models.calendar_frames import (
    calendar_earliest_date,
    merge_preserved_calendar_prefix,
)


def _provider_frame(pairs: list[tuple[datetime.date, int]]) -> pd.DataFrame:
    """Build the Tushare/BaoStock shape: ``date`` index, ``is_open`` and ``prev`` columns."""
    index = pd.Index([day for day, _ in pairs], name="date")
    previous: list[datetime.date | None] = []
    last_open: datetime.date | None = None
    for day, is_open in pairs:
        previous.append(last_open)
        if is_open:
            last_open = day
    return pd.DataFrame(
        {"is_open": [is_open for _, is_open in pairs], "prev": previous}, index=index
    )


@pytest.fixture
def local_calendar(tmp_path: Path) -> tuple[Calendar, Path]:
    """Build a local calendar whose history starts well before the configured start."""
    local = _provider_frame(
        [
            (datetime.date(2000, 1, 3), 1),
            (datetime.date(2000, 1, 4), 0),
            (datetime.date(2000, 1, 5), 1),
            (datetime.date(2003, 1, 2), 1),
            (datetime.date(2003, 1, 3), 1),
            (datetime.date(2003, 1, 6), 1),
            (datetime.date(2005, 1, 4), 1),
        ]
    )
    path = tmp_path / "calendar.parquet"
    local.to_parquet(path)
    cal = Calendar()
    cal.load(path, fetch_missing=False)
    return cal, path


def _install_fetcher(monkeypatch: pytest.MonkeyPatch, frame: pd.DataFrame) -> list[datetime.date]:
    calls: list[datetime.date] = []

    class _Fetcher:
        def fetch_calendar(self, epoch: datetime.date) -> pd.DataFrame:
            calls.append(epoch)
            return frame

    monkeypatch.setattr(calendar_module, "get_data_fetcher", lambda: _Fetcher())
    monkeypatch.setattr(calendar_module, "_calendar_fetch_start", lambda: datetime.date(2005, 1, 1))
    return calls


def test_parquet_roundtrip_restores_provider_date_index(local_calendar, tmp_path: Path) -> None:
    """The persisted calendar file keeps the index layout the providers emit."""
    _cal, path = local_calendar
    table = pq.read_table(path)
    assert "date" in table.column_names
    restored = table.to_pandas()
    assert restored.index.name == "date"
    assert not {"date"} & set(restored.columns)
    assert calendar_earliest_date(table, None) == datetime.date(2000, 1, 3)


def test_update_preserves_older_prefix_when_upstream_starts_after_it(local_calendar, monkeypatch):
    """Upstream from 2003 (before the 2005 start but after 2000) keeps 2000 history."""
    cal, path = local_calendar
    upstream = _provider_frame(
        [
            (datetime.date(2003, 1, 2), 1),
            (datetime.date(2003, 1, 3), 1),
            (datetime.date(2003, 1, 6), 1),
            (datetime.date(2005, 1, 4), 1),
            (datetime.date(2005, 1, 5), 1),
        ]
    )
    calls = _install_fetcher(monkeypatch, upstream)

    cal.update()

    # The fetch window reaches back to the local table's first day.
    assert calls == [datetime.date(2000, 1, 3)]
    assert [day.isoformat() for day in cal.day_frames.to_pylist()] == [
        "2000-01-03",
        "2000-01-05",
        "2003-01-02",
        "2003-01-03",
        "2003-01-06",
        "2005-01-04",
        "2005-01-05",
    ]
    assert cal.end == datetime.date(2005, 1, 5)

    # The saved file still uses the provider's date-index layout and reloads.
    restored = pq.read_table(path).to_pandas()
    assert restored.index.name == "date"
    assert list(restored.columns) == ["is_open", "prev"]
    # The 2000 prefix (including its non-trading day) plus the 2003-2005 refresh.
    assert len(restored) == 8
    assert restored.index.min() == datetime.date(2000, 1, 3)
    assert restored.index.max() == datetime.date(2005, 1, 5)


def test_merge_keeps_prefix_when_upstream_starts_before_configured_start(tmp_path: Path) -> None:
    """A partial old prefix (upstream from 2003, configured 2005, local from 2000) merges."""
    existing = _provider_frame(
        [
            (datetime.date(2000, 1, 3), 1),
            (datetime.date(2003, 1, 2), 1),
            (datetime.date(2005, 1, 4), 0),
        ]
    )
    existing_path = tmp_path / "existing.parquet"
    existing.to_parquet(existing_path)
    table = pq.read_table(existing_path)

    upstream = _provider_frame(
        [
            (datetime.date(2003, 1, 2), 1),
            (datetime.date(2003, 1, 6), 1),
            (datetime.date(2005, 1, 4), 1),
        ]
    )
    merged = merge_preserved_calendar_prefix(table, upstream, datetime.date(2005, 1, 1))

    assert merged is not None
    assert "date" in merged.columns
    assert [day.isoformat() for day in merged["date"].tolist()] == [
        "2000-01-03",
        "2003-01-02",
        "2003-01-06",
        "2005-01-04",
    ]
    # Upstream wins for overlapping days (2005-01-04 is now open).
    assert merged.loc[merged["date"] == datetime.date(2005, 1, 4), "is_open"].item() == 1


def test_update_refuses_missing_in_range_day(local_calendar, monkeypatch):
    """A day dropped inside the refreshed range is still refused for index frames."""
    cal, path = local_calendar
    upstream = _provider_frame(
        [
            (datetime.date(2003, 1, 2), 1),
            (datetime.date(2003, 1, 6), 1),
            (datetime.date(2005, 1, 5), 1),
        ]
    )
    _install_fetcher(monkeypatch, upstream)
    before_days = cal.day_frames.to_pylist()
    before_bytes = path.read_bytes()

    with pytest.raises(RuntimeError, match="交易日历缺失"):
        cal.update()

    assert cal.day_frames.to_pylist() == before_days
    assert path.read_bytes() == before_bytes


def test_refused_missing_day_names_the_elapsed_gap(local_calendar, monkeypatch):
    """The refusal message reports the same days for an index-layout refresh."""
    cal, _path = local_calendar
    upstream = _provider_frame(
        [
            (datetime.date(2003, 1, 2), 1),
            (datetime.date(2003, 1, 6), 1),
            (datetime.date(2005, 1, 5), 1),
        ]
    )
    _install_fetcher(monkeypatch, upstream)

    with pytest.raises(RuntimeError) as excinfo:
        cal.update()

    message = str(excinfo.value)
    assert "2003-01-03" in message
    assert "2005-01-04" in message
