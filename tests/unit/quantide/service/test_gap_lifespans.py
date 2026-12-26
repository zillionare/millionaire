"""Only gaps within a known trading lifetime affect daily selection and retries."""

import datetime as dt

import polars as pl

from quantide.data.models.stocks import stock_list
from quantide.service import data_gaps, maintenance
from quantide.service.data_gaps import DataGapRecord, DataGapStore
from quantide.service.local_market_rules import covered_daily_universe

BEFORE = dt.date(2024, 1, 2)
LISTED = dt.date(2024, 1, 3)
LATER = dt.date(2024, 1, 4)
ASSET = "920110.BJ"


def _gap(asset, day):
    return DataGapRecord("daily_bars", day, day, "missing_adj_factor", asset=asset, retryable=True)


def _stocks():
    return pl.DataFrame({"asset": [ASSET], "list_date": [LISTED]})


def test_prelisting_gap_does_not_exclude_valid_listed_sessions(tmp_path, monkeypatch):
    store = DataGapStore(tmp_path / "gaps.json")
    monkeypatch.setattr(data_gaps, "DataGapStore", lambda: store)
    store.record(_gap(ASSET, BEFORE))
    bars = pl.DataFrame(
        {
            "asset": [ASSET],
            "date": [LISTED],
            "open": [10.0],
            "high": [10.0],
            "low": [10.0],
            "close": [10.0],
            "adjust": [1.0],
            "volume": [100.0],
            "amount": [1000.0],
            "up_limit": [11.0],
            "down_limit": [9.0],
        }
    )

    def universe():
        return covered_daily_universe(
            bars, (BEFORE, LISTED), tuple(bars.columns), security_list=_stocks()
        )

    assert universe() == (ASSET,)
    store.record(_gap(ASSET, LISTED))
    assert universe() == ()
    assert len(store.active()) == 2


def test_retries_skip_proven_prelisting_gaps_and_rotate_unresolved_dates(tmp_path, monkeypatch):
    store = DataGapStore(tmp_path / "gaps.json")
    monkeypatch.setattr(stock_list, "_data", _stocks())

    def scheduled():
        return [w.start for w in maintenance._asset_gap_windows(store, BEFORE, LATER)]

    store.record(_gap(ASSET, BEFORE))
    assert scheduled() == []
    store.record(_gap("300114.SZ", BEFORE))
    assert scheduled() == [BEFORE]
    store.record(_gap("300114.SZ", LATER))
    assert scheduled() == [LATER]
    store.record(_gap("300114.SZ", LATER))
    assert scheduled() == [BEFORE]


def test_bulk_alert_preserves_close_notice_and_explains_prelisting_rows(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from quantide.service import strategy_runtime

    manager = strategy_runtime.StrategyRuntimeManager()
    monkeypatch.setattr(manager, "_save_specs", lambda: None)
    monkeypatch.setattr(strategy_runtime, "strategy_runtime_manager", manager)
    monkeypatch.setattr(stock_list, "_data", _stocks())
    manager.record_system_event(title="收盘校正", message="差额", target_id="close", blocked=False)
    store = DataGapStore(tmp_path / "gaps.json")
    rows = [SimpleNamespace(asset=ASSET, date=BEFORE - dt.timedelta(days=i)) for i in range(120)]
    rows.append(SimpleNamespace(asset="300114.SZ", date=BEFORE))
    data_gaps.record_adjustment_gaps(rows, source="test", store=store)
    summary, close = manager.list_risk_events()
    assert close["target_id"] == "close"
    assert summary["blocked"] and "300114.SZ" in summary["message"]
    assert "120 条记录在上市交易期外" in summary["message"]
    assert len(store.active()) == 121
    data_gaps.resolve_adjustment_gaps([(BEFORE, "300114.SZ")], store=store)
    summary, close = manager.list_risk_events()
    assert not summary["blocked"]
    assert "120 条记录在上市交易期外" in summary["message"]
    assert len(store.active()) == 120
