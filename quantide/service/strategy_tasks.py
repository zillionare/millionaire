"""每个策略独立的任务：dry-run 影子、实际快照、模型重训。"""

from __future__ import annotations

import asyncio
import datetime
from typing import TYPE_CHECKING, Any

from loguru import logger

from quantide.core.enums import Topics
from quantide.core.market_time import market_now
from quantide.core.message import msg_hub
from quantide.core.scheduler import scheduler
from quantide.data.models.calendar import calendar
from quantide.data.sqlite import db
from quantide.service.background import start_background
from quantide.service.daily_selection import close_moment, overnight_day
from quantide.service.data_sync import DATA_SYNC_COMPLETED_TOPIC
from quantide.service.model_store import model_store
from quantide.service.paper_open import OPEN_CONFIRMATION, confirmed_open
from quantide.service.paper_universe import prepare_paper_universe
from quantide.service.shadow_broker import ShadowBroker
from quantide.service.shadow_daily import DailyReplay
from quantide.service.shadow_intraday import first_slot_at_or_after, intraday_shadow_runner
from quantide.service.shadow_support import build_shadow_strategy, position_snapshots
from quantide.service.strategy_close_reconciliation import canonical_bars, canonicalize_row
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
        if digest := getattr(strategy, "_loaded_model_hash", ""):
            return str(digest)
        meta = model_store.metadata(getattr(strategy, "_model_key", ""))
        return meta.model_hash if meta else ""
    except Exception:
        return ""


def _close_assets(rows: tuple[dict[str, Any], ...]) -> list[str]:
    assets: set[str] = set()
    for row in rows:
        assets.update(
            str(item.get("asset"))
            for field in ("positions", "trades")
            for item in (row.get(field) or [])
            if item.get("asset")
        )
    return sorted(assets)


def _close_bars(day: datetime.date, assets: list[str]) -> dict[str, dict[str, Any]]:
    if not assets:
        return {}
    from quantide.data.models.daily_bars import daily_bars

    frame = daily_bars.get_bars_in_range(day, day, assets=assets, adjust=None, eager_mode=True)
    return canonical_bars(frame)


def _save_corrected_close_rows(
    runtime: StrategyRuntime,
    day: datetime.date,
    rows: tuple[dict[str, Any], ...],
    bars: dict[str, dict[str, Any]],
    fill_field: str,
) -> tuple[list[dict[str, Any]], float]:
    details: list[dict[str, Any]] = []
    corrected_nav: list[float] = []
    for row in rows:
        corrected, row_details, _ = canonicalize_row(
            row, bars, row.get("trades"), fill_field=fill_field
        )
        details.extend(row_details)
        corrected_nav.append(float(corrected["nav"]))
        tracking_store.save_daily(
            runtime_id=runtime.runtime_id,
            portfolio_id=runtime.portfolio_id,
            day=day,
            source=str(corrected["source"]),
            nav=float(corrected["nav"]),
            cash=float(corrected["cash"]),
            market_value=float(corrected["market_value"]),
            positions=list(corrected.get("positions") or []),
            trades=list(corrected.get("trades") or []),
            model_hash=str(corrected.get("model_hash") or ""),
            bar_interval=str(corrected.get("bar_interval") or "1d"),
        )
    return details, abs(corrected_nav[0] - corrected_nav[1]) if len(corrected_nav) == 2 else 0.0


def _record_close_event(
    runtime: StrategyRuntime,
    day: datetime.date,
    fill_field: str,
    details: list[dict[str, Any]],
    nav_gap: float,
) -> None:
    if not details and nav_gap <= 0.01:
        return
    from quantide.service.strategy_runtime import strategy_runtime_manager

    detail = (
        "；".join(
            f"{item['asset']} 成交 {item['stored_price']:.4f}，"
            f"日线{fill_field} {item['canonical_price']:.4f}"
            for item in details[:12]
        )
        or f"仿真与影子净值差 {nav_gap:.2f}"
    )
    strategy_runtime_manager.record_system_event(
        title="策略收盘价已按日线校正",
        message=(
            f"{day} 的原始成交记录已保留，跟踪净值按未复权日线{fill_field}重算。"
            f" 实盘成交可能早于收盘修正，详情：{detail}"
        ),
        severity="info",
        blocked=False,
        target_id=f"strategy-close:{runtime.runtime_id}:{day}",
        action_href=f"/strategy/metrics?runtime_id={runtime.runtime_id}",
    )


