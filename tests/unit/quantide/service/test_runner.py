import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import polars as pl
import pytest

from quantide.core.enums import FrameType
from quantide.core.strategy import BaseStrategy
from quantide.data.sqlite import db
from quantide.service.runner import BacktestRunner


class SimpleStrategy(BaseStrategy):
    async def init(self):
        pass

    async def on_start(self):
        pass

    async def on_stop(self):
        pass

    async def on_day_open(self, tm):
        pass

    async def on_day_close(self, tm):
        pass

    async def on_bar(self, tm):
        pass


class _DailyQuoteFeed:
    def __init__(self):
        self._bars = pl.DataFrame(
            [
                {
                    "date": datetime.date(2024, 1, 4),
                    "asset": "000001.SZ",
                    "open": 10.0,
                    "close": 10.0,
                    "volume": 1000.0,
                    "up_limit": 11.0,
                    "down_limit": 9.0,
                },
                {
                    "date": datetime.date(2024, 1, 5),
                    "asset": "000001.SZ",
                    "open": 12.0,
                    "close": 12.0,
                    "volume": 1000.0,
                    "up_limit": 13.0,
                    "down_limit": 11.0,
                },
            ]
        )

    def get_bars_in_range(self, start, end, assets):
        start_date = start.date() if isinstance(start, datetime.datetime) else start
        end_date = end.date() if isinstance(end, datetime.datetime) else end
        return self._bars.filter(
            (pl.col("date") >= start_date)
            & (pl.col("date") <= end_date)
            & pl.col("asset").is_in(assets)
        )


@pytest.fixture(autouse=True)
def setup_db():
    db.init(":memory:")
    yield
    # No explicit close method in SQLiteDB, but it's fine for memory db


@pytest.fixture(autouse=True)
def skip_market_coverage(monkeypatch):
    """Runner unit tests mock market stores; coverage belongs to its own suite."""
    monkeypatch.setattr(
        "quantide.service.data_coverage.validate_backtest_coverage", lambda *a, **k: None
    )


@pytest.mark.asyncio
async def test_run_daily():
    start_date = datetime.date(2024, 1, 1)
    end_date = datetime.date(2024, 1, 2)

    # Mock dependencies
    with (
        patch("quantide.service.runner.record_backtest_log"),
        patch("quantide.service.runner.calendar") as mock_calendar,
        patch("quantide.service.runner.BacktestBroker") as MockBroker,
        patch("quantide.service.runner.daily_bars"),
        patch("quantide.service.runner.db"),
        patch("quantide.service.runner.metrics"),
    ):
        # Setup calendar mock
        mock_calendar.ceiling.return_value = start_date
        mock_calendar.floor.return_value = end_date
        mock_calendar.get_frames.return_value = [start_date, end_date]
        mock_calendar.replace_time.side_effect = lambda d, h, m: datetime.datetime(
            d.year, d.month, d.day, h, m
        )

        # Setup broker mock
        mock_broker_instance = MockBroker.return_value
        mock_broker_instance.stop_backtest = AsyncMock()
        mock_broker_instance.positions = {}

        # Setup strategy mock (spy)
        strategy = SimpleStrategy(mock_broker_instance, {})
        strategy.on_day_open = AsyncMock()
        strategy.on_day_close = AsyncMock()
        strategy.on_bar = AsyncMock()
        strategy.init = AsyncMock()
        strategy.on_start = AsyncMock()
        strategy.on_stop = AsyncMock()

        mock_clock = MagicMock()
        mock_clock.iter_frames.return_value = [start_date, end_date]

        # Run runner
        runner = BacktestRunner(clock=mock_clock)

        # Mock strategy_cls
        MockStrategyCls = MagicMock(return_value=strategy)
        MockStrategyCls.__name__ = "SimpleStrategy"
        MockStrategyCls.cheat_on_close_lead_minutes = None
        # ``cheat_on_close = False`` is an explicit next-open declaration, so the
        # runner queues orders and runs the bar at the close of the day.
        MockStrategyCls.cheat_on_close = False

        await runner.run(MockStrategyCls, {}, start_date, end_date, frame_type=FrameType.DAY)

        # Verify calls
        # 2 days -> 2 open, 2 bars, 2 closes
        assert strategy.on_day_open.call_count == 2
        assert strategy.on_bar.call_count == 2
        assert strategy.on_day_close.call_count == 2

        # Verify arguments
        # Day 1
        open_tm1 = datetime.datetime(2024, 1, 1, 9, 30)
        close_tm1 = datetime.datetime(2024, 1, 1, 15, 30)

        strategy.on_day_open.assert_any_call(open_tm1)
        strategy.on_day_close.assert_any_call(close_tm1)
        # SC-04: bar callback receives only the bar timestamp.  Next-open
        # execution decides on the completed daily bar (15:00) and fills at the
        # following open, so the callback time is the close of the day.
        bar_args = strategy.on_bar.call_args_list[0]
        assert len(bar_args.args) == 1
        assert bar_args.args[0] == datetime.datetime(2024, 1, 1, 15, 0)

        # SC-04: runner must set strategy.interval to the frame_type value.
        assert strategy.interval == FrameType.DAY.value
        # SC-04: runner must set _current_time before each bar callback;
        # the last assignment is the close of the last bar.
        last_close_tm = datetime.datetime(2024, 1, 2, 15, 30)
        assert strategy._current_time == last_close_tm


