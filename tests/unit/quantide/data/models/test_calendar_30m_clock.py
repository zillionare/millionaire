"""30m backtest clock regressions: frames must never precede ``bt_start``."""

from __future__ import annotations

import datetime

import arrow
import pytest

from quantide.config.settings import get_timezone
from quantide.core.enums import FrameType
from quantide.data.models.calendar import Calendar


@pytest.fixture
def tf(asset_dir) -> Calendar:
    calendar = Calendar()
    calendar.load(asset_dir / "baseline_calendar.parquet")
    return calendar


def _wall(frames: list[datetime.datetime]) -> list[str]:
    return [frame.strftime("%Y-%m-%d %H:%M") for frame in frames]


def test_min30_frames_start_inside_bt_start_year_boundary(tf: Calendar) -> None:
    """A 30m run starting on the first session of a year must not replay December."""
    start = datetime.date(2024, 1, 2)
    end = datetime.date(2024, 1, 5)
    frames = tf.get_frames(
        tf.first_min_frame(start, FrameType.MIN30),
        tf.last_min_frame(end, FrameType.MIN30),
        FrameType.MIN30,
    )

    assert frames
    assert frames[0].date() >= start
    assert _wall(frames[:2]) == ["2024-01-02 10:00", "2024-01-02 10:30"]


def test_first_min_frame_on_holiday_is_floored_to_previous_session(tf: Calendar) -> None:
    """``first_min_frame`` floors holidays; the runner must clamp to ``bt_start``."""
    holiday = datetime.date(2024, 1, 1)
    floored = tf.first_min_frame(holiday, FrameType.MIN30)

    assert floored.date() < holiday
    clamped = max(floored, tf.first_min_frame(datetime.date(2024, 1, 2), FrameType.MIN30))
    assert clamped.date() == datetime.date(2024, 1, 2)
    assert clamped.strftime("%H:%M") == "10:00"


def test_min30_frames_keep_market_wall_time_for_aware_end(tf: Calendar) -> None:
    """An aware ``end`` is a real instant, but buckets are market wall times."""
    end = arrow.get("2024-01-02 10:30", tzinfo="Asia/Shanghai").datetime
    frames = tf.get_frames_by_count(end, 2, FrameType.MIN30)

    market = [frame.astimezone(get_timezone()) for frame in frames]
    assert _wall(market) == ["2024-01-02 10:00", "2024-01-02 10:30"]
    assert market[-1] == end


def test_min30_frames_with_naive_end_are_naive_and_stay_on_one_day(tf: Calendar) -> None:
    naive_end = datetime.datetime(2024, 1, 2, 10, 30)
    frames = tf.get_frames_by_count(naive_end, 2, FrameType.MIN30)

    assert all(frame.tzinfo is None for frame in frames)
    assert _wall(frames) == ["2024-01-02 10:00", "2024-01-02 10:30"]
    assert frames[-1] == naive_end


def test_arrow_default_utc_end_is_treated_as_market_wall_time(tf: Calendar) -> None:
    """``arrow.get("... 09:45")`` is read as a market wall time by count_frames."""
    start = arrow.get("2020-03-26 09:45")
    end = arrow.get("2020-03-26 10:00")

    assert tf.count_frames(start, end, FrameType.MIN15) == 2
