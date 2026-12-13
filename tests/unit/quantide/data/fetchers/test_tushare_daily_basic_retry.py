"""Rate-limit recovery for the Tushare ``daily_basic`` adapter."""

from __future__ import annotations

import datetime
from collections.abc import Callable

import pandas as pd
import pytest

import quantide.data.fetchers.tushare as tushare_module
from quantide.data.fetchers.tushare import (
    fetch_bars,
    fetch_daily_basic,
    fetch_index_bars,
    fetch_index_weights,
)
from quantide.data.fetchers.tushare_quota import COOLDOWN_SECONDS, RequestPacer

_RATE_LIMIT = "抱歉，您访问接口(daily_basic)频率超限(200次/分钟)"


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _Pro:
    def __init__(self, handler: Callable[..., pd.DataFrame]) -> None:
        self._handler = handler

    def daily_basic(self, **kwargs: str) -> pd.DataFrame:
        return self._handler(**kwargs)

    def daily(self, **kwargs: str) -> pd.DataFrame:
        return self._handler(**kwargs)

    def index_daily(self, **kwargs: str) -> pd.DataFrame:
        return self._handler(**kwargs)

    def index_weight(self, **kwargs: str) -> pd.DataFrame:
        return self._handler(**kwargs)


def _patch_pro(monkeypatch: pytest.MonkeyPatch, handler: Callable[..., pd.DataFrame]):
    monkeypatch.setattr(tushare_module.ts, "pro_api", lambda *, token: _Pro(handler))
    monkeypatch.setattr(tushare_module, "get_tushare_token", lambda: "token")


def _pacer(monkeypatch: pytest.MonkeyPatch) -> tuple[RequestPacer, _FakeClock]:
    clock = _FakeClock()
    pacer = RequestPacer(clock=clock, sleep=clock.sleep)
    monkeypatch.setattr(tushare_module, "_PACER", pacer)
    return pacer, clock


def _frame(trade_date: str) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ts_code": ["000001.SZ"],
            "trade_date": [trade_date],
            "total_mv": [1_000.0],
            "circ_mv": [700.0],
        }
    )


def test_rate_limited_day_is_retried_after_the_cooldown(monkeypatch) -> None:
    pacer, clock = _pacer(monkeypatch)
    attempts: list[int] = []

    def handler(**kwargs: str) -> pd.DataFrame:
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError(_RATE_LIMIT)
        return _frame(kwargs["trade_date"])

    _patch_pro(monkeypatch, handler)

    frame, errors = fetch_daily_basic([datetime.date(2026, 9, 15)])

    assert errors == []
    assert frame["asset"].tolist() == ["000001.SZ"]
    assert frame["date"].tolist() == [datetime.date(2026, 9, 15)]
    assert len(attempts) == 2
    assert pacer.penalties == 1
    assert clock.sleeps[-1] == pytest.approx(COOLDOWN_SECONDS)


def test_persistent_rate_limit_is_recorded_per_day(monkeypatch) -> None:
    pacer, _clock = _pacer(monkeypatch)
    attempts: list[int] = []

    def handler(**kwargs: str) -> pd.DataFrame:
        attempts.append(1)
        raise RuntimeError(_RATE_LIMIT)

    _patch_pro(monkeypatch, handler)
    dates = [datetime.date(2026, 9, 15), datetime.date(2026, 9, 16)]

    frame, errors = fetch_daily_basic(dates)

    assert frame.empty
    assert [error[1] for error in errors] == dates
    assert all("请求受限" in str(error[2]) for error in errors)
    assert len(attempts) == 2 * len(dates)
    assert pacer.penalties == 2 * len(dates)
    assert pacer.requests_per_minute < 170.0


def test_permission_failure_stops_the_remaining_dates(monkeypatch) -> None:
    pacer, _clock = _pacer(monkeypatch)
    attempts: list[int] = []

    def handler(**kwargs: str) -> pd.DataFrame:
        attempts.append(1)
        raise RuntimeError("权限不足 token=SECRET-VALUE")

    _patch_pro(monkeypatch, handler)
    dates = [datetime.date(2026, 9, 15), datetime.date(2026, 9, 16)]

    frame, errors = fetch_daily_basic(dates)

    assert frame.empty
    assert len(attempts) == 1
    assert len(errors) == 1
    assert "SECRET-VALUE" not in str(errors[0][2])
    assert "权限不足" in str(errors[0][2])
    assert pacer.penalties == 0


def test_bars_permission_failure_stops_the_batch(monkeypatch) -> None:
    _pacer(monkeypatch)
    attempts: list[int] = []

    def handler(**kwargs: str) -> pd.DataFrame:
        attempts.append(1)
        raise RuntimeError("token无效")

    _patch_pro(monkeypatch, handler)

    _frame, errors = fetch_bars(
        [datetime.date(2026, 9, 15), datetime.date(2026, 9, 16)]
    )

    assert len(attempts) == 1
    assert len(errors) == 1
    assert "密钥无效" in str(errors[0][2])


def test_index_bars_permission_failure_stops_the_codes(monkeypatch) -> None:
    _pacer(monkeypatch)
    attempts: list[int] = []

    def handler(**kwargs: str) -> pd.DataFrame:
        attempts.append(1)
        raise RuntimeError("没有访问该接口的权限")

    _patch_pro(monkeypatch, handler)

    _frame, errors = fetch_index_bars(
        ["000300.SH", "000905.SH"],
        datetime.date(2026, 9, 1),
        datetime.date(2026, 9, 30),
    )

    assert len(attempts) == 1
    assert len(errors) == 1
    assert "权限不足" in str(errors[0][2])


def test_index_weights_permission_failure_stops_both_loops(monkeypatch) -> None:
    _pacer(monkeypatch)
    attempts: list[int] = []

    def handler(**kwargs: str) -> pd.DataFrame:
        attempts.append(1)
        raise RuntimeError("额度不足")

    _patch_pro(monkeypatch, handler)

    _frame, errors = fetch_index_weights(
        ["000300.SH"],
        [datetime.date(2026, 9, 30), datetime.date(2026, 10, 31)],
    )

    assert len(attempts) == 1
    assert len(errors) == 1
    assert "额度不足" in str(errors[0][2])
