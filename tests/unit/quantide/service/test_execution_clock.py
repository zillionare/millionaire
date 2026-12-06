"""交易时钟（集合竞价窗口）的单元测试。"""

from __future__ import annotations

import datetime

from quantide.service.execution_clock import (
    AUCTION_END,
    AUCTION_ORDER_DEADLINE,
    AUCTION_START,
    ExecutionClock,
    execution_clock,
)


class _StubCalendar:
    """只含交易日的迷你日历。"""

    def __init__(self, days: list[datetime.date]) -> None:
        self._days = days

    @property
    def day_frames(self):
        """交易日序列。"""
        import pyarrow as pa

        return pa.array(self._days, type=pa.date32())


def _clock(days: list[datetime.date] | None = None) -> ExecutionClock:
    """构造时钟。"""
    if days is None:
        days = [datetime.date(2024, 1, 2), datetime.date(2024, 1, 3)]
    return ExecutionClock(calendar=_StubCalendar(days))


def test_auction_window_detected():
    """14:57-15:00 判定为集合竞价。"""
    clock = _clock()
    at = datetime.datetime(2024, 1, 2, 14, 58, 30)
    phase = clock.phase(at)
    assert phase.is_auction is True
    assert phase.order_allowed is True


def test_before_auction_is_continuous():
    """14:57 之前是连续竞价。"""
    clock = _clock()
    phase = clock.phase(datetime.datetime(2024, 1, 2, 10, 0))
    assert phase.is_auction is False
    assert phase.order_allowed is True


def test_after_auction_window_is_post_close():
    """15:00 之后收盘，不再下单。"""
    clock = _clock()
    phase = clock.phase(datetime.datetime(2024, 1, 2, 15, 30))
    assert phase.name == "post_close"
    assert phase.order_allowed is False


def test_pre_open_does_not_trade():
    """开盘前不允许下单。"""
    clock = _clock()
    phase = clock.phase(datetime.datetime(2024, 1, 2, 8, 0))
    assert phase.name == "pre_open"
    assert phase.order_allowed is False


def test_non_trading_day_is_closed():
    """非交易日全程关闭。"""
    clock = _clock(days=[datetime.date(2024, 1, 2)])
    phase = clock.phase(datetime.datetime(2024, 1, 3, 14, 58))
    assert phase.name == "closed"
    assert phase.order_allowed is False


def test_auction_price_limit_applies_epsilon():
    """集合竞价限价 = 竞价价 × (1+eps)。"""
    clock = _clock()
    assert clock.auction_price_limit(100.0, 0.001) == 100.1
    assert clock.auction_price_limit(100.0, 0.0) == 100.0
    assert clock.auction_price_limit(50.0, 0.002) == 50.1


def test_seconds_to_auction_end():
    """距离集合竞价结束的秒数。"""
    clock = _clock()
    at = datetime.datetime(2024, 1, 2, 14, 58, 0)
    assert 100 <= clock.seconds_to_auction_end(at) <= 121


def test_trading_day_cache_is_reused():
    """交易日集合只构建一次。"""
    clock = _clock()
    clock.is_trading_day(datetime.date(2024, 1, 2))
    cached = clock._trading_days
    clock.is_trading_day(datetime.date(2024, 1, 3))
    assert clock._trading_days is cached


def test_constants_match_a_share_session():
    """集合竞价时间常量符合 A 股规则（14:57-15:00）。"""
    assert AUCTION_START == datetime.time(14, 57)
    assert AUCTION_END == datetime.time(15, 0)
    assert AUCTION_ORDER_DEADLINE == datetime.time(14, 59)


def test_global_clock_available():
    """全局单例可用。"""
    assert isinstance(execution_clock, ExecutionClock)


def _isolated_calendar():
    """Create an isolated Calendar instance without mutating global singleton."""
    from quantide.data.models.calendar import Calendar

    raw_cls = getattr(Calendar, "__wrapped__", Calendar)
    return raw_cls()


