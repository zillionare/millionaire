import datetime
import inspect
import json
import threading
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, cast

import polars as pl
from loguru import logger

from quantide.config.settings import get_cheat_on_close_lead_minutes
from quantide.core.enums import FrameType
from quantide.core.errors import (
    MarketLimitRejection,
    NoDataForMatch,
    RiskStrategyNotBacktestable,
    TradingHaltedError,
)
from quantide.core.intervals import normalize_interval
from quantide.core.order_execution import BROKER_ORDER_METHODS, next_session_positions
from quantide.core.ports import ClockPort
from quantide.core.ports.broker import ExecutionResult
from quantide.core.runtime.clock_bridge import BacktestClockAdapter
from quantide.core.strategy import BaseStrategy, RiskStrategy, Strategy
from quantide.data.models.calendar import calendar
from quantide.data.models.daily_bars import daily_bars
from quantide.data.models.minute_bars import minute_bars
from quantide.data.sqlite import db
from quantide.service.backtest_broker import BacktestBroker
from quantide.service.backtest_fill_prices import missing_daily_quote
from quantide.service.backtest_logs import record_backtest_log
from quantide.service.backtest_params import resolve_fee_config
from quantide.service.metrics import metrics
from quantide.service.risk_programs import (
    ALLOW_SAME_BAR_REPURCHASE_KEY,
    RISK_PROGRAMS_KEY,
    build_backtest_risk_overlay,
    normalize_risk_programs,
)


async def _await_overlay(result: Any) -> None:
    """Support both synchronous and asynchronous risk overlay adapters."""
    if inspect.isawaitable(result):
        await result


class _BacktestNextOpenBrokerProxy:
    """Queue host strategy orders until the following daily bar opens."""

    _ORDER_METHODS = BROKER_ORDER_METHODS

    def __init__(
        self,
        broker: BacktestBroker,
        mark_next_open: bool = False,
        *,
        fill_at_open: bool | None = None,
    ) -> None:
        self._broker = broker
        #: Minute (30m) runs mark the order as a next-open fill.
        self._mark_next_open = mark_next_open
        # A missing session is fatal; a single unquoted asset is not tradable.
        self._fill_at_open = mark_next_open if fill_at_open is None else fill_at_open
        self.pending: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def __getattr__(self, item: str) -> Any:
        if item == "positions" and self._fill_at_open and not self._mark_next_open:
            return next_session_positions(self._broker.positions)
        return getattr(self._broker, item)

    def __getattribute__(self, item: str) -> Any:
        if item in object.__getattribute__(self, "_ORDER_METHODS"):

            async def queued(*args: Any, **kwargs: Any) -> ExecutionResult:
                object.__getattribute__(self, "pending").append((item, args, kwargs))
                return ExecutionResult.empty()

            return queued
        return object.__getattribute__(self, item)

    def _missing_quote_reason(self, asset: str, day: datetime.date) -> str:
        if self._mark_next_open:
            return "30m next_open 目标桶缺失"
        if self._fill_at_open and missing_daily_quote(self._broker, asset, day):
            return "当日无个股报价，请检查该股行情或停牌记录"
        return ""

    async def flush(
        self,
        order_time: datetime.datetime,
        *,
        match_time: datetime.datetime | None = None,
    ) -> None:
        """Submit queued orders at ``order_time``.

        ``order_time`` is the instant the order becomes executable (the open of
        the following bar).  ``match_time`` is the *closing label* of the bar
        whose open supplies the fill price; the two differ by one bucket for
        30m frames, and reading the price with ``order_time`` would select the
        previous bucket's close instead of the new bucket's open.
        """
        pending = list(self.pending)
        self.pending.clear()
        for method_name, args, kwargs in pending:
            call_kwargs = dict(kwargs)
            # Replace any forwarded order_time=None with the actual execution instant.
            call_kwargs["order_time"] = order_time
            # Price and mark the holding at the open, never at the later close.
            if object.__getattribute__(self, "_fill_at_open"):
                call_kwargs["fill_timing"] = "next_open"
            if match_time is not None and match_time != order_time:
                call_kwargs["match_time"] = match_time
            try:
                await getattr(self._broker, method_name)(*args, **call_kwargs)
            except MarketLimitRejection:
                # Matching already logged the refusal and persisted a rejected order.
                # Only this order failed; keep processing the rest of the opening batch.
                continue
            except TradingHaltedError as exc:
                self._broker._log(
                    "WARNING", f"{exc.security} 暂停交易，跳过该笔委托", dt=order_time
                )
            except NoDataForMatch as exc:
                asset = str(exc.args[0])
                reason = self._missing_quote_reason(asset, order_time.date())
                if not reason:
                    raise
                self._broker._log(
                    "WARNING", f"{asset} {reason}，放弃该笔委托: {method_name}", dt=order_time
                )


