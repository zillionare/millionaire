import datetime as dt

import pandas as pd
import polars as pl

from quantide.data.models.daily_bars import _invalid_adjustment_rows
from quantide.data.models.daily_bars import DailyBars
from quantide.config.paths import set_app_config_dir_override
from quantide.service.data_gaps import DataGapRecord, DataGapStore


def test_invalid_adjustment_rows_isolates_only_bad_asset_dates() -> None:
    frame = pd.DataFrame(
        {
            "date": [dt.date(2025, 2, 5), dt.date(2025, 2, 5), dt.date(2025, 2, 6)],
            "asset": ["000001.SZ", "300114.SZ", "300114.SZ"],
            "adjust": [1.0, None, 0.0],
        }
    )

    bad = _invalid_adjustment_rows(frame)

    assert list(bad.itertuples(index=False, name=None)) == [
        (dt.date(2025, 2, 5), "300114.SZ"),
        (dt.date(2025, 2, 6), "300114.SZ"),
    ]


def test_daily_fetch_keeps_valid_date_when_another_date_is_all_invalid(tmp_path) -> None:
    class _Fetcher:
        def fetch_bars_ext(self, dates, phase_callback=None):
            return (
                pd.DataFrame(
                    {
                        "date": [dt.date(2025, 2, 5), dt.date(2025, 2, 6)],
                        "asset": ["000001.SZ", "300114.SZ"],
                        "adjust": [1.0, None],
                    }
                ),
                [["adj_factor", "daily", "missing"]],
            )

    previous = set_app_config_dir_override(tmp_path)
    try:
        bars = DailyBars()
        bars._data_fetcher = _Fetcher()
        frame, errors = bars._fetch_bars_ext(
            [dt.date(2025, 2, 5), dt.date(2025, 2, 6)]
        )
    finally:
        set_app_config_dir_override(previous)

    assert errors == []
    assert frame["date"].tolist() == [dt.date(2025, 2, 5)]


def test_data_gap_store_keeps_asset_gaps_separate(tmp_path) -> None:
    store = DataGapStore(tmp_path / "gaps.json")
    start = dt.date(2025, 2, 5)
    store.record(DataGapRecord("daily_bars", start, start, "missing_adj_factor", asset="300114.SZ"))
    store.record(DataGapRecord("daily_bars", start, start, "missing_adj_factor", asset="000001.SZ"))

    store.resolve("daily_bars", start, start, asset="300114.SZ")

    active = store.active()
    assert len(active) == 1
    assert active[0].asset == "000001.SZ"


def test_manual_retry_releases_gap_cooldown(tmp_path) -> None:
    store = DataGapStore(tmp_path / "gaps.json")
    day = dt.date(2025, 2, 5)
    store.record(
        DataGapRecord(
            "daily_bars",
            day,
            day,
            "missing_adj_factor",
            asset="300114.SZ",
            retryable=True,
            retry_after=dt.datetime.now() + dt.timedelta(hours=1),
        )
    )

    store.release_cooldown()

    assert store.active()[0].retry_after is None


def test_covered_daily_universe_filters_unresolved_asset_gap(tmp_path, monkeypatch) -> None:
    from quantide.service import local_market_rules

    store = DataGapStore(tmp_path / "gaps.json")
    day = dt.date(2025, 2, 5)
    store.record(DataGapRecord("daily_bars", day, day, "missing_adj_factor", asset="300114.SZ"))
    monkeypatch.setattr("quantide.service.data_gaps.DataGapStore", lambda: store)
    frame = pl.DataFrame(
        {
            "date": [day, day],
            "asset": ["000001.SZ", "300114.SZ"],
            "open": [10.0, 10.0],
            "high": [11.0, 11.0],
            "low": [9.0, 9.0],
            "close": [10.5, 10.5],
            "volume": [100.0, 100.0],
            "amount": [1000.0, 1000.0],
            "adjust": [1.0, 1.0],
            "up_limit": [12.0, 12.0],
            "down_limit": [8.0, 8.0],
        }
    )

    result = local_market_rules.covered_daily_universe(
        frame,
        (day,),
        (
            "date",
            "asset",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "amount",
            "adjust",
            "up_limit",
            "down_limit",
        ),
        security_list=None,
    )

    assert result == ("000001.SZ",)