def test_get_bar_quote_for_daily_backtest_uses_previous_completed_bar(monkeypatch):
    feed = _DailyQuoteFeed()
    monkeypatch.setattr("quantide.service.runner.daily_bars", feed)
    monkeypatch.setattr(
        "quantide.service.runner.calendar",
        MagicMock(day_shift=MagicMock(return_value=datetime.date(2024, 1, 4))),
    )

    runner = BacktestRunner()
    broker = MagicMock()
    broker.positions = {}

    quote = runner._get_bar_quote(
        broker,
        current_date=datetime.date(2024, 1, 5),
        bar_tm=datetime.datetime(2024, 1, 5, 9, 30),
        config={"universe": ["000001.SZ"]},
        frame_type=FrameType.DAY,
    )

    assert quote == {
        "000001.SZ": {
            "lastPrice": 10.0,
            "volume": 1000.0,
        }
    }


@pytest.mark.asyncio
async def test_run_minute():
    start_date = datetime.date(2024, 1, 1)
    end_date = datetime.date(2024, 1, 1)  # 1 day

    # Mock dependencies
    with (
        patch("quantide.service.runner.record_backtest_log"),
        patch("quantide.service.runner.calendar") as mock_calendar,
        patch("quantide.service.runner.BacktestBroker") as MockBroker,
        patch("quantide.service.runner.daily_bars"),
        patch("quantide.service.runner.db"),
        patch("quantide.service.runner.metrics"),
    ):
        # Setup calendar mock
        mock_calendar.ceiling.return_value = start_date
        mock_calendar.floor.return_value = end_date
        # Minute frames: 9:31, 9:32 (just 2 frames for test)
        tm1 = datetime.datetime(2024, 1, 1, 9, 31)
        tm2 = datetime.datetime(2024, 1, 1, 9, 32)
        mock_calendar.get_frames.return_value = [tm1, tm2]

        mock_calendar.first_min_frame.return_value = datetime.datetime(2024, 1, 1, 9, 31)
        mock_calendar.last_min_frame.return_value = datetime.datetime(2024, 1, 1, 15, 0)

        mock_calendar.replace_time.side_effect = lambda d, h, m: datetime.datetime(
            d.year, d.month, d.day, h, m
        )

        # Setup broker mock
        mock_broker_instance = MockBroker.return_value
        mock_broker_instance.stop_backtest = AsyncMock()
        mock_broker_instance.positions = {}

        # Setup strategy mock
        strategy = SimpleStrategy(mock_broker_instance, {})
        strategy.on_day_open = AsyncMock()
        strategy.on_day_close = AsyncMock()
        strategy.on_bar = AsyncMock()
        strategy.init = AsyncMock()
        strategy.on_start = AsyncMock()
        strategy.on_stop = AsyncMock()

        MockStrategyCls = MagicMock(return_value=strategy)
        MockStrategyCls.__name__ = "SimpleStrategy"
        MockStrategyCls.cheat_on_close = False
        MockStrategyCls.cheat_on_close_lead_minutes = None

        mock_clock = MagicMock()
        mock_clock.iter_frames.return_value = [tm1, tm2]

        runner = BacktestRunner(clock=mock_clock)
        await runner.run(MockStrategyCls, {}, start_date, end_date, frame_type=FrameType.MIN1)

        # SC-04: minute-frame runner must set interval/value/clock hooks.
        assert strategy.interval == FrameType.MIN1.value
        # Verify arguments
        open_tm = datetime.datetime(2024, 1, 1, 9, 30)
        close_tm = datetime.datetime(2024, 1, 1, 15, 30)
        # Day-close runs at 15:30, so _current_time is the close of the day.
        assert strategy._current_time == close_tm

        # Verify calls
        # 1 day -> 1 open, 2 bars, 1 close
        assert strategy.on_day_open.call_count == 1
        assert strategy.on_bar.call_count == 2
        assert strategy.on_day_close.call_count == 1

        strategy.on_day_open.assert_called_once_with(open_tm)
        strategy.on_day_close.assert_called_once_with(close_tm)

        # SC-04: bar callback receives only the bar timestamp.
        for expected in (tm1, tm2):
            match = next(
                (c for c in strategy.on_bar.call_args_list if c.args == (expected,)),
                None,
            )
            assert match is not None, (
                f"on_bar should be called with ({expected},), got "
                f"{[c.args for c in strategy.on_bar.call_args_list]}"
            )


