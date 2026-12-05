"""每个策略独立的任务：dry-run 影子、实际快照、模型重训。"""

from __future__ import annotations

import asyncio
import datetime
from typing import TYPE_CHECKING, Any

from loguru import logger

from quantide.core.market_time import market_now
from quantide.core.scheduler import scheduler
from quantide.data.models.calendar import calendar
from quantide.service.background import start_background
from quantide.service.model_store import model_store
from quantide.service.shadow_broker import ShadowBroker
from quantide.service.shadow_intraday import first_slot_at_or_after, intraday_shadow_runner
from quantide.service.shadow_support import build_shadow_strategy, position_snapshots
from quantide.service.strategy_signals import (
    FAILED,
    SHADOW,
    safe_record,
    safe_record_decision,
    store_for,
)
from quantide.service.strategy_tracking import bar_slot_text, tracking_store

if TYPE_CHECKING:
    from quantide.service.strategy_runtime import StrategyRuntime


def _record_signal(
    runtime: StrategyRuntime,
    strategy: Any,
    day: datetime.date,
    *,
    source: str,
    interval: str,
    error: str = "",
) -> None:
    """Persist one instance's own selection for ``day``; never merges sources."""
    store = store_for(tracking_store.path)
    if error:
        safe_record(
            store,
            runtime_id=runtime.runtime_id,
            portfolio_id=runtime.portfolio_id,
            source=source,
            slot=day.isoformat(),
            signal_date=day.isoformat(),
            status=FAILED,
            bar_interval=interval,
            strategy_id=str(getattr(runtime, "strategy_id", "") or ""),
            error=error,
        )
        return
    decision = getattr(strategy, "_decision", None)
    decided = str(decision.get("signal_date") or "") if isinstance(decision, dict) else ""
    if decided and decided != day.isoformat():
        # Never file another day's decision into this slot.
        return
    safe_record_decision(
        strategy,
        runtime_id=runtime.runtime_id,
        portfolio_id=runtime.portfolio_id,
        source=source,
        slot=day.isoformat(),
        strategy_id=str(getattr(runtime, "strategy_id", "") or ""),
        bar_interval=interval,
        store=store,
    )


def _replay_previous_shadow_session(
    self: StrategyTaskManager,
    run: dict[str, Any],
    last: str,
    previous: datetime.date,
    runtime: StrategyRuntime,
    runtime_id: str,
) -> None:
    """Replay a missed previous session before evaluating the morning strategy."""
    if run.get("dry_run_enabled", True) and last < previous.isoformat():
        shadow = None
        if self._can_replay(runtime, previous):
            shadow = self._run_shadow(runtime, previous)
        if shadow is None:
            gaps = list(run.get("gap_dates") or [])
            if previous.isoformat() not in gaps:
                gaps.append(previous.isoformat())
            tracking_store.update_run(runtime_id, gap_dates=gaps)


_EOD_HOUR = 18
_EOD_MINUTE = 45
_MORNING_HOUR = 8
_MORNING_MINUTE = 30


def _runtime_strategy_class(runtime: StrategyRuntime) -> type[Any]:
    """Load and require the persisted runtime's strategy class (R-10/Batch-3)."""
    from quantide.service.discovery import strategy_loader

    name = str(getattr(runtime, "strategy_name", "") or "")
    if not name:
        raise RuntimeError(f"运行时 {getattr(runtime, 'runtime_id', '')} 缺少策略名")
    loaded = strategy_loader.load_from_cache()
    strategy_cls = loaded.get(name) if isinstance(loaded, dict) else None
    if strategy_cls is None:
        raise RuntimeError(f"shadow 策略未加载或不存在: {name}")
    return strategy_cls


def _execution_plan(runtime: StrategyRuntime, config: dict[str, Any] | None = None) -> Any:
    """Resolve the shared execution contract for this runtime.

    A paper runtime started through the trusted entry carries its validated
    plan; scheduling and shadow work must read that same object instead of
    re-resolving through the public guard.  Every other runtime keeps the public
    resolver.
    """
    from quantide.service.backtest_options import resolve_execution

    plan = getattr(runtime, "execution_plan", None)
    if plan is not None:
        return plan
    return resolve_execution(
        config if config is not None else (runtime.config or {}),
        _runtime_strategy_class(runtime),
    )