def test_early_close_calendar_drives_decision_time_and_auction_window():
    """D-47: 提前收盘日（如 11:30）决策时刻与竞价窗口必须同步前移。"""
    import pyarrow as pa

    from quantide.service.execution_clock import (
        auction_order_deadline,
        auction_start_time,
        cheat_on_close_decision_time,
        session_close_time,
    )

    early_day = datetime.date(2024, 1, 2)
    normal_day = datetime.date(2024, 1, 3)
    cal = _isolated_calendar()
    cal.day_frames = pa.array([early_day, normal_day], type=pa.date32())
    cal.set_close_time(early_day, datetime.time(11, 30))

    assert session_close_time(cal, early_day) == datetime.time(11, 30)
    assert session_close_time(cal, normal_day) == datetime.time(15, 0)
    assert cheat_on_close_decision_time(3, calendar=cal, day=early_day) == datetime.time(11, 27)
    assert cheat_on_close_decision_time(3, calendar=cal, day=normal_day) == datetime.time(14, 57)
    assert auction_start_time(cal, early_day) == datetime.time(11, 27)
    assert auction_order_deadline(cal, early_day) == datetime.time(11, 29)

    clock = ExecutionClock(calendar=cal)
    before = clock.phase(datetime.datetime.combine(early_day, datetime.time(11, 26, 59)))
    assert before.name == "continuous"
    assert before.is_auction is False
    assert before.order_allowed is True

    in_auction = clock.phase(datetime.datetime.combine(early_day, datetime.time(11, 27, 0)))
    assert in_auction.name == "auction"
    assert in_auction.is_auction is True
    assert in_auction.order_allowed is True

    past_deadline = clock.phase(datetime.datetime.combine(early_day, datetime.time(11, 29, 30)))
    assert past_deadline.name == "auction"
    assert past_deadline.is_auction is True
    assert past_deadline.order_allowed is False

    closed = clock.phase(datetime.datetime.combine(early_day, datetime.time(11, 30, 0)))
    assert closed.name == "post_close"
    assert closed.is_auction is False
    assert closed.order_allowed is False

    assert clock.seconds_to_auction_end(
        datetime.datetime.combine(early_day, datetime.time(11, 28, 0))
    ) == 120.0
    assert (
        clock.phase(datetime.datetime.combine(normal_day, datetime.time(14, 57, 0))).is_auction
        is True
    )


def test_early_close_backtest_broker_auction_window(monkeypatch):
    """D-47: BacktestBroker.is_auction_time 跟随日历提前收盘时间。"""
    import quantide.service.backtest_broker as broker_module
    from quantide.service.backtest_broker import BacktestBroker

    early_day = datetime.date(2024, 1, 2)
    normal_day = datetime.date(2024, 1, 3)
    cal = _isolated_calendar()
    cal.set_close_time(early_day, datetime.time(11, 30))
    monkeypatch.setattr(broker_module, "calendar", cal)

    assert BacktestBroker.is_auction_time(datetime.datetime(2024, 1, 2, 11, 27)) is True
    assert BacktestBroker.is_auction_time(datetime.datetime(2024, 1, 2, 11, 29)) is True
    assert BacktestBroker.is_auction_time(datetime.datetime(2024, 1, 2, 11, 30)) is True
    assert BacktestBroker.is_auction_time(datetime.datetime(2024, 1, 2, 11, 31)) is False
    assert BacktestBroker.is_auction_time(datetime.datetime(2024, 1, 2, 11, 26)) is False
    assert BacktestBroker.is_auction_time(datetime.datetime(2024, 1, 2, 14, 57)) is False
    assert BacktestBroker.is_auction_time(datetime.datetime(2024, 1, 3, 14, 57)) is True
    after_normal = datetime.datetime.combine(normal_day, datetime.time(15, 1))
    assert BacktestBroker.is_auction_time(after_normal) is False