def test_base_strategy_on_bar_has_only_tm_parameter() -> None:
    """SC-04 contract: ``BaseStrategy.on_bar`` must accept only ``tm``."""
    from inspect import signature

    sig = signature(BaseStrategy.on_bar)
    assert list(sig.parameters) == ["self", "tm"], (
        f"on_bar signature must be (self, tm); got {list(sig.parameters)}"
    )


def test_monthly_frames_do_not_start_before_backtest_start() -> None:
    clock = MagicMock()
    clock.iter_frames.return_value = [
        datetime.date(2023, 12, 29),
        datetime.date(2024, 1, 31),
        datetime.date(2024, 2, 29),
    ]
    runner = BacktestRunner(clock=clock)

    frames = runner._iter_backtest_frames(
        datetime.date(2024, 1, 2), datetime.date(2024, 3, 31), FrameType.MONTH
    )

    assert frames == [datetime.date(2024, 1, 31), datetime.date(2024, 2, 29)]


def test_clamp_end_date_to_market_data_limits_range(monkeypatch):
    """回测结束日期超过行情数据覆盖范围时应收敛到最后有数据的交易日。"""
    monkeypatch.setattr(
        "quantide.service.runner.daily_bars",
        type("Store", (), {"end": datetime.date(2024, 1, 5)}),
    )
    monkeypatch.setattr(
        "quantide.service.runner.calendar",
        type(
            "Calendar",
            (),
            {
                "floor": staticmethod(lambda d, frame: d),
                "ceiling": staticmethod(lambda d, frame: d),
            },
        ),
    )

    runner = BacktestRunner()
    start, end = runner._align_backtest_dates(datetime.date(2024, 1, 2), datetime.date(2024, 1, 10))

    assert start == datetime.date(2024, 1, 2)
    assert end == datetime.date(2024, 1, 5)


def test_clamp_end_date_keeps_range_within_market_data(monkeypatch):
    """行情数据覆盖到更晚时不应修改回测区间。"""
    monkeypatch.setattr(
        "quantide.service.runner.daily_bars",
        type("Store", (), {"end": datetime.date(2024, 2, 1)}),
    )
    monkeypatch.setattr(
        "quantide.service.runner.calendar",
        type(
            "Calendar",
            (),
            {
                "floor": staticmethod(lambda d, frame: d),
                "ceiling": staticmethod(lambda d, frame: d),
            },
        ),
    )

    runner = BacktestRunner()
    start, end = runner._align_backtest_dates(datetime.date(2024, 1, 2), datetime.date(2024, 1, 10))

    assert end == datetime.date(2024, 1, 10)