def _attach_execution_plan(runtime: StrategyRuntime) -> Any:
    """Resolve scheduling execution plan on attach, tolerating test stubs without class."""
    from quantide.service.backtest_options import resolve_execution

    plan = getattr(runtime, "execution_plan", None)
    if plan is not None:
        return plan
    try:
        strategy_cls: type[Any] | None = _runtime_strategy_class(runtime)
    except Exception:
        strategy_cls = None
    return resolve_execution(runtime.config or {}, strategy_cls)


def _job_prefix(runtime_id: str) -> str:
    return f"strategy:{runtime_id}"


def _to_date(value: object) -> datetime.date | None:
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    return None


def _model_hash(strategy: object) -> str:
    try:
        meta = model_store.metadata(getattr(strategy, "_model_key", ""))
        return meta.model_hash if meta else ""
    except Exception:
        return ""


class StrategyTaskManager:
    """按 runtime 创建/移除 APScheduler 任务。"""

    def __init__(self) -> None:
        self._attached: set[str] = set()
        self._next_open_attached: set[str] = set()
        self._intraday_attached: set[str] = set()
        self._next_open_tasks: dict[str, asyncio.Task[Any]] = {}

    @staticmethod
    def _interval_and_slot(runtime: StrategyRuntime) -> tuple[str, str]:
        interval = str(getattr(runtime, "interval", "1d"))
        if interval != "30m":
            return interval, ""
        anchor = first_slot_at_or_after(market_now())
        return interval, bar_slot_text(anchor) if anchor is not None else ""

    def _add_base_jobs(self, runtime_id: str) -> None:
        scheduler.add_job(
            self.run_eod,
            "cron",
            hour=_EOD_HOUR,
            minute=_EOD_MINUTE,
            day_of_week="mon-fri",
            args=[runtime_id],
            id=f"{_job_prefix(runtime_id)}:eod",
            name=f"strategy tracking eod {runtime_id}",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=None,
        )
        scheduler.add_job(
            self.run_morning,
            "cron",
            hour=_MORNING_HOUR,
            minute=_MORNING_MINUTE,
            day_of_week="mon-fri",
            args=[runtime_id],
            id=f"{_job_prefix(runtime_id)}:morning",
            name=f"strategy tracking morning {runtime_id}",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=None,
        )

    def _add_intraday_job(self, runtime_id: str) -> None:
        scheduler.add_job(
            self.run_30m,
            "cron",
            hour="10-11,13-15",
            minute="0,30",
            day_of_week="mon-fri",
            args=[runtime_id],
            id=f"{_job_prefix(runtime_id)}:30m",
            name=f"strategy tracking 30m {runtime_id}",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=None,
        )
        self._intraday_attached.add(runtime_id)

    def _add_next_open_job(self, runtime_id: str) -> None:
        scheduler.add_job(
            self.run_next_open,
            "cron",
            hour=9,
            minute=25,
            day_of_week="mon-fri",
            args=[runtime_id],
            id=f"{_job_prefix(runtime_id)}:next_open",
            name=f"strategy tracking next_open {runtime_id}",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=None,
        )
        self._next_open_attached.add(runtime_id)
        # A process may restart after the 09:25 trigger. Reconcile durable
        # orders once at attach time; never invokes the strategy.
        now = datetime.datetime.now()
        if now.time() >= datetime.time(9, 25):
            self.run_next_open(runtime_id, now)

    def attach(self, runtime: StrategyRuntime) -> None:
        runtime_id = str(getattr(runtime, "runtime_id", "") or "")
        if not runtime_id:
            return
        if str(getattr(runtime, "mode", "")) not in {"paper", "live"}:
            return
        if runtime_id in self._attached:
            return
        interval, start_slot = self._interval_and_slot(runtime)
        plan = _attach_execution_plan(runtime)
        tracking_store.ensure_run(
            runtime_id,
            runtime.portfolio_id,
            backtest_id=str(getattr(runtime, "source_backtest_portfolio_id", "") or ""),
            start_date=market_now().date(),
            fill_timing=plan.variant,
            dry_run_enabled=True,
            bar_interval=interval,
            start_slot=start_slot,
        )
        self._init_shadow_state(runtime)
        try:
            self._add_base_jobs(runtime_id)
            if interval == "30m":
                self._add_intraday_job(runtime_id)
            if interval == "1d" and plan.queued:
                self._add_next_open_job(runtime_id)
        except Exception as exc:  # pragma: no cover - 调度器未启动
            logger.warning("注册策略任务失败 {}: {}", runtime_id, exc)
            return
        self._attached.add(runtime_id)

    def detach(self, runtime_id: str) -> None:
        suffixes = ["eod", "morning"]
        if runtime_id in self._intraday_attached:
            suffixes.append("30m")
        if runtime_id in self._next_open_attached:
            suffixes.append("next_open")
        for suffix in suffixes:
            try:
                job = scheduler.scheduler.get_job(f"{_job_prefix(runtime_id)}:{suffix}")
                if job is not None:
                    scheduler.scheduler.remove_job(job.id)
            except Exception:
                pass
        pending = self._next_open_tasks.pop(runtime_id, None)
        if pending is not None and not pending.done():
            pending.cancel()
        self._attached.discard(runtime_id)
        self._next_open_attached.discard(runtime_id)
        self._intraday_attached.discard(runtime_id)

    def _init_shadow_state(self, runtime: StrategyRuntime) -> None:
        if tracking_store.get_shadow_state(runtime.runtime_id) is not None:
            return
        broker = getattr(runtime, "broker", None)
        cash = float(getattr(broker, "cash", 0) or 0)
        positions = []
        try:
            raw = getattr(broker, "positions", {}) or {}
            values = raw.values() if isinstance(raw, dict) else raw
            for pos in values:
                positions.append(
                    {
                        "asset": pos.asset,
                        "shares": float(pos.shares),
                        "avail": float(pos.avail),
                        "price": float(pos.price),
                        "mv": float(pos.mv),
                    }
                )
        except Exception:
            positions = []
        tracking_store.save_shadow_state(
            runtime.runtime_id,
            runtime.portfolio_id,
            cash=cash,
            positions=positions,
        )

    def _runtime(self, runtime_id: str) -> StrategyRuntime | None:
        from quantide.service.strategy_runtime import strategy_runtime_manager

        return strategy_runtime_manager.get_runtime(runtime_id)

    def _trading_day(self, now: datetime.datetime | None = None) -> datetime.date | None:
        now = now or datetime.datetime.now()
        try:
            if not calendar.is_trade_day(now):
                return None
            return now.date()
        except Exception:
            return now.date()

    def _can_replay(self, runtime: StrategyRuntime, day: datetime.date) -> bool:
        """只有 latest 模型在该日已生效时才允许回放，避免未来函数。"""
        try:
            meta = model_store.metadata(runtime.config.get("_model_key", ""))
        except Exception:
            meta = None
        if meta is None:
            # model_key 由策略实例计算；从 spec/config 无法直接得到时，允许尝试，
            # 由策略自身的 effective_from 校验兜底。
            return True
        try:
            effective = datetime.date.fromisoformat(str(meta.effective_from))
            return effective <= day
        except Exception:
            return True

    def _actual_snapshot(self, runtime: StrategyRuntime, day: datetime.date) -> None:
        broker = getattr(runtime, "broker", None)
        if broker is None:
            return
        try:
            asset = broker.asset
            positions = position_snapshots(broker)
        except Exception as exc:
            logger.warning("实际账户快照失败 {}: {}", runtime.runtime_id, exc)
            return
        tracking_store.save_daily(
            runtime_id=runtime.runtime_id,
            portfolio_id=runtime.portfolio_id,
            day=day,
            source="actual",
            nav=float(getattr(asset, "total", 0) or 0),
            cash=float(getattr(asset, "cash", 0) or 0),
            market_value=float(getattr(asset, "market_value", 0) or 0),
            positions=positions,
        )

    @staticmethod
    def _shadow_decision_moment(plan: Any, day: datetime.date) -> datetime.datetime:
        from quantide.service.execution_clock import (
            cheat_on_close_decision_time,
            session_close_time,
        )

        # next-open decides after the bar closes; close variants decide
        # at session close - n minutes on that day's calendar.
        decision_time = (
            session_close_time(calendar, day)
            if plan.queued
            else cheat_on_close_decision_time(plan.lead_minutes, calendar=calendar, day=day)
        )
        return datetime.datetime.combine(day, decision_time)

    def _run_shadow(self, runtime: StrategyRuntime, day: datetime.date) -> dict[str, Any] | None:
        config = dict(runtime.config or {})
        try:
            strategy_cls = _runtime_strategy_class(runtime)
            plan = _execution_plan(runtime, config)
        except Exception as exc:
            logger.warning("日线 shadow 拒绝执行 {} {}: {}", runtime.runtime_id, day, exc)
            _record_signal(runtime, None, day, source=SHADOW, interval="1d", error=str(exc))
            return None
        state = tracking_store.get_shadow_state(runtime.runtime_id) or {}
        broker = ShadowBroker(
            portfolio_id=runtime.portfolio_id,
            principal=float(getattr(runtime, "principal", 0) or 0),
            config=config,
            trade_date=day,
            cash=float(state.get("cash") or 0),
            positions=list(state.get("positions") or []),
            portfolio_name=f"{runtime.portfolio_id}-dry-run",
            strategy_cls=strategy_cls,
        )
        broker.settle_t1()

        strategy = build_shadow_strategy(runtime, broker, day, config)
        if strategy is None:
            _record_signal(runtime, None, day, source=SHADOW, interval="1d", error="策略未就绪")
            return None
        try:
            if plan.queued:
                from quantide.service.strategy_runtime import NextOpenBrokerProxy

                strategy.broker = NextOpenBrokerProxy(
                    broker,
                    runtime_id=f"{runtime.runtime_id}:shadow",
                    portfolio_id=runtime.portfolio_id,
                    strategy_id=f"{getattr(runtime, 'strategy_id', '')}:shadow",
                    signal_date=day,
                )
            asyncio.run(strategy.on_bar(self._shadow_decision_moment(plan, day)))
            if getattr(strategy, "_data_missing", False):
                logger.warning("dry-run 行情缺失，记为缺口: {} {}", runtime.runtime_id, day)
                # Still record the slot so the page can show "waiting for data"
                # instead of an indistinguishable "no record".
                _record_signal(runtime, strategy, day, source=SHADOW, interval="1d")
                return None
        except Exception as exc:
            logger.exception("dry-run 运行失败 {}: {}", runtime.runtime_id, exc)
            _record_signal(runtime, None, day, source=SHADOW, interval="1d", error=str(exc))
            return None

        _record_signal(runtime, strategy, day, source=SHADOW, interval="1d")

        positions = position_snapshots(broker)
        tracking_store.save_shadow_state(
            runtime.runtime_id,
            runtime.portfolio_id,
            cash=broker.cash,
            positions=positions,
        )
        nav = broker.total_assets
        tracking_store.save_daily(
            runtime_id=runtime.runtime_id,
            portfolio_id=runtime.portfolio_id,
            day=day,
            source="dry_run",
            nav=nav,
            cash=broker.cash,
            market_value=nav - broker.cash,
            positions=positions,
            trades=broker.trades,
            model_hash=_model_hash(strategy),
        )
        return {
            "nav": nav,
            "cash": broker.cash,
            "positions": positions,
            "trades": list(broker.trades),
            "model_hash": _model_hash(strategy),
        }

    def _process_shadow_intents(self, runtime: StrategyRuntime, day: datetime.date) -> int:
        """Drain shadow next-open intents against the target day's open."""
        shadow_runtime_id = f"{runtime.runtime_id}:shadow"
        rows = tracking_store.list_next_open_intents(runtime_id=shadow_runtime_id, target_date=day)
        if not rows:
            return 0
        config = dict(runtime.config or {})
        try:
            strategy_cls = _runtime_strategy_class(runtime)
        except Exception as exc:
            logger.warning("shadow next_open 拒绝执行 {} {}: {}", runtime.runtime_id, day, exc)
            _record_signal(runtime, None, day, source=SHADOW, interval="1d", error=str(exc))
            return 0
        state = tracking_store.get_shadow_state(runtime.runtime_id) or {}
        broker = ShadowBroker(
            portfolio_id=runtime.portfolio_id,
            principal=float(getattr(runtime, "principal", 0) or 0),
            config=config,
            trade_date=day,
            cash=float(state.get("cash") or 0),
            positions=list(state.get("positions") or []),
            portfolio_name=f"{runtime.portfolio_id}-dry-run",
            strategy_cls=strategy_cls,
        )
        broker.settle_t1()
        order_time = datetime.datetime.combine(day, datetime.time(9, 25))
        for row in rows:
            try:
                kwargs = dict(row.get("kwargs") or {})
                kwargs["order_time"] = order_time
                method = getattr(broker, str(row["method"]))
                asyncio.run(method(*(row.get("args") or []), **kwargs))
                tracking_store.mark_next_open_intent(row["intent_id"], status="processed")
            except Exception as exc:
                tracking_store.mark_next_open_intent(
                    row["intent_id"], status="failed", error=str(exc)
                )
                logger.warning("shadow next_open intent 执行失败 {}: {}", row["intent_id"], exc)
        positions = [
            {
                "asset": asset,
                "shares": float(pos.shares),
                "avail": float(pos.avail),
                "price": float(pos.price),
                "mv": float(pos.mv),
            }
            for asset, pos in broker.positions.items()
        ]
        tracking_store.save_shadow_state(
            runtime.runtime_id,
            runtime.portfolio_id,
            cash=broker.cash,
            positions=positions,
        )
        tracking_store.save_daily(
            runtime_id=runtime.runtime_id,
            portfolio_id=runtime.portfolio_id,
            day=day,
            source="dry_run",
            nav=broker.total_assets,
            cash=broker.cash,
            market_value=broker.total_assets - broker.cash,
            positions=positions,
            trades=broker.trades,
        )
        return len(rows)

    def _ensure_model(self, runtime: StrategyRuntime, day: datetime.date) -> None:
        try:
            from quantide.service.discovery import strategy_loader

            strategy_cls = strategy_loader.load_from_cache().get(runtime.strategy_name)
            if strategy_cls is None:
                return
            strategy: Any = strategy_cls(runtime.broker, dict(runtime.config or {}))
            if not hasattr(strategy, "train_model_for_day"):
                return
            # 只对模型策略生效；没有模型或已到期才训练。
            if strategy._load_model_from_store(day) and not strategy._model_due(day):
                return
            strategy.train_model_for_day(day)
        except Exception as exc:
            logger.warning("模型维护失败 {}: {}", runtime.runtime_id, exc)

    def _ensure_model_effective_today(
        self, runtime: StrategyRuntime, today: datetime.date, previous: datetime.date
    ) -> None:
        """早盘兜底：只保证今天有可用模型，训练数据截止到上一交易日。"""
        try:
            from quantide.service.discovery import strategy_loader

            strategy_cls = strategy_loader.load_from_cache().get(runtime.strategy_name)
            if strategy_cls is None:
                return
            strategy: Any = strategy_cls(runtime.broker, dict(runtime.config or {}))
            if not hasattr(strategy, "train_model_for_day"):
                return
            if strategy._load_model_from_store(today) and not strategy._model_due(today):
                return
            strategy.train_model_for_day(previous)
        except Exception as exc:
            logger.warning("早盘模型兜底失败 {}: {}", runtime.runtime_id, exc)

    def run_eod(self, runtime_id: str) -> None:
        runtime = self._runtime(runtime_id)
        if runtime is None or runtime.status != "running":
            return
        day = self._trading_day()
        if day is None:
            return
        if str(getattr(runtime, "interval", "1d")) == "30m":
            self.run_30m(runtime_id)
            self._actual_snapshot(runtime, day)
            self._save_intraday_daily_summary(runtime, day)
            self._ensure_model(runtime, day)
            tracking_store.update_run(runtime_id, bar_interval="30m")
            return
        run = tracking_store.get_run(runtime_id) or {}
        shadow = None
        if run.get("dry_run_enabled", True):
            shadow = self._run_shadow(runtime, day)
        self._actual_snapshot(runtime, day)
        self._ensure_model(runtime, day)
        gaps = list(run.get("gap_dates") or [])
        if run.get("dry_run_enabled", True) and shadow is None:
            if day.isoformat() not in gaps:
                gaps.append(day.isoformat())
        try:
            fill_timing = _execution_plan(runtime).variant
        except Exception as exc:
            logger.warning("EOD shadow 策略类加载失败 {} {}: {}", runtime_id, day, exc)
            _record_signal(runtime, None, day, source=SHADOW, interval="1d", error=str(exc))
            fill_timing = str(run.get("fill_timing") or "next_open")
        tracking_store.update_run(
            runtime_id,
            last_tracking_date=day.isoformat(),
            fill_timing=fill_timing,
            gap_dates=gaps,
        )

    def run_morning(self, runtime_id: str) -> None:
        runtime = self._runtime(runtime_id)
        if runtime is None or runtime.status != "running":
            return
        day = self._trading_day()
        if day is None:
            return
        if str(getattr(runtime, "interval", "1d")) == "30m":
            self.run_30m(runtime_id)
            try:
                previous = calendar.day_shift(day, -1)
            except Exception:
                previous = day - datetime.timedelta(days=1)
            self._ensure_model_effective_today(runtime, day, previous)
            return
        try:
            plan = _execution_plan(runtime)
        except Exception as exc:
            logger.warning("早盘 shadow 拒绝执行 {} {}: {}", runtime_id, day, exc)
            _record_signal(runtime, None, day, source=SHADOW, interval="1d", error=str(exc))
            return
        if plan.queued and str(getattr(runtime, "interval", "1d")) == "1d":
            self._process_shadow_intents(runtime, day)
        run = tracking_store.get_run(runtime_id) or {}
        last = str(run.get("last_tracking_date") or "")
        try:
            previous = calendar.day_shift(day, -1)
        except Exception:
            previous = day - datetime.timedelta(days=1)
        _replay_previous_shadow_session(self, run, last, previous, runtime, runtime_id)
        self._ensure_model_effective_today(runtime, day, previous)

    def run_30m(self, runtime_id: str, now: datetime.datetime | None = None) -> None:
        """Replay every closed 30m bucket that became available since the last run."""
        runtime = self._runtime(runtime_id)
        if runtime is None or runtime.status != "running":
            return
        try:
            intraday_shadow_runner.run(runtime, now)
        except Exception as exc:
            logger.warning("30m shadow 任务失败 {}: {}", runtime_id, exc)

    def _save_intraday_daily_summary(self, runtime: StrategyRuntime, day: datetime.date) -> None:
        for source in ("dry_run", "actual"):
            bars = [
                bar
                for bar in tracking_store.list_bars(
                    runtime.runtime_id, runtime.portfolio_id, source=source, bar_interval="30m"
                )
                if str(bar["bar_slot"]).startswith(day.isoformat())
            ]
            if not bars:
                continue
            latest = bars[-1]
            trades = [trade for bar in bars for trade in bar.get("trades") or []]
            tracking_store.save_daily(
                runtime_id=runtime.runtime_id,
                portfolio_id=runtime.portfolio_id,
                day=day,
                source=source,
                nav=float(latest["nav"]),
                cash=float(latest["cash"]),
                market_value=float(latest["market_value"]),
                positions=list(latest.get("positions") or []),
                trades=trades,
                model_hash=str(latest.get("model_hash") or ""),
                bar_interval="30m",
            )

    def _clear_next_open_task(self, runtime_id: str, task: asyncio.Task[Any]) -> None:
        if self._next_open_tasks.get(runtime_id) is task:
            self._next_open_tasks.pop(runtime_id, None)

    async def _execute_next_open(self, runtime_id: str, now: datetime.datetime | None) -> int:
        from quantide.service.strategy_runtime import strategy_runtime_manager

        try:
            return await strategy_runtime_manager.process_next_open_intents(runtime_id, now)
        except Exception as exc:
            logger.warning("next_open 任务失败 {}: {}", runtime_id, exc)
            raise

    def run_next_open(
        self, runtime_id: str, now: datetime.datetime | None = None
    ) -> asyncio.Task[Any] | None:
        """Submit durable 1d intents at the next trading day's open.

        Called both synchronously from APScheduler worker threads and inside an
        active ASGI event loop when ``attach`` reconciles after 09:25.
        """
        runtime = self._runtime(runtime_id)
        if runtime is None or runtime.status != "running":
            return None
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            try:
                asyncio.run(self._execute_next_open(runtime_id, now))
            except Exception:
                pass
            return None
        existing = self._next_open_tasks.get(runtime_id)
        if existing is not None and not existing.done():
            return existing
        task = start_background(self._execute_next_open(runtime_id, now))
        if task is not None:
            self._next_open_tasks[runtime_id] = task
            task.add_done_callback(lambda done: self._clear_next_open_task(runtime_id, done))
        return task


strategy_task_manager = StrategyTaskManager()

__all__ = ["StrategyTaskManager", "strategy_task_manager"]
