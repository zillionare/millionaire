"""Tests for Tushare stk_mins minute fetcher and dynamic MultiSourceDataFetcher routing."""

from __future__ import annotations

import datetime
from typing import Any

import pandas as pd

from quantide.config.paths import set_app_config_dir_override
from quantide.core.ports.data_fetcher import STANDARD_MINUTE_BAR_COLUMNS
from quantide.data.fetchers.budget import DataSourceErrorKind, SourceErrorMessage
from quantide.data.fetchers.multi import MultiSourceDataFetcher, resolve_active_stages
from quantide.data.fetchers.tushare_minute import fetch_tushare_minute_bars
from quantide.service.data_source_access import (
    check_baostock_access,
    check_tushare_access,
)


class _FakePro:
    def __init__(self, rows: list[dict[str, Any]] | None = None, error: Exception | None = None):
        self.rows = rows or []
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def stk_mins(self, **kwargs: Any) -> pd.DataFrame:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return pd.DataFrame(self.rows)


def test_tushare_stk_mins_normalizes_columns_units_and_chunks():
    pro = _FakePro(
        rows=[
            {
                "ts_code": "000001.SZ",
                "trade_time": "2024-01-02 10:00:00",
                "open": 10.0,
                "high": 10.5,
                "low": 9.9,
                "close": 10.2,
                "vol": 25000,  # shares -> 250 hands
                "amount": 255000.0,  # CNY -> 255 thousand CNY
            }
        ]
    )
    frame, errors = fetch_tushare_minute_bars(
        "000001.SZ",
        start_date=datetime.date(2023, 1, 1),
        end_date=datetime.date(2024, 6, 1),
        period="30",
        pro=pro,
    )
    assert errors == []
    assert len(pro.calls) == 2  # split across 365-day chunks
    assert all(call["freq"] == "30min" for call in pro.calls)
    assert list(frame.columns) == STANDARD_MINUTE_BAR_COLUMNS
    assert frame.iloc[0]["volume"] == 250.0
    assert frame.iloc[0]["amount"] == 255.0


def test_tushare_stk_mins_classifies_permission_denied():
    pro = _FakePro(error=RuntimeError("抱歉，您没有接口(stk_mins)访问权限"))
    frame, errors = fetch_tushare_minute_bars(
        "000001.SZ",
        start_date=datetime.date(2024, 1, 2),
        end_date=datetime.date(2024, 1, 5),
        period="30",
        pro=pro,
    )
    assert frame.empty
    assert len(errors) == 1
    assert isinstance(errors[0][2], SourceErrorMessage)
    assert errors[0][2].kind == DataSourceErrorKind.PERMISSION_DENIED


def test_resolve_active_stages_strict_tushare_daily_and_optional_baostock(monkeypatch, tmp_path):
    prev = set_app_config_dir_override(tmp_path / "cfg")
    try:
        # Case 1: no token -> baostock only, missing limit_price/daily_basic/index_*
        monkeypatch.setattr("quantide.config.settings.get_data_source", lambda: "baostock")
        monkeypatch.setattr("quantide.config.settings.get_tushare_token", lambda: "")
        stages = resolve_active_stages()
        assert stages["daily_bars"] == ["baostock"]
        assert stages["minute_bars"] == ["baostock"]
        assert stages["limit_price"] == []
        assert stages["daily_basic"] == []
        assert stages["index_bars"] == []
        assert stages["index_weights"] == []

        # Case 2: token configured, unchecked -> strict tushare daily, tushare->baostock minute
        monkeypatch.setattr("quantide.config.settings.get_data_source", lambda: "tushare")
        monkeypatch.setattr("quantide.config.settings.get_tushare_token", lambda: "tok-123")
        stages = resolve_active_stages()
        assert stages["daily_bars"] == ["tushare"]
        assert stages["limit_price"] == ["tushare"]
        assert stages["minute_bars"] == ["tushare", "baostock"]
    finally:
        set_app_config_dir_override(prev)