def test_backtest_broker_receives_fee_params_from_config(monkeypatch):
    """回测配置的费率参数必须透传给 broker。"""
    captured = {}

    class _FakeBroker:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr("quantide.service.runner.BacktestBroker", _FakeBroker)
    monkeypatch.setattr("quantide.service.runner.record_backtest_log", lambda **kwargs: None)
    monkeypatch.setattr(
        "quantide.service.runner.calendar",
        type(
            "Calendar",
            (),
            {
                "replace_time": staticmethod(
                    lambda d, h, m: datetime.datetime(d.year, d.month, d.day, h, m)
                ),
                "day_shift": staticmethod(lambda d, n: d),
            },
        ),
    )

    class _Strategy:
        __name__ = "FeeStrategy"

        def __init__(self, broker, config):
            self.broker = broker
            self.config = config

        @staticmethod
        def default_config():
            return {}

    runner = BacktestRunner()
    runner._init_backtest(
        strategy_cls=_Strategy,
        config={
            "commission": 0.0002,
            "stamp_duty": 0.001,
            "transfer_fee": 0.00002,
            "min_commission": 3.0,
        },
        start_date=datetime.date(2024, 1, 2),
        end_date=datetime.date(2024, 1, 10),
        frame_type=FrameType.DAY,
        initial_cash=1000000,
        portfolio_id="fee-pf",
        db_path=None,
        save_logs=False,
    )

    assert captured["commission"] == pytest.approx(0.0002)
    assert captured["stamp_duty"] == pytest.approx(0.001)
    assert captured["transfer_fee"] == pytest.approx(0.00002)
    assert captured["min_commission"] == pytest.approx(3.0)
    assert "commission" in captured["desc"]
    assert "0.0002" in captured["desc"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config",
    [
        {"fill_mode": "cheat_on_close"},
        {"cheat_on_close": True},
    ],
)
async def test_n1_backtest_runner_rejects_30m_cheat_on_close_from_config(monkeypatch, config):
    """N-1: BacktestRunner.run must reject 30m + cheat_on_close from config."""
    monkeypatch.setattr(
        "quantide.service.data_coverage.validate_minute_backtest_coverage", lambda *a, **k: None
    )

    class _Strat30m(SimpleStrategy):
        BAR_INTERVAL = "30m"

    mock_clock = MagicMock()
    mock_clock.iter_frames.return_value = []
    with (
        patch("quantide.service.runner.record_backtest_log"),
        patch("quantide.service.runner.calendar") as mock_calendar,
        patch("quantide.service.runner.BacktestBroker") as mock_broker,
        patch("quantide.service.runner.daily_bars"),
        patch("quantide.service.runner.db"),
        patch("quantide.service.runner.metrics"),
    ):
        mock_calendar.ceiling.return_value = datetime.date(2024, 1, 2)
        mock_calendar.floor.return_value = datetime.date(2024, 1, 2)
        mock_calendar.is_trade_day.return_value = True
        mock_calendar.first_min_frame.return_value = datetime.datetime(2024, 1, 2, 10, 0)
        mock_calendar.last_min_frame.return_value = datetime.datetime(2024, 1, 2, 15, 0)
        mock_calendar.replace_time.side_effect = lambda d, h, m: datetime.datetime(
            d.year, d.month, d.day, h, m
        )
        mock_broker.return_value.stop_backtest = AsyncMock()
        mock_broker.return_value.positions = {}

        with pytest.raises(
            ValueError, match="30 分钟策略暂不支持收盘价成交（cheat_on_close），计划 v0.6"
        ):
            await BacktestRunner(clock=mock_clock).run(
                _Strat30m,
                config,
                datetime.date(2024, 1, 2),
                datetime.date(2024, 1, 2),
                frame_type=FrameType.MIN30,
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("attr", ["cheat_on_close", "fill_mode"])
async def test_n1_backtest_runner_rejects_30m_cheat_on_close_from_class(monkeypatch, attr):
    """N-1: BacktestRunner.run must reject 30m strategy classes declaring cheat_on_close."""
    monkeypatch.setattr(
        "quantide.service.data_coverage.validate_minute_backtest_coverage", lambda *a, **k: None
    )

    attrs: dict[str, object] = {"BAR_INTERVAL": "30m"}
    attrs[attr] = True if attr == "cheat_on_close" else "cheat_on_close"
    _Cheat30m = type("Cheat30m", (SimpleStrategy,), attrs)

    mock_clock = MagicMock()
    mock_clock.iter_frames.return_value = []
    with (
        patch("quantide.service.runner.record_backtest_log"),
        patch("quantide.service.runner.calendar") as mock_calendar,
        patch("quantide.service.runner.BacktestBroker") as mock_broker,
        patch("quantide.service.runner.daily_bars"),
        patch("quantide.service.runner.db"),
        patch("quantide.service.runner.metrics"),
    ):
        mock_calendar.ceiling.return_value = datetime.date(2024, 1, 2)
        mock_calendar.floor.return_value = datetime.date(2024, 1, 2)
        mock_calendar.is_trade_day.return_value = True
        mock_calendar.first_min_frame.return_value = datetime.datetime(2024, 1, 2, 10, 0)
        mock_calendar.last_min_frame.return_value = datetime.datetime(2024, 1, 2, 15, 0)
        mock_calendar.replace_time.side_effect = lambda d, h, m: datetime.datetime(
            d.year, d.month, d.day, h, m
        )
        mock_broker.return_value.stop_backtest = AsyncMock()
        mock_broker.return_value.positions = {}

        with pytest.raises(
            ValueError, match="30 分钟策略暂不支持收盘价成交（cheat_on_close），计划 v0.6"
        ):
            await BacktestRunner(clock=mock_clock).run(
                _Cheat30m,
                {},
                datetime.date(2024, 1, 2),
                datetime.date(2024, 1, 2),
                frame_type=FrameType.MIN30,
            )