class StrategyTaskManager:
    """按 runtime 创建/移除 APScheduler 任务。"""

    def __init__(self) -> None:
        self._attached: set[str] = set()
        self._daily_events: dict[str, datetime.date] = {}
        self._next_open_attached: set[str] = set()
        self._intraday_attached: set[str] = set()
        self._next_open_tasks: dict[str, asyncio.Task[Any]] = {}
        msg_hub.subscribe(DATA_SYNC_COMPLETED_TOPIC, self._on_sync_completed)
        msg_hub.subscribe(Topics.QUOTES_ALL.value, self._on_quotes)

    @staticmethod
    def _interval_and_slot(runtime: StrategyRuntime) -> tuple[str, str]:
        interval = str(getattr(runtime, "interval", "1d"))
        if interval != "30m":
            return interval, ""
        anchor = first_slot_at_or_after(market_now())
        return interval, bar_slot_text(anchor) if anchor is not None else ""

    def _add_base_jobs(self, runtime_id: str, *, recover_open: bool = False) -> None:
        scheduler.add_job(
            self.run_morning,
            "cron",
            hour=_MORNING_HOUR,
            minute=0 if recover_open else _MORNING_MINUTE,
            day_of_week="mon-fri",
            args=[runtime_id],
            id=f"{_job_prefix(runtime_id)}:morning",
            name=f"strategy tracking morning {runtime_id}",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=None,
        )

    def _on_sync_completed(self, payload: object) -> None:
        """Run the daily shadow pass after maintenance publishes completion."""
        if not isinstance(payload, dict) or not payload.get("completed"):
            return
        now = market_now()
        daily = payload.get("stage") == "daily_bars"
        after_close = now.time() >= datetime.time(15, 30) and self._trading_day(now)
        day = now.date() if after_close else (overnight_day(now) or now.date())
        for runtime_id in tuple(self._attached):
            if not self._needs_sync(runtime_id, payload, day):
                continue
            try:
                if self._sync_runtime(runtime_id, bool(after_close)) and daily:
                    self._daily_events[runtime_id] = day
            except Exception as exc:  # pragma: no cover - callback isolation
                logger.warning("同步完成后策略任务失败 {}: {}", runtime_id, exc)

    def _sync_runtime(self, rid: str, after_close: bool) -> bool:
        if after_close:
            self.run_eod(rid)
        elif rid in self._next_open_attached:
            self.recover_daily(rid)
        else:
            return False
        return True

    def _needs_sync(self, rid: str, payload: dict[str, Any], day: datetime.date) -> bool:
        if payload.get("stage") == "daily_bars":
            return rid not in self._intraday_attached and payload.get("day") == day.isoformat()
        if payload.get("job_id") and self._daily_events.pop(rid, None) == day:
            return False
        return True

    def recover_daily(self, runtime_id: str) -> None:
        """Recover a missed close without attributing today's balances to yesterday."""
        from quantide.service.data_readiness import data_readiness_monitor

        runtime = self._runtime(runtime_id)
        if not runtime or runtime.status != "running" or runtime.mode != "paper":
            return
        if runtime_id not in self._next_open_attached:
            return
        now = market_now()
        previous = overnight_day(now)
        moment = close_moment(previous) if previous else now
        if not data_readiness_monitor.is_daily_ready(moment):
            return
        if previous:
            self._recover_shadow(runtime, previous)
        else:
            self.run_eod(runtime_id)

    def _recover_shadow(self, runtime: StrategyRuntime, previous: datetime.date) -> None:
        rid = runtime.runtime_id
        run = tracking_store.get_run(rid) or {}
        # A pre-upgrade overnight deployment may have anchored its untouched
        # shadow at T+1. Never rewind a committed shadow ledger.
        if (
            run.get("dry_run_enabled")
            and not run.get("last_tracking_date")
            and run.get("start_date") == market_now().date().isoformat()
        ):
            tracking_store.update_run(rid, start_date=previous.isoformat())
        self._replay_through(runtime, previous)

    def _on_quotes(self, payload: object) -> None:
        """Mark daily shadow holdings to each trusted realtime quote batch."""
        if not isinstance(payload, dict) or not payload:
            return
        stamp = market_now()
        for runtime_id in tuple(self._attached):
            runtime = self._runtime(runtime_id)
            if runtime is None or str(getattr(runtime, "interval", "1d")) != "1d":
                continue
            try:
                tracking_store.update_shadow_quotes(runtime_id, payload, quote_at=stamp)
            except Exception as exc:  # pragma: no cover - callback isolation
                logger.debug("影子行情估值失败 {}: {}", runtime_id, exc)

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

    def _add_next_open_job(self, runtime_id: str, *, recover_open: bool = False) -> None:
        scheduler.add_job(
            self.run_next_open,
            "cron",
            hour=9,
            minute="30-34",
            day_of_week="mon-fri",
            args=[runtime_id],
            id=f"{_job_prefix(runtime_id)}:next_open",
            name=f"strategy tracking next_open {runtime_id}",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=None,
        )
        scheduler.add_job(
            self.run_shadow_next_open,
            "cron",
            hour=9,
            minute="30-34",
            day_of_week="mon-fri",
            args=[runtime_id],
            id=f"{_job_prefix(runtime_id)}:shadow_open",
            name=f"strategy shadow open {runtime_id}",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=None,
        )
        self._next_open_attached.add(runtime_id)
        # A process may restart after the 09:30 trigger. Reconcile durable
        # orders once at attach time; never invokes the strategy.
        now = market_now()
        if recover_open and (overnight_day(now) or now.time() >= datetime.time(15)):
            scheduler.add_job(
                self.recover_daily,
                "date",
                args=[runtime_id],
                id=f"{_job_prefix(runtime_id)}:recover",
                replace_existing=True,
                misfire_grace_time=None,
            )
        if now.time() >= OPEN_CONFIRMATION:
            self.run_next_open(runtime_id, now)
            self.run_shadow_next_open(runtime_id, now)

    def attach(self, runtime: StrategyRuntime) -> None:
        runtime_id = str(getattr(runtime, "runtime_id", "") or "")
        if not runtime_id:
            return
        if str(getattr(runtime, "mode", "")) not in {"paper", "live"}:
            return
        if runtime_id in self._attached:
            return
        interval, start_slot = self._interval_and_slot(runtime)
        if interval not in {"1d", "30m"}:
            return
        plan = _attach_execution_plan(runtime)
        recover_open = interval == "1d" and plan.queued and runtime.mode == "paper"
        now = market_now()
        previous = overnight_day(now) if recover_open else None
        tracking_store.ensure_run(
            runtime_id,
            runtime.portfolio_id,
            backtest_id=str(getattr(runtime, "source_backtest_portfolio_id", "") or ""),
            start_date=previous or now.date(),
            fill_timing=plan.variant,
            dry_run_enabled=True,
            bar_interval=interval,
            start_slot=start_slot,
        )
        self._init_shadow_state(runtime)
        try:
            self._add_base_jobs(runtime_id, recover_open=recover_open)
            if interval == "30m":
                self._add_intraday_job(runtime_id)
            if interval == "1d" and plan.queued:
                self._add_next_open_job(runtime_id, recover_open=recover_open)
        except Exception as exc:  # pragma: no cover - 调度器未启动
            logger.warning("注册策略任务失败 {}: {}", runtime_id, exc)
            return
        self._attached.add(runtime_id)

    def detach(self, runtime_id: str) -> None:
        suffixes = ["morning"]
        if runtime_id in self._intraday_attached:
            suffixes.append("30m")
        if runtime_id in self._next_open_attached:
            suffixes.extend(["next_open", "shadow_open", "recover"])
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
        self._daily_events.pop(runtime_id, None)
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
        now = now or market_now()
        try:
            if not calendar.is_trade_day(now):
                return None
            return now.date()
        except Exception:
            return now.date()

    def _can_replay(self, runtime: StrategyRuntime, day: datetime.date) -> bool:
        from quantide.service.shadow_support import can_replay_model

        return can_replay_model(runtime, day, model_store)

    def _actual_snapshot(self, runtime: StrategyRuntime, day: datetime.date) -> None:
        broker = getattr(runtime, "broker", None)
        if broker is None:
            return
        try:
            from quantide.service.session_factors import record_factor_gap
            from quantide.service.sim_broker import PaperBroker

            asset = broker.asset
            port = getattr(broker, "port", broker)
            for stamp, missing in getattr(port, "factor_gaps", {}).items():
                record_factor_gap(tracking_store, runtime.portfolio_id, stamp, missing)
            if isinstance(port, PaperBroker) and not port.factors_ready(set()):
                return
            positions = position_snapshots(broker)
        except Exception as exc:
            logger.warning("实际账户快照失败 {}: {}", runtime.runtime_id, exc)
            return
        trades: list[dict[str, Any]] = []
        try:
            trade_frame = db.get_trades(day, runtime.portfolio_id)
            if trade_frame is not None and not trade_frame.is_empty():
                trades = trade_frame.to_dicts()
        except Exception as exc:
            logger.debug("实际成交明细读取失败 {}：{}", runtime.runtime_id, exc)
        values = {
            "nav": float(getattr(asset, "total", 0) or 0),
            "cash": float(getattr(asset, "cash", 0) or 0),
            "market_value": float(getattr(asset, "market_value", 0) or 0),
        }
        tracking_store.save_daily(
            runtime_id=runtime.runtime_id,
            portfolio_id=runtime.portfolio_id,
            day=day,
            source="actual",
            positions=positions,
            trades=trades,
            **values,
        )

    def _reconcile_close(self, runtime: StrategyRuntime, day: datetime.date) -> None:
        """Repair end-of-day tracking values after the raw daily bar is ready."""
        actual = tracking_store.latest_daily(runtime.runtime_id, "actual")
        shadow = tracking_store.latest_daily(runtime.runtime_id, "dry_run")
        if not actual or not shadow:
            return
        rows = (actual, shadow)
        # A delayed replay must leave a gap, never revalue yesterday's positions as today.
        if any(row["date"] != day.isoformat() for row in rows):
            return
        assets = _close_assets(rows)
        if not assets:
            return
        try:
            bars = _close_bars(day, assets)
        except Exception as exc:
            logger.warning("收盘校正读取日线失败 {} {}：{}", runtime.runtime_id, day, exc)
            return
        if not bars:
            return
        fill_mode = str((runtime.config or {}).get("fill_mode") or "next_open")
        fill_field = "open" if fill_mode == "next_open" else "close"
        differences, nav_gap = _save_corrected_close_rows(runtime, day, rows, bars, fill_field)
        _record_close_event(runtime, day, fill_field, differences, nav_gap)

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
        replay = DailyReplay(runtime, day, tracking_store)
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
        if not replay.execute_open(broker):
            return None

        strategy = build_shadow_strategy(runtime, broker, day, config)
        if strategy is None:
            _record_signal(runtime, None, day, source=SHADOW, interval="1d", error="策略未就绪")
            return None
        try:
            if plan.queued:
                from quantide.service.strategy_runtime import NextOpenBrokerProxy

                prepare_paper_universe(runtime, strategy, day)
                strategy.broker = NextOpenBrokerProxy(
                    broker,
                    runtime_id=f"{runtime.runtime_id}:shadow",
                    portfolio_id=runtime.portfolio_id,
                    strategy_id=f"{getattr(runtime, 'strategy_id', '')}:shadow",
                    signal_date=day,
                    store=replay,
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

        return replay.commit(broker, _model_hash(strategy))

    def _replay_through(self, runtime: StrategyRuntime, end: datetime.date) -> None:
        """Never advance over missing days or evaluate today's open before trading."""
        rid = runtime.runtime_id
        run = tracking_store.get_run(rid) or {}
        if not run.get("dry_run_enabled", True) or not run.get("start_date"):
            return
        last = run.get("last_tracking_date")
        start = datetime.date.fromisoformat(last or run["start_date"])
        if last:
            start += datetime.timedelta(days=1)
        while start <= end:
            if start == end or calendar.is_trade_day(start):
                if not self._can_replay(runtime, start) or self._run_shadow(runtime, start) is None:
                    self._record_daily_gap(rid, start)
                    return
            start += datetime.timedelta(days=1)

    @staticmethod
    def _record_daily_gap(rid: str, start: datetime.date) -> None:
        current = tracking_store.get_run(rid) or {}
        gaps = set(current.get("gap_dates") or [])
        if (current.get("last_tracking_date") or "") < start.isoformat():
            gaps.add(start.isoformat())
            tracking_store.update_run(rid, gap_dates=sorted(gaps))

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
        if str(getattr(runtime, "interval", "1d")) != "1d":
            return
        self._actual_snapshot(runtime, day)
        self._replay_through(runtime, day)
        self._reconcile_close(runtime, day)
        self._ensure_model(runtime, day)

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
        if str(getattr(runtime, "interval", "1d")) != "1d":
            return
        try:
            previous = calendar.day_shift(day, -1)
        except Exception:
            previous = day - datetime.timedelta(days=1)
        if runtime_id in self._next_open_attached and runtime.mode == "paper":
            self.recover_daily(runtime_id)
        else:
            self._replay_through(runtime, previous)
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

    def run_shadow_next_open(self, runtime_id: str, now: datetime.datetime | None = None) -> int:
        """Fill queued shadow intents from the confirmed continuous-session open.

        The daily bar is not available at 09:30, so this path deliberately uses
        the realtime opening print and only marks the account state.  The normal
        close replay later persists the complete daily ledger row.
        """
        try:
            current = now or market_now()
            runtime = self._runtime(runtime_id)
            rows = _shadow_open_inputs(runtime_id, runtime, current)
            if not rows or runtime is None:
                return 0
            state = tracking_store.get_shadow_state(runtime_id) or {}
            broker = _build_shadow_open_broker(runtime, state, current, rows)
            if broker is None:
                return 0
            processed = _process_shadow_open_intents(rows, broker, current)
            _save_shadow_open_state(runtime_id, runtime, state, broker, current)
            return processed
        except Exception as exc:
            logger.warning("影子 next_open 执行失败 {}: {}", runtime_id, exc)
            return 0


def _shadow_open_inputs(
    runtime_id: str, runtime: StrategyRuntime | None, current: datetime.datetime
) -> list[dict[str, Any]]:
    if current.time() < OPEN_CONFIRMATION or runtime is None:
        return []
    if runtime.status != "running" or str(getattr(runtime, "interval", "1d")) != "1d":
        return []
    return list(
        tracking_store.list_next_open_intents(
            runtime_id=f"{runtime_id}:shadow", target_date=current.date()
        )
    )


def _build_shadow_open_broker(
    runtime: StrategyRuntime,
    state: dict[str, Any],
    current: datetime.datetime,
    rows: list[dict[str, Any]],
) -> ShadowBroker | None:
    strategy_cls = _runtime_strategy_class(runtime)
    broker = ShadowBroker(
        portfolio_id=runtime.portfolio_id,
        principal=float(getattr(runtime, "principal", 0) or 0),
        config=dict(runtime.config or {}),
        trade_date=current.date(),
        cash=float(state.get("cash") or 0),
        positions=list(state.get("positions") or []),
        portfolio_name=f"{runtime.portfolio_id}-dry-run",
        strategy_cls=strategy_cls,
        execution_plan=_execution_plan(runtime),
        bar_time=current,
    )
    if not _cache_shadow_open_quotes(runtime, broker, rows, current):
        return None
    run = tracking_store.get_run(runtime.runtime_id) or {}
    last = run.get("last_tracking_date")
    missing = broker.adjust_session(datetime.date.fromisoformat(last) if last else None)
    if missing:
        return None
    broker.settle_t1()
    return broker


def _cache_shadow_open_quotes(
    runtime: StrategyRuntime,
    broker: ShadowBroker,
    rows: list[dict[str, Any]],
    current: datetime.datetime,
) -> bool:
    port = getattr(runtime.broker, "port", runtime.broker)
    read_open = getattr(port, "opening_snapshot", None)
    if not callable(read_open):
        from quantide.service.market_data_hub import market_data_hub

        def read_open(asset: str, when: datetime.datetime) -> Any:
            return confirmed_open(
                market_data_hub.snapshot([asset]).get(asset),
                when,
                require_continuous_open=True,
            )

    for row in rows:
        asset = str(row.get("args", [""])[0] if row.get("args") else "")
        snapshot = read_open(asset, current)
        if snapshot is None:
            return False
        broker._open_cache[asset] = float(snapshot.open)
        broker._price_cache[asset] = float(snapshot.price)
        broker._limit_cache[asset] = (0.0, 0.0)
    return True


def _process_shadow_open_intents(
    rows: list[dict[str, Any]], broker: ShadowBroker, current: datetime.datetime
) -> int:
    processed = 0
    for pending in rows:
        row = tracking_store.claim_next_open_intent(pending["intent_id"])
        if row is None:
            continue
        kwargs = dict(row.get("kwargs") or {})
        kwargs["order_time"] = current
        try:
            result = asyncio.run(getattr(broker, row["method"])(*(row.get("args") or []), **kwargs))
        except Exception as exc:
            tracking_store.mark_next_open_intent(row["intent_id"], status="failed", error=str(exc))
            continue
        if not getattr(result, "qt_oid", ""):
            tracking_store.mark_next_open_intent(
                row["intent_id"], status="failed", error="开盘未成交"
            )
            continue
        tracking_store.mark_next_open_intent(row["intent_id"], status="processed")
        processed += 1
    return processed


def _save_shadow_open_state(
    runtime_id: str,
    runtime: StrategyRuntime,
    state: dict[str, Any],
    broker: ShadowBroker,
    current: datetime.datetime,
) -> None:
    positions = position_snapshots(broker)
    tracking_store.save_shadow_state(
        runtime_id,
        runtime.portfolio_id,
        cash=broker.cash,
        positions=positions,
        last_bar_slot=str(state.get("last_bar_slot") or ""),
        market_value=broker.total_assets - broker.cash,
        nav=broker.total_assets,
        last_quote_at=current,
    )


strategy_task_manager = StrategyTaskManager()

__all__ = ["StrategyTaskManager", "strategy_task_manager"]