def test_multi_source_minute_falls_back_on_tushare_permission_denied_only():
    class _DeniedTushare:
        def fetch_minute_bars(self, *args, **kwargs):
            return (
                pd.DataFrame(columns=STANDARD_MINUTE_BAR_COLUMNS),
                [
                    [
                        "stk_mins",
                        "000001.SZ",
                        SourceErrorMessage("权限不足", DataSourceErrorKind.PERMISSION_DENIED),
                    ]
                ],
            )

    class _OkBaostock:
        def fetch_minute_bars(self, asset, *args, **kwargs):
            return (
                pd.DataFrame(
                    [
                        {
                            "date": pd.Timestamp("2024-01-02 10:00:00"),
                            "asset": asset,
                            "open": 10.0,
                            "high": 10.5,
                            "low": 9.9,
                            "close": 10.2,
                            "volume": 100.0,
                            "amount": 1020.0,
                        }
                    ]
                )[STANDARD_MINUTE_BAR_COLUMNS],
                [],
            )

    multi = MultiSourceDataFetcher(
        fetchers={"tushare": _DeniedTushare(), "baostock": _OkBaostock()},
        stages={"minute_bars": ["tushare", "baostock"]},
    )
    frame, errors = multi.fetch_minute_bars(
        "000001.SZ",
        start_date=datetime.date(2024, 1, 2),
        end_date=datetime.date(2024, 1, 3),
        period="30",
    )
    assert errors == []
    assert len(frame) == 1
    assert multi.minute_source_name() == "baostock"


def test_multi_source_minute_falls_back_when_tushare_hits_daily_trial_limit():
    class _TrialExhaustedTushare:
        def fetch_minute_bars(self, *args, **kwargs):
            return (
                pd.DataFrame(columns=STANDARD_MINUTE_BAR_COLUMNS),
                [
                    [
                        "stk_mins",
                        "000001.SZ",
                        SourceErrorMessage(
                            "抱歉，您每天最多访问该接口2次",
                            DataSourceErrorKind.RATE_LIMITED,
                        ),
                    ]
                ],
            )

    class _OkBaostock:
        def fetch_minute_bars(self, asset, *args, **kwargs):
            return (
                pd.DataFrame(
                    [
                        {
                            "date": pd.Timestamp("2024-01-02 10:00:00"),
                            "asset": asset,
                            "open": 10.0,
                            "high": 10.5,
                            "low": 9.9,
                            "close": 10.2,
                            "volume": 100.0,
                            "amount": 1020.0,
                        }
                    ]
                )[STANDARD_MINUTE_BAR_COLUMNS],
                [],
            )

    multi = MultiSourceDataFetcher(
        fetchers={"tushare": _TrialExhaustedTushare(), "baostock": _OkBaostock()},
        stages={"minute_bars": ["tushare", "baostock"]},
    )
    frame, errors = multi.fetch_minute_bars(
        "000001.SZ",
        start_date=datetime.date(2024, 1, 2),
        end_date=datetime.date(2024, 1, 3),
        period="30",
    )
    assert errors == []
    assert len(frame) == 1
    assert multi.minute_source_name() == "baostock"


def test_multi_source_minute_does_not_mask_invalid_tushare_token():
    class _AuthFailTushare:
        def fetch_minute_bars(self, *args, **kwargs):
            return (
                pd.DataFrame(columns=STANDARD_MINUTE_BAR_COLUMNS),
                [
                    [
                        "stk_mins",
                        "000001.SZ",
                        SourceErrorMessage("token无效", DataSourceErrorKind.AUTH_ERROR),
                    ]
                ],
            )

    class _ShouldNotRun:
        def fetch_minute_bars(self, *args, **kwargs):
            raise AssertionError("baostock should not be called on invalid token")

    multi = MultiSourceDataFetcher(
        fetchers={"tushare": _AuthFailTushare(), "baostock": _ShouldNotRun()},
        stages={"minute_bars": ["tushare", "baostock"]},
    )
    frame, errors = multi.fetch_minute_bars(
        "000001.SZ",
        start_date=datetime.date(2024, 1, 2),
        end_date=datetime.date(2024, 1, 3),
        period="30",
    )
    assert frame.empty
    assert errors and errors[0][2].kind == DataSourceErrorKind.AUTH_ERROR


def test_multi_source_minute_rate_limit_falls_back_once_and_sticks():
    class _RateLimitedTushare:
        def __init__(self):
            self.calls = 0

        def fetch_minute_bars(self, *args, **kwargs):
            self.calls += 1
            return (
                pd.DataFrame(columns=STANDARD_MINUTE_BAR_COLUMNS),
                [
                    [
                        "stk_mins",
                        "000001.SZ",
                        SourceErrorMessage("stk_mins: 请求受限", DataSourceErrorKind.RATE_LIMITED),
                    ]
                ],
            )

    class _OkBaostock:
        def __init__(self):
            self.calls = []

        def fetch_minute_bars(self, asset, start_date, end_date, period="30", count=320):
            self.calls.append(asset)
            return (
                pd.DataFrame(
                    [
                        {
                            "date": pd.Timestamp("2024-01-02 10:00:00"),
                            "asset": asset,
                            "open": 10.0,
                            "high": 10.5,
                            "low": 9.9,
                            "close": 10.2,
                            "volume": 100.0,
                            "amount": 1020.0,
                        }
                    ]
                )[STANDARD_MINUTE_BAR_COLUMNS],
                [],
            )

    tushare = _RateLimitedTushare()
    baostock = _OkBaostock()
    multi = MultiSourceDataFetcher(
        fetchers={"tushare": tushare, "baostock": baostock},
        stages={"minute_bars": ["tushare", "baostock"]},
    )
    frame, errors = multi.fetch_minute_bars(
        "000001.SZ",
        start_date=datetime.date(2024, 1, 2),
        end_date=datetime.date(2024, 1, 3),
        period="30",
    )
    assert errors == []
    assert len(frame) == 1
    assert tushare.calls == 1
    assert baostock.calls == ["000001.SZ"]
    assert multi.minute_source_name() == "baostock"

    frame2, errors2 = multi.fetch_minute_bars(
        "000002.SZ",
        start_date=datetime.date(2024, 1, 2),
        end_date=datetime.date(2024, 1, 3),
        period="30",
    )
    assert errors2 == []
    assert len(frame2) == 1
    assert tushare.calls == 1
    assert baostock.calls == ["000001.SZ", "000002.SZ"]


