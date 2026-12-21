import datetime as dt

import polars as pl


def test_covered_daily_universe_excludes_asset_with_active_adjustment_gap(monkeypatch, tmp_path):
    from quantide.service import data_gaps
    from quantide.service.data_gaps import DataGapRecord, DataGapStore
    from quantide.service.local_market_rules import covered_daily_universe

    store = DataGapStore(tmp_path / "data-gaps.json")
    store.record(
        DataGapRecord(
            dataset="daily_bars",
            start=dt.date(2025, 2, 5),
            end=dt.date(2025, 2, 5),
            asset="000001.SZ",
            reason_code="missing_adj_factor",
            retryable=True,
        )
    )
    monkeypatch.setattr(data_gaps, "DataGapStore", lambda: store)

    day = dt.date(2025, 2, 5)
    frame = pl.DataFrame(
        {
            "date": [day, day],
            "asset": ["000001.SZ", "600000.SH"],
            "open": [10.0, 10.0],
            "high": [11.0, 11.0],
            "low": [9.0, 9.0],
            "close": [10.5, 10.5],
            "volume": [100.0, 100.0],
            "amount": [1000.0, 1000.0],
            "adjust": [1.0, 1.0],
            "is_st": [False, False],
            "up_limit": [12.0, 12.0],
            "down_limit": [8.0, 8.0],
        }
    ).with_columns(pl.col("date").cast(pl.Date))

    selected = covered_daily_universe(
        frame,
        (day,),
        tuple(frame.columns),
        security_list=None,
    )

    assert selected == ("600000.SH",)
