"""Market snapshot skips quietly outside trading hours and when no quote arrived."""

from __future__ import annotations

import datetime

import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.service import maintenance
from quantide.service.maintenance import SkippedJob, snapshot_market


class _Quotes:
    def __init__(self, rows):
        self._rows = rows

    def snapshot(self, limit=10000):
        return self._rows[:limit]


class _TradingCalendar:
    """Weekday calendar where 2026-12-17 (Thursday) is a trading day."""

    def is_trade_day(self, day) -> bool:
        day = day.date() if isinstance(day, datetime.datetime) else day
        return day.weekday() < 5


def _patch_clock(monkeypatch, moment: datetime.datetime) -> None:
    monkeypatch.setattr(maintenance, "market_now", lambda: moment)


def test_preopen_snapshot_skips_quietly_without_raising(monkeypatch, caplog):
    _patch_clock(monkeypatch, datetime.datetime(2026, 12, 17, 9, 5))
    monkeypatch.setattr(maintenance, "calendar", _TradingCalendar())
    monkeypatch.setattr(
        "quantide.service.quote_monitor.quote_monitor",
        _Quotes([{"symbol": "000001.SZ", "price": 10.0}]),
    )
    result = snapshot_market()
    assert isinstance(result, SkippedJob)
    assert "非交易时段" in result.message


def test_lunch_break_snapshot_skips_quietly(monkeypatch):
    _patch_clock(monkeypatch, datetime.datetime(2026, 12, 17, 12, 0))
    monkeypatch.setattr(maintenance, "calendar", _TradingCalendar())
    monkeypatch.setattr("quantide.service.quote_monitor.quote_monitor", _Quotes([{"price": 1}]))
    assert isinstance(snapshot_market(), SkippedJob)


def test_weekend_snapshot_skips_quietly(monkeypatch):
    _patch_clock(monkeypatch, datetime.datetime(2026, 12, 19, 10, 0))
    monkeypatch.setattr(maintenance, "calendar", _TradingCalendar())
    monkeypatch.setattr("quantide.service.quote_monitor.quote_monitor", _Quotes([{"price": 1}]))
    assert isinstance(snapshot_market(), SkippedJob)


def test_session_without_quotes_skips_quietly(monkeypatch):
    _patch_clock(monkeypatch, datetime.datetime(2026, 12, 17, 10, 0))
    monkeypatch.setattr(maintenance, "calendar", _TradingCalendar())
    monkeypatch.setattr("quantide.service.quote_monitor.quote_monitor", _Quotes([]))
    result = snapshot_market()
    assert isinstance(result, SkippedJob)
    assert "行情" in result.message


def test_session_with_quotes_still_writes_snapshot(monkeypatch, tmp_path):
    _patch_clock(monkeypatch, datetime.datetime(2026, 12, 17, 10, 0))
    monkeypatch.setattr(maintenance, "calendar", _TradingCalendar())
    monkeypatch.setattr(
        "quantide.service.quote_monitor.quote_monitor",
        _Quotes([{"symbol": "000001.SZ", "price": 10.0}]),
    )
    previous = set_app_config_dir_override(tmp_path)
    try:
        message = snapshot_market()
        assert "已保存 1 个标的的行情快照" in message
        written = list((tmp_path / "market-snapshots").glob("*.json"))
        assert len(written) == 1
    finally:
        set_app_config_dir_override(previous)


def test_session_write_failure_still_raises(monkeypatch, tmp_path):
    _patch_clock(monkeypatch, datetime.datetime(2026, 12, 17, 10, 0))
    monkeypatch.setattr(maintenance, "calendar", _TradingCalendar())
    monkeypatch.setattr(
        "quantide.service.quote_monitor.quote_monitor",
        _Quotes([{"symbol": "000001.SZ", "price": 10.0}]),
    )
    previous = set_app_config_dir_override(tmp_path)
    try:
        monkeypatch.setattr(
            maintenance, "write_json", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full"))
        )
        with pytest.raises(OSError, match="disk full"):
            snapshot_market()
    finally:
        set_app_config_dir_override(previous)


def test_sync_params_origin_round_trips():
    from quantide.service.data_sync import SyncParams

    params = SyncParams(
        datetime.date(2026, 1, 1),
        datetime.date(2026, 1, 31),
        stages=["minute_bars"],
        origin="minute30_one_off",
    )
    restored = SyncParams.from_dict(params.to_dict())
    assert restored.origin == "minute30_one_off"
    assert SyncParams.from_dict({"start_date": "2026-01-01", "end_date": "2026-01-02"}).origin == ""
