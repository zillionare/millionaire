"""Tushare historical feed regressions: no network, no guessed factors."""

import datetime as dt
from types import SimpleNamespace

import pandas as pd
import pytest

from quantide.data.fetchers import tushare as ts
from quantide.data.fetchers.tushare_history import canonical_history, check_adjustments


def test_history_combines_aliases_before_join_without_losing_old_limits(monkeypatch):
    def feed(codes, **columns):
        def fetch(trade_date, fields):
            return pd.DataFrame(dict(trade_date=trade_date, ts_code=codes, **columns))

        return fetch

    codes = ["000022.SZ", "001872.SZ", "000043.SZ", "001914.SZ", "300114.SZ"]
    pro = SimpleNamespace(
        daily=feed(codes, open=20.0, high=21.0, low=19.0, close=20.0, vol=235, amount=470.0),
        daily_basic=feed(codes, total_mv=2200.0, circ_mv=1200.0),
        adj_factor=feed(codes[1:2] + codes[3:], adj_factor=[2.9783, 2.3265, 1.0]),
        stk_limit=feed(codes[:3], up_limit=[22.0, 22.0, 22.41], down_limit=[18.0, 18.0, 18.33]),
        stock_st=feed(["000043.SZ"], name="test"),
    )
    monkeypatch.setattr(ts, "_ensure_tushare_token", lambda: "fixture")
    monkeypatch.setattr(ts.ts, "pro_api", lambda **kw: pro)
    monkeypatch.setattr(ts, "call_with_rate_limit_retry", lambda fn, **kw: fn())
    days = [dt.date(2008, 3, 3), dt.date(2016, 7, 13)]
    bars, errors = ts.fetch_bars_ext(iter(days))
    assert not errors
    assert len(bars) == 6 and not bars.duplicated(["date", "asset"]).any()
    row = bars[bars.asset == "001914.SZ"]
    assert row.is_st.tolist() == [False, True]
    assert row.up_limit.tolist() == [22.41] * 2 and row.down_limit.tolist() == [18.33] * 2
    assert row.adjust.tolist() == [2.3265] * 2
    assert list(bars[bars.asset == "300114.SZ"].adjust) == [1.0] * 2
    basic, errors = ts.fetch_daily_basic(days)
    assert not errors and len(basic) == 6
    assert set(basic.asset) == {"001872.SZ", "001914.SZ", "300114.SZ"}


@pytest.mark.parametrize(
    "endpoint,column",
    [
        ("daily", "amount"),
        ("daily_basic", "circ_mv"),
        ("stk_limit", "up_limit"),
        ("adj_factor", "adjust"),
    ],
)
def test_conflicting_alias_drops_entire_failed_date_only(endpoint, column):
    days = [dt.date(2008, 3, i) for i in [3, 3, 3, 4]]
    data = pd.DataFrame(
        {
            "date": days,
            "asset": ["000043.SZ", "001914.SZ", "000001.SZ", "000043.SZ"],
            column: [10.0, 11.0, 12.0, 13.0],
        }
    )
    errors = []
    result = canonical_history(data, endpoint, errors)
    assert result.asset.tolist() == ["001914.SZ"] and result.date.tolist() == days[-1:]
    assert errors == [[endpoint, days[0], "历史代码数据冲突：000043.SZ/001914.SZ"]]
    assert data.asset.iloc[-1] == "000043.SZ"


def test_never_maps_unknown_codes_or_reuses_after_code_change():
    frame = pd.DataFrame(
        {
            "asset": ["000043.SZ", "000022.SZ", "300114.SZ"],
            "date": pd.to_datetime(["2019-12-16", "2018-12-26", "2008-03-03"]),
        }
    )
    pd.testing.assert_frame_equal(canonical_history(frame, "daily", []), frame)


def test_unresolved_factor_error_is_bounded_and_keeps_real_one():
    values = pd.Series([1.0, None, float("inf"), 0.0, -1.0, float("-inf"), pd.NA], dtype="Float64")
    bars = pd.DataFrame(
        {
            "asset": [f"{i:06}.SZ" for i in range(len(values))],
            "date": dt.date(2008, 3, 3),
            "adjust": values,
        }
    )
    errors = []
    check_adjustments(bars, errors)
    assert errors[0][0] == "adj_factor" and "共 6 条" in errors[0][-1]
    assert "000001.SZ@2008-03-03" in errors[0][-1] and "000006.SZ" not in errors[0][-1]
    assert "000000.SZ" not in errors[0][-1] and pd.isna(bars.adjust.iloc[1])