@dataclass(frozen=True)
class _PreparedBacktest:
    """One trusted run's resolved plan plus its fully initialised components."""

    plan: Any
    config: dict[str, Any]
    start_date: datetime.date
    end_date: datetime.date
    benchmark: str
    portfolio_id: str
    broker: BacktestBroker
    strategy: BaseStrategy


class BacktestRunner:
    """回测运行器，负责管理回测的生命周期和时间循环。"""

    def __init__(
        self,
        clock: ClockPort | None = None,
        *,
        broker_class: type[BacktestBroker] | None = None,
    ) -> None:
        """初始化回测运行器.

        Args:
            clock: 时钟端口实现。
            broker_class: 要实例化的回测 Broker 类；默认 ``BacktestBroker``。
                审计/风洞可以传入一个只观察、不改撮合语义的子类，而不必在
                运行时改写共享类的属性。
        """
        self._clock = clock or BacktestClockAdapter()
        self._stop_event = threading.Event()
        #: Resolved per run so a caller (or a test) that replaces the module
        #: ``BacktestBroker`` still gets its replacement.
        self._broker_class = broker_class

    def stop(self) -> None:
        """Request interruption at the next replay boundary."""
        self._stop_event.set()

    @staticmethod
    def strategy_interval(strategy_cls: type[Strategy]) -> str:
        """Return the immutable interval declared by a strategy class."""
        declared = getattr(strategy_cls, "BAR_INTERVAL", None)
        if not isinstance(declared, str):
            declared = None
        if declared is None:
            declared = getattr(strategy_cls, "bar_interval", None)
            if not isinstance(declared, str):
                declared = None
        if declared is None:
            defaults = getattr(strategy_cls, "default_config", None)
            values = defaults() if callable(defaults) else {}
            declared = values.get("bar_interval", "1d") if isinstance(values, dict) else "1d"
        raw = str(declared).strip()
        interval = normalize_interval(raw)
        if interval == "1m":
            raise ValueError("1m minute bars are not supported; 1M means monthly")
        if interval not in {"1d", "30m", "1M"}:
            raise ValueError(f"策略声明了不支持的 bar_interval: {raw!r}")
        return interval

    @classmethod
    def validate_strategy_interval(
        cls,
        strategy_cls: type[Strategy],
        config: dict[str, Any] | None,
        frame_type: FrameType | str,
    ) -> str:
        expected = cls.strategy_interval(strategy_cls)
        supplied = (config or {}).get("bar_interval")
        supplied_text = str(supplied).strip() if supplied is not None else ""
        supplied_norm = normalize_interval(supplied_text)
        if supplied is not None and supplied_norm != expected:
            raise ValueError(
                f"bar_interval override {supplied!r} conflicts with strategy interval {expected!r}"
            )
        actual_raw = (
            frame_type.value if isinstance(frame_type, FrameType) else str(frame_type).strip()
        )
        actual = normalize_interval(actual_raw)
        if actual != expected:
            # A few legacy tests use a callable mock as the strategy factory
            # and exercise the pre-v0.2 1m runner.  There is no declaration to
            # validate in that path; real strategy classes are strict below.
            if not inspect.isclass(strategy_cls) and actual not in {"1d", "30m"}:
                return expected
            raise ValueError(f"回测周期 {actual!r} conflicts with strategy interval {expected!r}")
        return expected

    @staticmethod
    def _resolve_cheat_on_close(strategy_cls: type[BaseStrategy], config: dict[str, Any]) -> bool:
        """从 config / 类属性解析 cheat_on_close. config 优先."""
        if "cheat_on_close" in config:
            return bool(config["cheat_on_close"])
        return bool(getattr(strategy_cls, "cheat_on_close", False))

    @staticmethod
    def _resolve_cheat_on_close_time(
        cheat: bool, day: datetime.date | None = None
    ) -> tuple[int, int]:
        """Return the decision instant: ``close - n`` when cheating, else 09:30 (D-47)."""
        if not cheat:
            return (9, 30)
        from quantide.service.execution_clock import cheat_on_close_decision_time

        moment = cheat_on_close_decision_time(
            get_cheat_on_close_lead_minutes(), calendar=calendar, day=day
        )
        return (moment.hour, moment.minute)

    @classmethod
    def _resolve_fill_timing(
        cls,
        strategy_cls: type[BaseStrategy],
        config: dict[str, Any],
        day: datetime.date | None = None,
    ) -> tuple[str, bool, tuple[int, int]]:
        """解析成交时点（与仿真/实盘/影子共用同一份解析结果）。

        返回值分别为旧接口的成交标签、是否收盘撮合、以及策略 bar 的时刻。
        ``auction_close``/``close`` 已合并为同一个 ``cheat_on_close`` 计划
        （D-47）：决策时点 = 收盘前 n 分钟。旧配置的 ``fill_timing``、
        ``cheat_on_close`` 及策略类属性仍可读取。
        """
        from quantide.service.backtest_options import resolve_execution

        plan = resolve_execution(config, strategy_cls)
        if plan.mode == "next_open":
            return "next_open", False, (9, 30)
        if day is None:
            return "cheat_on_close", True, plan.decision_time
        from quantide.service.execution_clock import cheat_on_close_decision_time

        moment = cheat_on_close_decision_time(plan.lead_minutes, calendar=calendar, day=day)
        return "cheat_on_close", True, (moment.hour, moment.minute)

    def _align_backtest_dates(
        self,
        start_date: datetime.date,
        end_date: datetime.date,
        frame_type: FrameType = FrameType.DAY,
    ) -> tuple[datetime.date, datetime.date]:
        """对齐回测起止日期到交易日。

        Args:
            start_date: 回测开始日期
            end_date: 回测结束日期

        Returns:
            tuple[datetime.date, datetime.date]: 对齐后的起止日期
        """
        start_date = calendar.ceiling(start_date, FrameType.DAY)
        end_date = calendar.floor(end_date, FrameType.DAY)
        if start_date > end_date:
            raise ValueError(f"回测开始日期 {start_date} 不能晚于结束日期 {end_date}")
        if frame_type == FrameType.MIN30:
            # The 30m feed has its own coverage and must not silently inherit a
            # shorter daily range (or turn into a daily backtest).
            return start_date, end_date
        return start_date, self._clamp_end_date_to_market_data(end_date, start_date)

    @staticmethod
    def _clamp_end_date_to_market_data(
        end_date: datetime.date,
        start_date: datetime.date,
    ) -> datetime.date:
        """把回测结束日期收敛到行情数据覆盖的最后交易日。

        行情数据滞后时，最后一根 bar 没有行情，卖出/清仓会因为拿不到
        撮合价而失败，因此这里提前收敛，避免回测在收尾阶段报错。

        Args:
            end_date: 对齐后的回测结束日期。
            start_date: 对齐后的回测开始日期。

        Returns:
            datetime.date: 收敛后的结束日期。
        """
        # Fixture/custom feeds may expose only the range-read API.  Without an
        # explicit end marker there is no safe clamp to apply, so retain the
        # caller's validated date range and let the feed drive availability.
        last_data_date = getattr(daily_bars, "end", None)
        if not isinstance(last_data_date, datetime.date) or end_date <= last_data_date:
            return end_date
        clamped = calendar.floor(last_data_date, FrameType.DAY)
        if clamped < start_date:
            raise ValueError(f"行情数据仅覆盖到 {last_data_date}，无法回测 {start_date} 之后的区间")
        logger.warning(
            "回测结束日期 {} 超出行情数据范围，已收敛到 {}（请更新行情数据后重跑）",
            end_date,
            clamped,
        )
        return clamped

    def _init_backtest(
        self,
        strategy_cls: type[BaseStrategy],
        config: dict[str, Any],
        start_date: datetime.date,
        end_date: datetime.date,
        frame_type: FrameType,
        initial_cash: float,
        portfolio_id: str | None,
        db_path: str | None,
        save_logs: bool,
        benchmark: str = "",
        *,
        plan: Any | None = None,
    ) -> tuple[str, BacktestBroker, BaseStrategy]:
        """初始化回测环境，包括 Broker、Strategy 和数据库。

        Args:
            strategy_cls: 策略类
            config: 策略配置
            start_date: 回测开始日期
            end_date: 回测结束日期
            frame_type: 回测周期类型
            initial_cash: 初始资金
            portfolio_id: 组合 ID，如果为 None 则自动生成
            db_path: 数据库路径，如果为 None 则使用默认路径
            save_logs: 是否同步写入回测日志文件。

        Returns:
            tuple: (portfolio_id, broker, strategy)
        """
        if portfolio_id is None:
            portfolio_id = uuid.uuid4().hex

        # Initialize DB if provided (e.g. for multi-process isolation with :memory:)
        if db_path:
            db.init(db_path)

        # 1. Init Broker
        fees = resolve_fee_config(config)
        broker = (self._broker_class or BacktestBroker)(
            bt_start=start_date,
            bt_end=end_date,
            portfolio_id=portfolio_id,
            data_feed=daily_bars,  # type: ignore
            minute_bars=minute_bars if frame_type == FrameType.MIN30 else None,
            principal=initial_cash,
            commission=fees["commission"],
            stamp_duty=fees["stamp_duty"],
            min_commission=fees["min_commission"],
            transfer_fee=fees["transfer_fee"],
            match_level="day" if frame_type in {FrameType.DAY, FrameType.MONTH} else "minute",
            portfolio_name=strategy_cls.__name__,
            desc=json.dumps(
                {"config": dict(config or {}), "benchmark": str(benchmark or "")},
                ensure_ascii=False,
            ),
            save_logs=save_logs,
            risk_overlay=(
                build_backtest_risk_overlay(strategy_cls, config, frame_type)
                if RISK_PROGRAMS_KEY in config
                else None
            ),
            auction_epsilon=fees["auction_epsilon"],
            slippage=fees["slippage"],
            allow_same_bar_repurchase=bool(config.get(ALLOW_SAME_BAR_REPURCHASE_KEY, True)),
        )

        # Use patched logger
        self.logger = logger.bind(runner="BacktestRunner", portfolio_id=portfolio_id)
        self.logger.info(f"Starting backtest for {strategy_cls.__name__} ({portfolio_id})")
        record_backtest_log(
            portfolio_id=portfolio_id,
            level="INFO",
            source="runner",
            message=(
                f"开始回测：策略={strategy_cls.__name__}，区间={start_date}~{end_date}，"
                f"周期={frame_type.value}，初始资金={initial_cash:.2f}"
            ),
            dt=calendar.replace_time(start_date, 9, 0),
            extra={"interval": frame_type.value, "initial_cash": initial_cash},
            save_to_file=save_logs,
        )

        # 2. Init Strategy
        strategy = self._build_strategy(strategy_cls, broker, config, plan)
        strategy.interval = frame_type.value
        # Risk overlays need the same immutable interval as the host strategy;
        # they must not infer 30m from the broker's daily accounting feed.
        broker.interval = frame_type.value

        return portfolio_id, broker, strategy

    @staticmethod
    def _build_strategy(
        strategy_cls: type[BaseStrategy],
        broker: BacktestBroker,
        config: dict[str, Any],
        plan: Any | None,
    ) -> BaseStrategy:
        """Construct the strategy, passing the trusted plan only where accepted.

        ``LightGBM30mStrategy`` takes an ``execution=`` plan so construction and
        frame replay read one contract.  Other classes must keep their original
        signature, so the keyword is never sent to them.
        """
        from quantide.service.backtest_options import accepts_trusted_backtest_plan

        if plan is not None and accepts_trusted_backtest_plan(strategy_cls):
            return cast(BaseStrategy, cast(Any, strategy_cls)(broker, config, execution=plan))
        return strategy_cls(broker, config)

    async def _handle_day_switch(
        self,
        strategy: BaseStrategy,
        broker: BacktestBroker,
        current_date: datetime.date,
        last_trade_day: datetime.date | None,
    ) -> datetime.date:
        """处理日间切换逻辑（收盘和开盘）。

        Args:
            strategy: 策略实例
            broker: Broker 实例
            current_date: 当前交易日
            last_trade_day: 上一个交易日

        Returns:
            datetime.date: 更新后的 last_trade_day (即 current_date)
        """
        if last_trade_day is None or current_date != last_trade_day:
            # Close previous day if exists
            if last_trade_day is not None:
                close_tm = calendar.replace_time(last_trade_day, 15, 30)
                # Settle the finished session at its raw close before the real
                # close callback reads positions; the following clock move
                # re-settles idempotently rather than duplicating the write.
                broker.mark_session_close(last_trade_day)
                self._clock.set_now(close_tm)
                broker.set_clock(close_tm)
                strategy._current_time = close_tm
                await strategy.on_day_close(close_tm)

            # Open new day
            open_tm = calendar.replace_time(current_date, 9, 30)
            self._clock.set_now(open_tm)
            broker.set_clock(open_tm)
            strategy._current_time = open_tm
            await strategy.on_day_open(open_tm)

            return current_date
        return last_trade_day

    @staticmethod
    def _benchmark_returns(
        benchmark: Any,
        start_date: datetime.date,
        end_date: datetime.date,
    ) -> pl.DataFrame | None:
        """读取本地比较基准日线并计算收益率；未设置或不可用时返回 None。"""
        from quantide.service.benchmarks import benchmark_returns_frame

        returns, _ = benchmark_returns_frame(str(benchmark or ""), start_date, end_date)
        return returns

    def _resolve_day_signal_date(
        self,
        current_date: datetime.date,
        bar_tm: datetime.datetime,
    ) -> datetime.date:
        """返回日线策略在当前时间点可见的最新完整交易日。

        日线回测的交易信号在开盘时生成，因此此时只能使用上一交易日
        已经完整收盘的数据，避免“看到当天收盘价后又按当天收盘价成交”的前视偏差。

        Args:
            current_date: 当前交易日。
            bar_tm: 当前 bar 的触发时间。

        Returns:
            可用于生成信号的最近完整交易日。
        """
        if bar_tm.time() <= datetime.time(9, 30):
            return calendar.day_shift(current_date, -1)
        return current_date

    def _get_bar_quote(
        self,
        broker: BacktestBroker,
        current_date: datetime.date,
        bar_tm: datetime.datetime,
        config: dict[str, Any],
        frame_type: FrameType,
    ) -> dict[str, Any]:
        """获取当前 Bar 的行情快照。

        Args:
            broker: Broker 实例
            current_date: 当前日期
            bar_tm: 当前 Bar 时间
            config: 策略配置
            frame_type: 当前 Bar 的周期类型

        Returns:
            Dict[str, Any]: 行情快照字典
        """
        quote = {}
        if frame_type == FrameType.DAY:
            universe = config.get("universe", [])
            assets = list(set(list(broker.positions.keys()) + universe))

            if assets:
                quote_date = self._resolve_day_signal_date(current_date, bar_tm)
                df = daily_bars.get_bars_in_range(quote_date, quote_date, assets)
                if not df.is_empty():
                    for row in df.iter_rows(named=True):
                        quote[row["asset"]] = {
                            "lastPrice": row["close"],
                            "volume": row["volume"],
                        }
        else:
            # TODO: Implement minute bar quote fetching
            pass
        return quote

    def _prepare_run_inputs(
        self,
        strategy_cls: type[BaseStrategy],
        config: dict[str, Any],
        start_date: datetime.date,
        end_date: datetime.date,
        frame_type: FrameType,
        benchmark: str | None,
        *,
        plan: Any | None = None,
    ) -> tuple[dict[str, Any], datetime.date, datetime.date, str]:
        from quantide.service.backtest_params import normalize_fee_keys
        from quantide.service.benchmarks import normalize_benchmark
        from quantide.service.data_coverage import (
            validate_backtest_coverage,
            validate_minute_backtest_coverage,
        )

        raw_config = normalize_fee_keys(dict(config or {}))
        resolved = normalize_benchmark(
            raw_config.pop("benchmark", "") if benchmark is None else benchmark
        )
        normalized = self._normalized_run_config(strategy_cls, raw_config, frame_type, plan=plan)
        start_date, end_date = self._align_backtest_dates(start_date, end_date, frame_type)
        validate_backtest_coverage(start_date, end_date, config=normalized)
        if frame_type == FrameType.MIN30:
            validate_minute_backtest_coverage(start_date, end_date, config=normalized)
        return normalized, start_date, end_date, resolved

    async def run(
        self,
        strategy_cls: type[BaseStrategy],
        config: dict[str, Any],
        start_date: datetime.date,
        end_date: datetime.date,
        frame_type: FrameType = FrameType.DAY,
        initial_cash: float = 1_000_000,
        portfolio_id: str | None = None,
        db_path: str | None = None,
        save_logs: bool = False,
        benchmark: str | None = None,
    ) -> dict[str, Any]:
        """Run the strategy through setup, clock replay, closing and metrics calculation."""
        prepared = self._prepare_backtest_run(
            strategy_cls,
            config,
            start_date,
            end_date,
            frame_type,
            initial_cash,
            portfolio_id,
            db_path,
            save_logs,
            benchmark,
        )
        try:
            await prepared.strategy.init()
            await prepared.strategy.on_start()
            await self._run_clock_frames(
                prepared.strategy,
                prepared.broker,
                strategy_cls,
                prepared.config,
                prepared.start_date,
                prepared.end_date,
                frame_type,
                plan=prepared.plan,
            )
            await prepared.broker.stop_backtest()
        except Exception as exc:
            self.logger.exception("Backtest failed: {}", exc)
            self._record_run_log(
                prepared.portfolio_id,
                prepared.strategy,
                prepared.broker,
                "ERROR",
                f"回测失败：{exc}",
                save_logs,
            )
            raise
        finally:
            await prepared.strategy.on_stop()
        self.logger.info(f"Backtest finished: {prepared.portfolio_id}")
        self._record_run_log(
            prepared.portfolio_id,
            prepared.strategy,
            prepared.broker,
            "INFO",
            f"回测结束：portfolio_id={prepared.portfolio_id}",
            save_logs,
        )
        metrics = self._run_metrics(
            prepared.portfolio_id,
            prepared.config,
            prepared.start_date,
            prepared.end_date,
            benchmark=prepared.benchmark,
        )
        metrics["universe_diagnostics"] = getattr(prepared.strategy, "_universe_diagnostics", {})
        metrics["model_ref"] = str(getattr(prepared.strategy, "_model_ref", "") or "")
        return metrics

    def _prepare_backtest_run(
        self,
        strategy_cls: type[BaseStrategy],
        config: dict[str, Any],
        start_date: datetime.date,
        end_date: datetime.date,
        frame_type: FrameType,
        initial_cash: float,
        portfolio_id: str | None,
        db_path: str | None,
        save_logs: bool,
        benchmark: str | None,
    ) -> _PreparedBacktest:
        """Resolve the one trusted plan, then prepare and initialise the run."""
        from quantide.service.backtest_options import resolve_backtest_execution

        # The trusted backtest entry resolves one plan and hands it to both
        # strategy construction and the frame replay.  Only the exact built-in
        # 30m strategy can receive a close plan here; every other caller still
        # goes through ``resolve_execution``'s public guard.
        plan = resolve_backtest_execution(config, strategy_cls, frame_type.value)
        config, start_date, end_date, benchmark = self._prepare_run_inputs(
            strategy_cls, config, start_date, end_date, frame_type, benchmark, plan=plan
        )
        portfolio_id, broker, strategy = self._init_backtest(
            strategy_cls,
            config,
            start_date,
            end_date,
            frame_type,
            initial_cash,
            portfolio_id,
            db_path,
            save_logs,
            benchmark=benchmark,
            plan=plan,
        )
        return _PreparedBacktest(
            plan=plan,
            config=config,
            start_date=start_date,
            end_date=end_date,
            benchmark=benchmark,
            portfolio_id=portfolio_id,
            broker=broker,
            strategy=strategy,
        )

    def _normalized_run_config(
        self,
        strategy_cls: type[BaseStrategy],
        config: dict[str, Any],
        frame_type: FrameType,
        *,
        plan: Any | None = None,
    ) -> dict[str, Any]:
        from quantide.service.backtest_options import resolve_execution_for_interval

        if inspect.isclass(strategy_cls) and issubclass(strategy_cls, RiskStrategy):
            raise RiskStrategyNotBacktestable(getattr(strategy_cls, "__name__", ""))
        self.validate_strategy_interval(strategy_cls, config, frame_type)
        if plan is None:
            # Only the trusted ``run`` entry may hand in the admitted plan; a
            # direct helper call still goes through the public guard.
            resolve_execution_for_interval(config, strategy_cls, frame_type.value)
        if RISK_PROGRAMS_KEY in config:
            config = dict(config)
            config[RISK_PROGRAMS_KEY] = normalize_risk_programs(
                config.get(RISK_PROGRAMS_KEY),
                host_strategy_cls=strategy_cls,
                frame_type=frame_type,
            )
            config.setdefault(ALLOW_SAME_BAR_REPURCHASE_KEY, True)
        return config

    def _iter_backtest_frames(
        self, start_date: datetime.date, end_date: datetime.date, frame_type: FrameType
    ) -> Iterable[datetime.date | datetime.datetime]:
        if frame_type in {
            FrameType.MIN1,
            FrameType.MIN5,
            FrameType.MIN15,
            FrameType.MIN30,
            FrameType.MIN60,
        }:
            # ``first_min_frame`` floors a non-trading start (for example the
            # 2024-01-01 holiday) to the previous session, which then replays
            # bars before ``bt_start`` and raises ``ClockBeforeStart`` (1002).
            # Start from the first session on/after the requested date.
            first_day = (
                start_date
                if calendar.is_trade_day(start_date)
                else calendar.day_shift(start_date, 1)
            )
            return self._clock.iter_frames(
                calendar.first_min_frame(first_day, frame_type),
                calendar.last_min_frame(end_date, frame_type),
                frame_type,
            )
        frames = self._clock.iter_frames(start_date, end_date, frame_type)
        if frame_type is FrameType.MONTH:
            return [
                frame
                for frame in frames
                if (frame.date() if isinstance(frame, datetime.datetime) else frame) >= start_date
            ]
        return frames

    def _next_open_settings(
        self,
        strategy_cls: type[BaseStrategy],
        config: dict[str, Any],
        frame_type: FrameType,
        broker: BacktestBroker,
        plan: Any | None = None,
    ) -> tuple[_BacktestNextOpenBrokerProxy | None, tuple[int, int]]:
        from quantide.service.backtest_options import resolve_execution

        plan = plan or resolve_execution(config, strategy_cls)
        enabled = frame_type in {FrameType.DAY, FrameType.MIN30} and plan.queued and plan.explicit
        proxy = (
            _BacktestNextOpenBrokerProxy(
                broker,
                mark_next_open=frame_type == FrameType.MIN30,
                fill_at_open=plan.mode == "next_open",
            )
            if enabled
            else None
        )
        cheat_tm = (9, 30) if plan.mode == "next_open" else plan.decision_time
        self.logger.info(f"回测成交时点: {plan.variant}")
        return proxy, cheat_tm

    @staticmethod
    def _resolve_frame_bar_time(
        tm: datetime.date | datetime.datetime,
        frame_type: FrameType,
        plan: Any,
    ) -> datetime.datetime:
        if isinstance(tm, datetime.datetime):
            return tm
        from quantide.service.execution_clock import (
            cheat_on_close_decision_time,
            session_close_time,
        )

        if frame_type == FrameType.MONTH:
            close_tm = session_close_time(calendar, tm)
            return calendar.replace_time(tm, close_tm.hour, close_tm.minute)
        if plan.mode == "cheat_on_close":
            moment = cheat_on_close_decision_time(plan.lead_minutes, calendar=calendar, day=tm)
            return calendar.replace_time(tm, moment.hour, moment.minute)
        return calendar.replace_time(tm, 9, 30)

    async def _run_clock_frames(
        self,
        strategy: BaseStrategy,
        broker: BacktestBroker,
        strategy_cls: type[BaseStrategy],
        config: dict[str, Any],
        start_date: datetime.date,
        end_date: datetime.date,
        frame_type: FrameType,
        plan: Any | None = None,
    ) -> None:
        from quantide.service.backtest_options import resolve_execution

        plan = plan or resolve_execution(config, strategy_cls)
        proxy = self._next_open_settings(strategy_cls, config, frame_type, broker, plan)[0]
        strategy.interval = frame_type.value
        last_trade_day = None
        if frame_type == FrameType.MONTH:
            await self._run_monthly_execution(strategy, broker, config, start_date)
        for tm in self._iter_backtest_frames(start_date, end_date, frame_type):
            if self._stop_event.is_set():
                raise InterruptedError("服务停止，回测被中断；已完成的交易记录保留")
            current_date = tm.date() if isinstance(tm, datetime.datetime) else tm
            last_trade_day = await self._handle_day_switch(
                strategy, broker, current_date, last_trade_day
            )
            broker.begin_risk_overlay_cycle()
            await self._run_strategy_bar(
                strategy,
                broker,
                current_date,
                self._resolve_frame_bar_time(tm, frame_type, plan),
                config,
                frame_type,
                proxy,
            )
            last_trade_day = await self._run_monthly_next_open(
                strategy,
                broker,
                config,
                current_date,
                end_date,
                frame_type,
                last_trade_day,
            )
        await self._close_last_day(strategy, broker, last_trade_day)

    async def _close_last_day(
        self,
        strategy: BaseStrategy,
        broker: BacktestBroker,
        last_trade_day: datetime.date | None,
    ) -> None:
        if last_trade_day is None:
            return
        # The final session has no following clock switch, so settle it at its
        # raw close before the close callback and final liquidation.
        broker.mark_session_close(last_trade_day)
        close_tm = calendar.replace_time(last_trade_day, 15, 30)
        self._set_strategy_time(strategy, broker, close_tm)
        await strategy.on_day_close(close_tm)

    async def _run_monthly_next_open(
        self,
        strategy: BaseStrategy,
        broker: BacktestBroker,
        config: dict[str, Any],
        current_date: datetime.date,
        end_date: datetime.date,
        frame_type: FrameType,
        last_trade_day: datetime.date | None,
    ) -> datetime.date | None:
        if frame_type is not FrameType.MONTH:
            return last_trade_day
        execution_day = calendar.day_shift(current_date, 1)
        if execution_day > end_date:
            return last_trade_day
        await self._run_monthly_execution(strategy, broker, config, execution_day)
        return execution_day

    async def _run_monthly_execution(
        self,
        strategy: BaseStrategy,
        broker: BacktestBroker,
        config: dict[str, Any],
        day: datetime.date,
    ) -> None:
        """Run the next-open event so monthly intents execute before the next signal."""
        execution_tm = calendar.replace_time(day, 9, 30)
        await self._run_strategy_bar(
            strategy, broker, day, execution_tm, config, FrameType.MONTH, None
        )

    def _set_strategy_time(
        self, strategy: BaseStrategy, broker: BacktestBroker, moment: datetime.datetime
    ) -> None:
        self._clock.set_now(moment)
        broker.set_clock(moment)
        strategy._current_time = moment

    async def _run_strategy_bar(
        self,
        strategy: BaseStrategy,
        broker: BacktestBroker,
        current_date: datetime.date,
        bar_tm: datetime.datetime,
        config: dict[str, Any],
        frame_type: FrameType,
        proxy: _BacktestNextOpenBrokerProxy | None,
    ) -> None:
        if proxy is not None:
            if frame_type == FrameType.MIN30:
                # Calendar minute frames are bar-end labels.  The queued order
                # becomes executable at the *open* of this bucket (label minus
                # one interval), while the price must be read from the bucket
                # carrying this label.  Passing the label as ``order_time``
                # would book every next-open order half an hour late.
                await proxy.flush(bar_tm - datetime.timedelta(minutes=30), match_time=bar_tm)
            else:
                await proxy.flush(bar_tm)
                if frame_type == FrameType.DAY:
                    from quantide.service.execution_clock import session_close_time

                    close_tm = session_close_time(calendar, current_date)
                    bar_tm = calendar.replace_time(current_date, close_tm.hour, close_tm.minute)
        self._set_strategy_time(strategy, broker, bar_tm)
        self._get_bar_quote(broker, current_date, bar_tm, config, frame_type)
        overlay = frame_type in {FrameType.DAY, FrameType.MIN30}
        if overlay:
            await _await_overlay(broker.run_risk_overlay(bar_tm))
        if proxy is None:
            await strategy.on_bar(bar_tm)
        else:
            original_broker = strategy.broker
            strategy.broker = proxy
            try:
                await strategy.on_bar(bar_tm)
            finally:
                strategy.broker = original_broker
        if overlay:
            broker.sync_risk_overlay(bar_tm)
            await _await_overlay(broker.run_risk_overlay_intraday(bar_tm))

    def _record_run_log(
        self,
        portfolio_id: str,
        strategy: BaseStrategy,
        broker: BacktestBroker,
        level: str,
        message: str,
        save_logs: bool,
    ) -> None:
        record_backtest_log(
            portfolio_id=portfolio_id,
            level=level,
            source="runner",
            message=message,
            dt=strategy._current_time or broker._clock,
            save_to_file=save_logs,
        )

    def _run_metrics(
        self,
        portfolio_id: str,
        config: dict[str, Any],
        start_date: datetime.date,
        end_date: datetime.date,
        *,
        benchmark: str = "",
    ) -> dict[str, Any]:
        del config
        baseline = self._benchmark_returns(benchmark, start_date, end_date)
        try:
            stats = metrics(
                portfolio_id,
                baseline_returns=baseline,
                start=start_date,
                end=end_date,
                allow_partial=True,
            )
        except ValueError as exc:
            self.logger.warning(f"基准对齐失败，跳过超额指标: {exc}")
            stats = metrics(portfolio_id, start=start_date, end=end_date)
        return {
            "portfolio_id": portfolio_id,
            "benchmark": benchmark,
            "metrics": stats.to_dict() if stats is not None else {},
        }