def test_tushare_minute_rate_limit_falls_back_without_cooldown(monkeypatch):
    import quantide.data.fetchers.tushare_minute as tm

    class _Clock:
        def __init__(self):
            self.now = 1000.0
            self.sleeps = []

        def __call__(self):
            return self.now

        def sleep(self, seconds):
            self.sleeps.append(seconds)
            self.now += seconds

    clock = _Clock()
    pacer = tm.RequestPacer(clock=clock, sleep=clock.sleep)
    monkeypatch.setattr(tm, "_MINUTE_PACER", pacer)
    pro = _FakePro(error=RuntimeError("抱歉，您访问接口(stk_mins)频率超限(1次/分钟)"))
    frame, errors = fetch_tushare_minute_bars(
        "000001.SZ",
        datetime.date(2024, 1, 2),
        datetime.date(2024, 1, 5),
        period="30",
        pro=pro,
    )
    assert frame.empty
    assert len(pro.calls) == 1
    assert errors and errors[0][2].kind == DataSourceErrorKind.RATE_LIMITED
    assert clock.sleeps == []


def test_tushare_daily_trial_phrase_classifies_quota_not_rate_limit():
    from quantide.data.fetchers.budget import classify_source_error

    for message in (
        "抱歉，您今天最多访问该接口2次",
        "抱歉，您今日最多访问该接口2次",
        "抱歉，您本日最多访问该接口2次",
    ):
        assert classify_source_error(message) is DataSourceErrorKind.QUOTA_EXHAUSTED


def test_access_checks_probe_stk_mins_and_baostock_minute30():
    class _FakeProbeClient:
        def query(self, endpoint: str, *, fields: str, **params: object) -> pd.DataFrame:
            if endpoint == "trade_cal":
                return pd.DataFrame([{"cal_date": "20240102", "is_open": 1}])
            if endpoint == "stk_mins":
                raise PermissionError("账号没有 stk_mins 权限")
            if endpoint == "rt_k":
                raise PermissionError("无权限")
            if endpoint == "rt_min":
                raise PermissionError("无权限")
            cols = [c.strip() for c in fields.split(",")]
            return pd.DataFrame([{c: "1" for c in cols}])

    class _FakeBaostock:
        def fetch_calendar(self, start):
            return pd.DataFrame([{"is_open": 1}])

        def fetch_stock_list(self):
            return pd.DataFrame([{"asset": "000001.SZ"}])

        def fetch_minute_bars(self, asset, start, end, frequency="30"):
            return pd.DataFrame([{"date": "2024-01-02 10:00:00", "close": 10.0}])

    tushare_report = check_tushare_access(
        "tok-test",
        datetime.date(2024, 1, 2),
        client=_FakeProbeClient(),
        include_minute=True,
        baostock_fetcher=_FakeBaostock(),
    )
    assert tushare_report["history_ready"] is True
    assert tushare_report["minute_ready"] is False
    assert tushare_report["minute_source"] == "baostock"
    assert tushare_report["minute_fallback_ready"] is True
    endpoints = {row["endpoint"]: row["status"] for row in tushare_report["checks"]}
    assert endpoints["stk_mins"] == "denied"
    assert endpoints["baostock_minute30"] == "ok"

    bs_report = check_baostock_access(
        datetime.date(2024, 1, 2),
        fetcher=_FakeBaostock(),
        include_minute=True,
    )
    assert bs_report["history_ready"] is True
    assert bs_report["minute_source"] == "baostock"
    assert bs_report["minute_fallback_ready"] is True
    assert any(row["endpoint"] == "baostock_minute30" and row["status"] == "ok" for row in bs_report["checks"])
