"""Runner-level 30m clock regression: frames never precede ``bt_start``."""

from __future__ import annotations

import datetime

import pytest

from quantide.core.enums import FrameType
from quantide.data.models.calendar import calendar
from quantide.service.runner import BacktestRunner


@pytest.fixture
def loaded_calendar(asset_dir):
    calendar.load(asset_dir / "baseline_calendar.parquet")
    return calendar


def test_min30_frames_start_on_first_session_not_before(loaded_calendar) -> None:
    """2024-01-01 is a holiday; replaying 2023-12-29 raises ClockBeforeStart (1002)."""
    runner = BacktestRunner()
    frames = list(
        runner._iter_backtest_frames(
            datetime.date(2024, 1, 1), datetime.date(2024, 1, 3), FrameType.MIN30
        )
    )

    assert frames
    assert frames[0].date() == datetime.date(2024, 1, 2)
    assert frames[0].strftime("%H:%M") == "10:00"
    assert all(frame >= loaded_calendar.replace_time(datetime.date(2024, 1, 1), 9, 30) for frame in frames)


def test_min30_frames_keep_a_trading_start_date(loaded_calendar) -> None:
    runner = BacktestRunner()
    frames = list(
        runner._iter_backtest_frames(
            datetime.date(2024, 1, 2), datetime.date(2024, 1, 2), FrameType.MIN30
        )
    )

    assert [frame.strftime("%H:%M") for frame in frames] == [
        "10:00",
        "10:30",
        "11:00",
        "11:30",
        "13:30",
        "14:00",
        "14:30",
        "15:00",
    ]
