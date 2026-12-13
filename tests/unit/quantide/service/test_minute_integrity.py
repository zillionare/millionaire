"""Offline diagnostics using the real partitioned minute reader."""

import datetime as dt
from types import SimpleNamespace

import polars as pl
import pytest

from quantide.data.stores.minute_bars import MinuteBarsStore
from quantide.service import minute_integrity as mi
from quantide.service.minute_gaps import record_suspensions
from tests.e2e.support.minute_seed import MINUTE_SLOT_TIMES, seed_minute30


DAYS = tuple(dt.date(2024, 1, day) for day in (2, 3, 4, 5))
ASSET = "600000.SH"


@pytest.fixture
def market(tmp_path, monkeypatch):
    cal = SimpleNamespace(epoch=DAYS[0], end=DAYS[-1], get_frames=lambda *_: list(DAYS))
    store = MinuteBarsStore(tmp_path / "data/bars/minute30", cal)
    monkeypatch.setattr(mi, "get_minute_bars_store", lambda: store)
    monkeypatch.setattr(mi, "market_now", lambda: dt.datetime(2024, 1, 5, 17, 30))
    monkeypatch.setattr(mi, "calendar", cal)
    monkeypatch.setattr(mi, "expected_sessions", lambda a, b: tuple(d for d in DAYS if a <= d <= b))
    monkeypatch.setattr(
        mi,
        "_asset_lifespans",
        lambda: {
            ASSET: {},
            "920000.BJ": {},
            "000001.SZ": {"list_date": DAYS[1], "delist_date": DAYS[2]},
        },
    )
    return store


def bars(day, times=MINUTE_SLOT_TIMES):
    return pl.DataFrame({"date": [dt.datetime.combine(day, t) for t in times]}).with_columns(
        asset=pl.lit(ASSET),
        open=pl.lit(10.0),
        high=pl.lit(10.0),
        low=pl.lit(10.0),
        close=pl.lit(10.0),
    )


def test_missing_slot_cannot_be_replaced_by_duplicate_or_non_standard(market, tmp_path):
    repeated = MINUTE_SLOT_TIMES[:-1] + (MINUTE_SLOT_TIMES[0],)
    bad = MINUTE_SLOT_TIMES[:-1] + (dt.time(12),)
    invalid = bars(DAYS[3]).with_columns(
        pl.when(pl.col("date").dt.hour() == 15).then(float("nan")).otherwise(10.0).alias("open")
    )
    seed_minute30(
        tmp_path, pl.concat([bars(DAYS[0]), bars(DAYS[1], repeated), bars(DAYS[2], bad), invalid])
    )
    report = mi.check_minute_integrity(DAYS[0], DAYS[-1], "example_pool", "600000.sh,600000.SH")
    assert (report.assets, report.complete, report.abnormal, report.absent) == (1, 1, 3, 0)
    assert all("15:00" in issue.reason for issue in report.examples)
    assert [issue.day for issue in report.examples] == list(reversed(DAYS[1:]))


def test_explicit_suspensions_and_listing_boundaries(market, tmp_path):
    record_suspensions(market, ASSET, DAYS[0], DAYS[1], DAYS[:2])
    seed_minute30(tmp_path, bars(DAYS[0]))
    report = mi.check_minute_integrity(DAYS[0], DAYS[-1], "all_shsz", "")
    assert (report.assets, report.suspended, report.absent, report.abnormal) == (2, 1, 4, 1)
    assert "冲突" in report.examples[-1].reason
    assert {x.day for x in report.examples if x.asset == "000001.SZ"} == set(DAYS[1:3])


def test_empty_store_and_unpublished_session_do_not_claim_completeness(market, monkeypatch):
    monkeypatch.setattr(mi, "market_now", lambda: dt.datetime(2024, 1, 5, 17, 29))
    report = mi.check_minute_integrity(DAYS[0], DAYS[-1], "example_pool", "")
    assert report.last == DAYS[-2] and report.assets == 30
    assert report.absent == 89 and not report.complete and len(report.examples) == 20
    with pytest.raises(ValueError, match="入库时间"):
        mi.check_minute_integrity(DAYS[-1], DAYS[-1], "example_pool", "")
    with pytest.raises(ValueError, match="交易日历"):
        mi.check_minute_integrity(dt.date(2023, 12, 31), DAYS[-1], "example_pool", "")
    with pytest.raises(ValueError, match="证券代码"):
        mi.check_minute_integrity(DAYS[0], DAYS[-1], "example_pool", "600000")


def test_friday_calendar_covers_weekend_not_next_monday(market, monkeypatch):
    monkeypatch.setattr(mi, "market_now", lambda: dt.datetime(2024, 1, 8, 18))
    assert mi._sessions(DAYS[0], dt.date(2024, 1, 7)) == DAYS
    with pytest.raises(ValueError, match="交易日历"):
        mi._sessions(DAYS[0], dt.date(2024, 1, 8))
