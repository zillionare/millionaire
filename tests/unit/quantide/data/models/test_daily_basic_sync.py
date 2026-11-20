"""Partial progress and concise failures for the Tushare daily-basic store."""

from __future__ import annotations

import datetime

import pandas as pd
import polars as pl
import pytest

from quantide.data.fetchers.budget import (
    DataSourceErrorKind,
    SourceErrorMessage,
    SourceSyncError,
)
from quantide.data.models.daily_basic import daily_basic

_RATE_LIMIT = "调用daily_basic时出现异常: 抱歉，您访问接口(daily_basic)频率超限(200次/分钟)"


class _Fetcher:
    def __init__(self, frame: pd.DataFrame, errors: list[list]) -> None:
        self._frame = frame
        self._errors = errors

    def fetch_daily_basic(self, dates):
        return self._frame, self._errors


def _patch_fetcher(
    monkeypatch: pytest.MonkeyPatch,
    frame: pd.DataFrame,
    errors: list[list],
) -> None:
    monkeypatch.setattr(
        "quantide.data.fetchers.registry.get_data_fetcher",
        lambda: _Fetcher(frame, errors),
    )
    monkeypatch.setattr("quantide.data.models.daily_basic.get_tushare_token", lambda: "token")


def _frame(day: datetime.date) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "asset": ["000001.SZ"],
            "date": [day],
            "total_mv": [1_000.0],
            "circ_mv": [700.0],
        }
    )


def test_partial_download_is_saved_before_reporting_the_gap(tmp_path, monkeypatch) -> None:
    ok_day = datetime.date(2026, 9, 15)
    failed_day = datetime.date(2026, 9, 16)
    _patch_fetcher(monkeypatch, _frame(ok_day), [["daily_basic", failed_day, _RATE_LIMIT]])
    target = tmp_path / "data" / "daily_basic.parquet"
    daily_basic.connect(target)

    with pytest.raises(RuntimeError) as excinfo:
        daily_basic.update(dates=[ok_day, failed_day])

    message = str(excinfo.value)
    assert isinstance(excinfo.value, SourceSyncError)
    assert excinfo.value.kind is DataSourceErrorKind.RATE_LIMITED
    assert "请求受限 1 天" in message
    assert "成功 1 天" in message
    assert "已保存成功部分" in message
    assert target.exists()
    assert pl.read_parquet(target)["date"].to_list() == [ok_day]


def test_total_failure_reports_no_written_rows(tmp_path, monkeypatch) -> None:
    day = datetime.date(2026, 9, 16)
    _patch_fetcher(monkeypatch, pd.DataFrame(), [["daily_basic", day, _RATE_LIMIT]])
    target = tmp_path / "data" / "daily_basic.parquet"
    daily_basic.connect(target)

    with pytest.raises(SourceSyncError) as excinfo:
        daily_basic.update(dates=[day])

    assert excinfo.value.kind is DataSourceErrorKind.RATE_LIMITED
    assert "尚未写入数据" in str(excinfo.value)
    assert not target.exists()


def test_structured_error_kind_is_not_reparsed_from_text(tmp_path, monkeypatch) -> None:
    day = datetime.date(2026, 9, 16)
    message = SourceErrorMessage("daily_basic: 已停止后续日期", DataSourceErrorKind.PERMISSION_DENIED)
    _patch_fetcher(monkeypatch, pd.DataFrame(), [["daily_basic", day, message]])
    target = tmp_path / "data" / "daily_basic.parquet"
    daily_basic.connect(target)

    with pytest.raises(SourceSyncError) as excinfo:
        daily_basic.update(dates=[day])

    assert excinfo.value.kind is DataSourceErrorKind.PERMISSION_DENIED
    assert "权限不足 1 天" in str(excinfo.value)


def test_successful_download_merges_with_existing_rows(tmp_path, monkeypatch) -> None:
    first = datetime.date(2026, 9, 15)
    second = datetime.date(2026, 9, 16)
    target = tmp_path / "data" / "daily_basic.parquet"
    daily_basic.connect(target)

    _patch_fetcher(monkeypatch, _frame(first), [])
    assert daily_basic.update(dates=[first]) == 1

    _patch_fetcher(monkeypatch, _frame(second), [])
    assert daily_basic.update(dates=[second]) == 2

    assert pl.read_parquet(target)["date"].to_list() == [first, second]
