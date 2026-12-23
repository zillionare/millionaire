"""One strategy's callbacks, risk checks and durable signal dispatch."""

from __future__ import annotations

import datetime
from collections.abc import Callable
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from loguru import logger

from quantide.core.order_execution import BROKER_ORDER_METHODS, stamp_submit_time
from quantide.service.minute_checkpoint import (
    checkpoint,
    model_digest,
    restore_checkpoint,
    save_checkpoint,
)
from quantide.service.runtime_quotes import RuntimeQuotes
from quantide.service.strategy_signals import (
    ACTUAL,
    FAILED,
    RETRYABLE_STATUSES,
    safe_record,
    safe_record_decision,
    store_for,
)
from quantide.service.strategy_tracking import bar_slot_text

if TYPE_CHECKING:
    from quantide.core.strategy import BaseStrategy, RiskStrategy
    from quantide.service.runtime_models import StrategyRuntime
    from quantide.service.strategy_runtime import StrategyRuntimeManager

#: Resolved execution variants that decide before the session close.
_CLOSE_TIMINGS = {"cheat_on_close"}


class CloseSubmitWindowMissed(RuntimeError):
    """The submission instant is no longer inside the same close window.

    Raised by the delegation guard *before* the real broker is called, so the
    caller can distinguish "definitely not delegated" from an unknown outcome.
    """


class _CloseWindowBroker:
    """Guard every close-window order at the actual delegation boundary.

    Three checks run before the real broker sees the call:

    1. the attempt marker is committed *before* delegation, so a crash after
       the broker accepted an order still leaves ``order_attempted=1``;
    2. the injected trading clock is read again after that marker, so a long
       computation that crosses the close cannot delegate a stale order;
    3. the same verified instant replaces the order's ``order_time``, so the
       broker records when the order actually left, not the planned callback.

    If a check fails the order is refused outright.  ``delegated`` counts calls
    that actually reached the real broker, which lets the caller tell a
    verified non-submission from an unknown/partially submitted outcome.
    """

    _ORDER_METHODS = BROKER_ORDER_METHODS

    def __init__(
        self,
        broker: Any,
        mark: Callable[[], bool],
        verify: Callable[[], datetime.datetime],
    ) -> None:
        self._broker = broker
        self._mark = mark
        self._verify = verify
        self._marked = False
        self.delegated = 0
        self.missed: CloseSubmitWindowMissed | None = None

    def __getattr__(self, item: str) -> Any:
        return getattr(self._broker, item)

    def _record_attempt(self) -> None:
        if self._marked:
            return
        if not self._mark():
            raise RuntimeError("无法持久化收盘委托领取凭据，拒绝下单")
        self._marked = True

    def __getattribute__(self, item: str) -> Any:
        if item in object.__getattribute__(self, "_ORDER_METHODS"):

            async def guarded(*args: Any, **kwargs: Any) -> Any:
                object.__getattribute__(self, "_record_attempt")()
                # Re-read the clock after the durable marker: the tick-time
                # check cannot protect a submission that finishes later.
                try:
                    submit_now = object.__getattribute__(self, "_verify")()
                except CloseSubmitWindowMissed as exc:
                    object.__getattribute__(self, "__dict__")["missed"] = exc
                    raise
                object.__getattribute__(self, "__dict__")["delegated"] += 1
                args, kwargs = stamp_submit_time(args, kwargs, submit_now)
                return await getattr(object.__getattribute__(self, "_broker"), item)(
                    *args, **kwargs
                )

            return guarded
        return object.__getattribute__(self, item)


def fill_timing(strategy_cls: type[Any], config: dict[str, Any] | None) -> str:
    """Return the resolved execution variant for this session.

    Paper and live sessions must read the same contract as the backtest engine,
    so this delegates to :func:`quantide.service.backtest_options.resolve_execution`
    instead of reading ``fill_timing`` on its own.
    """
    from quantide.service.backtest_options import resolve_execution

    return resolve_execution(config, strategy_cls).variant


def execution_plan(strategy_cls: type[Any], config: dict[str, Any] | None) -> Any:
    """Return the resolved execution plan shared by every trading path."""
    from quantide.service.backtest_options import resolve_execution

    return resolve_execution(config, strategy_cls)


class StrategySession:
    """Keep per-session state out of the runtime manager's scheduling loop."""

    def __init__(
        self,
        manager: StrategyRuntimeManager,
        runtime: StrategyRuntime,
        strategy: BaseStrategy,
        risks: list[RiskStrategy],
        broker: Any,
        interval: str,
        timing: str,
        proxies: tuple[Callable[..., Any], Callable[..., Any]],
        *,
        clock: Any = None,
    ) -> None:
        self.manager = manager
        self.quotes = RuntimeQuotes(manager, runtime, interval)
        self.runtime = runtime
        self.strategy = strategy
        self.risks = risks
        self.broker = broker
        self.interval = interval
        self.timing = str(timing or "").strip().lower()
        self.queued = self.timing in {"next_open", "open"}
        self.daily_proxy, self.bar_proxy = proxies
        #: Optional isolated trading clock (``ClockPort`` or callable).  When
        #: absent the manager's runtime clock is used; when neither exists a
        #: close-window delegation is refused rather than freezing the callback.
        self._clock = clock
        self.risk_day: datetime.date | None = None
        self.last_bar: datetime.datetime | None = None
        self._actual_trade_mark = 0
        self.last_decision = self._load_decision()
        #: Last trading day whose close-window decision was concluded.  Loaded
        #: from the runtime spec so a restart cannot re-run/send it.
        self.close_day = self._load_close_day()

    def _load_close_day(self) -> datetime.date | None:
        with self.manager._lock:
            saved = (self.manager._runtime_specs.get(self.runtime.runtime_id) or {}).get(
                "last_close_decision_date", ""
            )
        try:
            return datetime.date.fromisoformat(saved) if saved else None
        except ValueError:
            return None

    def _persist_close_day(self, day: datetime.date) -> None:
        with self.manager._lock:
            spec = self.manager._runtime_specs.get(self.runtime.runtime_id)
            if spec is not None:
                spec["last_close_decision_date"] = day.isoformat()
                save = getattr(self.manager, "_save_specs", None)
                if callable(save):
                    save()

    def _load_decision(self) -> datetime.date | None:
        with self.manager._lock:
            saved = (self.manager._runtime_specs.get(self.runtime.runtime_id) or {}).get(
                "last_decision_date", ""
            )
        try:
            return datetime.date.fromisoformat(saved) if saved else None
        except ValueError:
            return None

    async def start(self) -> None:
        """Initialize the host before the selected risk programs."""
        self.quotes.refresh()
        for strategy in [self.strategy, *self.risks]:
            await strategy.init()
            await strategy.on_start()

    async def stop(self) -> None:
        """Give every strategy an opportunity to release its own resources."""
        self.quotes.close()
        self.quotes.release_clock()
        for strategy in [*self.risks, self.strategy]:
            try:
                await strategy.on_stop()
            except Exception:
                logger.exception("策略停止回调失败")

    async def tick(self, now: datetime.datetime) -> None:
        """Run risk checks before dispatching a new host signal."""
        self.quotes.refresh()
        if self.interval == "30m" and hasattr(self.strategy, "_last_retrain_slot"):
            restore_checkpoint(
                self.manager.tracking_store, self.runtime.runtime_id, "actual", self.strategy, now
            )
        if hasattr(self.runtime.broker, "set_clock"):
            self.runtime.broker.set_clock(now)
        self.strategy._current_time = now
        if not self.quotes.factors_ready():
            if datetime.time(9, 25) <= now.time() <= datetime.time(15):
                self.manager._sync_strategy_data_alarm(self.runtime, True)
            return
        await self._check_risk(now)
        if self.interval == "30m":
            await self._minute_signal(now)
        elif self.interval == "1M":
            await self._run_direct(now)
        elif self.interval.lower() == "1d" and self.timing in _CLOSE_TIMINGS:
            if not self.quotes.live_quotes_fresh(now):
                alarm = getattr(self.manager, "_sync_strategy_data_alarm", None)
                if callable(alarm):
                    alarm(self.runtime, True)
                return
            await self._daily_close_window_signal(now)
        elif self.queued:
            if self.runtime.mode == "paper":
                await self.manager.process_next_open_intents(self.runtime.runtime_id, now)
            await self._daily_signal(now)
        else:
            await self._run_direct(now)
        window = getattr(self.strategy, "_in_decision_window", None)
        if window is None or window(now):
            self.manager._sync_strategy_data_alarm(
                self.runtime, bool(getattr(self.strategy, "_data_missing", False))
            )

    async def _run_direct(self, now: datetime.datetime) -> None:
        """Call ``on_bar`` in-process, keeping any failure signal but re-raising."""
        try:
            await self.strategy.on_bar(now)
        except Exception as exc:
            # Only a decision this call actually published is recorded; the slot
            # is not known on this path, so no ``failed`` slot is invented.
            self._record_actual_signal(error=exc)
            raise
        self._record_actual_signal()

    async def _check_risk(self, now: datetime.datetime) -> None:
        if self.risks and self.risk_day != now.date():
            if self.risk_day is not None:
                for strategy in self.risks:
                    await strategy.on_day_close(now)
            for strategy in self.risks:
                await strategy.on_day_open(now)
            self.risk_day = now.date()
        for strategy in self.risks:
            await strategy.on_check(self.broker.positions, now)

    def _proxy(self, proxy_type: Callable[..., Any], **boundary: Any) -> Any:
        return proxy_type(
            self.broker,
            store=self.manager.tracking_store,
            runtime_id=self.runtime.runtime_id,
            portfolio_id=self.runtime.portfolio_id,
            strategy_id=self.runtime.strategy_id,
            **boundary,
        )

    async def _dispatch(self, tm: datetime.datetime, proxy: Any) -> None:
        original = self.strategy.broker
        self.strategy.broker = proxy
        try:
            self.strategy._current_time = tm
            await self.strategy.on_bar(tm)
        finally:
            self.strategy.broker = original

    def _signal_already_processed(self, completed: datetime.datetime) -> bool:
        store = self.manager.tracking_store
        slot = bar_slot_text(completed)
        if store.get_bar(self.runtime.runtime_id, slot, source="actual") is not None:
            # A factual bar snapshot alone is not a finished decision: a slot
            # that is still waiting for data or failed must be retried.
            return not self._signal_retryable(slot)
        run = store.get_run(self.runtime.runtime_id) or {}
        previous = str(run.get("last_signal_slot") or "")
        return bool(previous and previous >= slot)

    def _signal_retryable(self, slot: str) -> bool:
        try:
            signal = store_for(self.manager.tracking_store.path).get(
                self.runtime.runtime_id,
                source="actual",
                slot=slot,
                bar_interval=self.interval,
            )
        except Exception as exc:  # noqa: BLE001 - a diagnostic read must not decide trading
            logger.warning("选股信号查询失败 {}: {}", self.runtime.runtime_id, exc)
            return False
        return signal is not None and signal.status in RETRYABLE_STATUSES

    def _mark_late_missing(self, completed: datetime.datetime, now: datetime.datetime) -> bool:
        from quantide.service.shadow_intraday import latest_closed_session_slot

        latest = latest_closed_session_slot(now)
        if latest is None or completed >= latest:
            return False
        store = self.manager.tracking_store
        run = store.get_run(self.runtime.runtime_id) or {}
        gaps = [str(item) for item in run.get("gap_slots") or []]
        slot = bar_slot_text(completed)
        if slot not in gaps:
            gaps.append(slot)
        store.update_run(self.runtime.runtime_id, gap_slots=gaps)
        return True

    async def _minute_signal(self, now: datetime.datetime) -> None:
        completed = self.manager._latest_completed_30m_bar(now)
        if self.queued:
            await self.manager.process_next_open_30m_intents(self.runtime.runtime_id, now)
        if self.timing in _CLOSE_TIMINGS:
            # A 30m close decision runs once, inside [close − n, close); it never
            # waits for the 15:00 boundary and never re-sends after it.
            await self._close_window_signal(now, completed)
            return
        if completed is None or completed == self.last_bar:
            return
        if self._signal_already_processed(completed):
            self.last_bar = completed
            return
        if self._mark_late_missing(completed, now):
            self.last_bar = completed
            return
        slot = bar_slot_text(completed)
        signal_date = completed.date().isoformat()
        await self._bar_on_bar(completed, slot=slot, signal_date=signal_date)
        # Retried waiting slots may gain fills; concluded slots were filtered above.
        self._record_actual_bar(completed, write_once=False)
        self._record_actual_signal(slot=slot, signal_date=signal_date)
        decision = getattr(self.strategy, "_decision", None)
        status = str(decision.get("status") or "") if isinstance(decision, dict) else ""
        if status in RETRYABLE_STATUSES:
            # Retry until a successful decision upgrades this slot.
            return
        self.manager.tracking_store.update_run(self.runtime.runtime_id, last_signal_slot=slot)
        self.last_bar = completed

    def _close_lead_minutes(self) -> int:
        """Resolve ``n`` for this session's close window."""
        from quantide.service.backtest_options import resolve_lead_minutes

        return resolve_lead_minutes(getattr(self.runtime, "config", None), type(self.strategy))

    def _trading_clock_now(self) -> datetime.datetime:
        """Read the injectable trading clock; a missing clock is not usable.

        Production always has ``RuntimeContext.clock`` (a wall clock); tests may
        inject a virtual clock.  Falling back to the callback instant would
        assume time stood still during a long computation, so a missing or
        unreadable clock is a hard refusal rather than a silent freeze.
        """
        clock = self._clock
        if clock is None:
            runtime = getattr(self.manager, "_runtime", None)
            clock = getattr(runtime, "clock", None)
        if clock is None:
            raise RuntimeError("交易时钟缺失，无法校验委托时刻")
        reader = getattr(clock, "now", None)
        if not callable(reader):
            if not callable(clock):
                raise TypeError("交易时钟既没有 now() 也不可调用")
            reader = clock
        value = reader()
        if not isinstance(value, datetime.datetime):
            raise TypeError(f"交易时钟返回了非时间值: {type(value).__name__}")
        return value

    @staticmethod
    def _exchange_naive(value: datetime.datetime) -> datetime.datetime:
        """Return exchange-local naive time for the boundary comparison."""
        if value.tzinfo is None:
            return value
        from quantide.config.settings import DEFAULT_TIMEZONE

        return value.astimezone(DEFAULT_TIMEZONE).replace(tzinfo=None)

    def _verify_close_submit(
        self, day: datetime.date, callback: datetime.datetime
    ) -> datetime.datetime:
        """Re-check the same-day close boundary at the delegation instant.

        The scheduler tick can start inside the window and finish after the
        close.  This runs *after* the durable attempt marker and *before* the
        real broker, so a stale submission never leaves the process.  It
        returns the verified instant, which becomes the order's ``order_time``.
        """
        from quantide.service.execution_clock import session_close_time

        try:
            submit_now = self._trading_clock_now()
        except Exception as exc:  # noqa: BLE001 - untrusted time must not submit
            raise CloseSubmitWindowMissed(f"交易时钟不可用，拒绝下传: {exc}") from exc
        submit_now = self._exchange_naive(submit_now)
        callback_naive = self._exchange_naive(callback)
        close_at = datetime.datetime.combine(day, session_close_time(None, day))
        if submit_now < callback_naive:
            raise CloseSubmitWindowMissed(
                "交易时钟回退（回调 "
                f"{callback_naive.isoformat()}，提交 {submit_now.isoformat()}），拒绝下传"
            )
        if submit_now.date() != day:
            raise CloseSubmitWindowMissed(
                f"委托已跨日（交易日 {day.isoformat()}，提交 {submit_now.isoformat()}），拒绝下传"
            )
        if submit_now >= close_at:
            raise CloseSubmitWindowMissed(
                f"委托已越过收盘 {close_at:%H:%M:%S}（提交 {submit_now.isoformat()}），拒绝下传"
            )
        return submit_now

    def _resolve_close_window(self, now: datetime.datetime) -> Any:
        from quantide.service.close_decision import resolve_close_decision

        return resolve_close_decision(
            now,
            interval=self.interval,
            execution_mode=self.timing,
            lead_minutes=self._close_lead_minutes(),
            backtest=False,
        )

    def _record_closed_snapshot(
        self, completed: datetime.datetime | None, now: datetime.datetime
    ) -> None:
        """Keep the factual per-slot account snapshot while the decision waits."""
        if completed is None or completed == self.last_bar:
            return
        if self._mark_late_missing(completed, now):
            self.last_bar = completed
            return
        self._record_actual_bar(completed, write_once=False)
        self.last_bar = completed

    def _conclude_close_day(self, day: datetime.date) -> None:
        self.close_day = day
        try:
            self._persist_close_day(day)
        except Exception as exc:  # noqa: BLE001 - persistence is diagnostic here
            logger.warning("收盘决策去重日期保存失败 {}: {}", self.runtime.runtime_id, exc)

    def _handle_missed_close_window(
        self, day: datetime.date, decision: Any, *, slot: str | None = None
    ) -> None:
        """Close out a missed window, reconciling any uncertain earlier claim."""
        slot = slot or bar_slot_text(decision.data_bar)
        try:
            claim = self.manager.tracking_store.get_close_window_claim(
                self.runtime.runtime_id, day.isoformat()
            )
        except Exception as exc:  # noqa: BLE001 - unknown state must not submit
            logger.warning(
                "收盘领取状态读取失败 {} {}: {}", self.runtime.runtime_id, day.isoformat(), exc
            )
            self._block_close_day(day)
            return
        if claim is not None:
            status = str(claim.get("status") or "")
            if status == "claimed":
                if self._adopt_concluded_slot(day, slot):
                    return
                self._mark_needs_reconciliation(
                    day,
                    slot,
                    reason="收盘窗口已错过且上次领取未结论，委托结果未知，需人工对账",
                )
                return
            if status == "needs_reconciliation":
                self._block_close_day(day)
                return
        self._conclude_close_day(day)
        logger.warning(
            "收盘决策窗口已错过 {} {}（计划 {}），本次不补发",
            self.runtime.runtime_id,
            day.isoformat(),
            decision.planned_time.isoformat(),
        )

    def _block_close_day(self, day: datetime.date) -> None:
        """Stop this session for the day while leaving the outcome unverified.

        The durable claim (``needs_reconciliation``) is the cross-process
        barrier; this only suppresses further ticks in the current session.
        """
        self.close_day = day

    def _claim_close_window(self, day: datetime.date, slot: str) -> dict[str, Any] | None:
        """Take the durable per-runtime/day barrier before any order can run."""
        store = self.manager.tracking_store
        try:
            claim = store.claim_close_window(self.runtime.runtime_id, day.isoformat(), slot=slot)
        except Exception as exc:  # noqa: BLE001 - no claim means no submission
            logger.warning(
                "收盘决策领取失败 {} {}: {}，本次不进入委托",
                self.runtime.runtime_id,
                day.isoformat(),
                exc,
            )
            return None
        if claim is not None:
            return claim
        return self._handle_existing_close_claim(day, slot)

    def _handle_existing_close_claim(self, day: datetime.date, slot: str) -> dict[str, Any] | None:
        store = self.manager.tracking_store
        try:
            existing = store.get_close_window_claim(self.runtime.runtime_id, day.isoformat())
        except Exception as exc:  # noqa: BLE001 - unknown state must not submit
            logger.warning(
                "收盘决策领取状态读取失败 {} {}: {}，本次不进入委托",
                self.runtime.runtime_id,
                day.isoformat(),
                exc,
            )
            return None
        if existing is None:
            return None
        status = str(existing.get("status") or "")
        if status == "completed":
            self._conclude_close_day(day)
            return None
        if status == "no_order":
            # Either another owner re-took the released row or the release
            # itself was not durable; neither case may submit here.
            return None
        if status == "needs_reconciliation":
            # A terminal signal written after the reconciliation marker proves
            # the decision itself concluded; adopt it instead of blocking
            # forever.  Without one, the order outcome stays unknown.
            if self._adopt_concluded_slot(day, str(existing.get("slot") or slot)):
                return None
            self._block_close_day(day)
            logger.warning(
                "30m 收盘委托仍待核对 {} {}，拒绝自动重发",
                self.runtime.runtime_id,
                day.isoformat(),
            )
            return None
        # status == "claimed": a previous process stopped without an outcome.
        # A terminal signal proves the decision finished before the crash, so
        # adopt it; otherwise the order outcome is genuinely unknown.
        if self._adopt_concluded_slot(day, str(existing.get("slot") or slot)):
            return None
        self._mark_needs_reconciliation(
            day,
            slot,
            reason="上次收盘决策已领取但未结论，委托结果未知，需人工对账",
        )
        return None

    def _adopt_concluded_slot(self, day: datetime.date, slot: str) -> bool:
        """Finish a claim whose slot already has a terminal signal.

        The signal is written before the claim is concluded, so a crash between
        the two leaves ``claimed`` plus a terminal signal: the decision did
        finish and must not be rerun.
        """
        if not slot or not self._close_slot_concluded(slot):
            return False
        self._finish_close_claim(day, "completed")
        self._conclude_close_day(day)
        self.manager.tracking_store.update_run(self.runtime.runtime_id, last_signal_slot=slot)
        return True

    def _close_attempted(self, day: datetime.date) -> bool:
        """Whether an order call was durably attempted for this close day."""
        try:
            claim = self.manager.tracking_store.get_close_window_claim(
                self.runtime.runtime_id, day.isoformat()
            )
        except Exception:  # noqa: BLE001 - unknown must be treated as attempted
            return True
        return bool(claim and claim.get("order_attempted"))

    def _finish_close_claim(self, day: datetime.date, status: str, detail: str = "") -> None:
        try:
            self.manager.tracking_store.finish_close_window(
                self.runtime.runtime_id, day.isoformat(), status=status, detail=detail
            )
        except Exception as exc:  # noqa: BLE001 - a failed write stays claimed
            logger.warning(
                "收盘决策领取状态保存失败 {} {}: {}",
                self.runtime.runtime_id,
                day.isoformat(),
                exc,
            )

    def _record_close_reconcile_signal(self, slot: str, signal_date: str, detail: str) -> None:
        try:
            store = store_for(self.manager.tracking_store.path)
            safe_record(
                store,
                runtime_id=self.runtime.runtime_id,
                portfolio_id=self.runtime.portfolio_id,
                source=ACTUAL,
                slot=slot,
                signal_date=signal_date,
                status=FAILED,
                bar_interval=self.interval,
                strategy_id=str(getattr(self.runtime, "strategy_id", "") or ""),
                error=detail,
            )
        except Exception as exc:  # noqa: BLE001 - diagnostics must not break trading
            logger.warning("收盘待核对信号记录失败 {}: {}", self.runtime.runtime_id, exc)

    def _mark_close_submit_missed(
        self, day: datetime.date, slot: str, exc: CloseSubmitWindowMissed
    ) -> None:
        """Record a proven non-submission as an explicit close-window miss.

        The guard refused the order before the real broker saw it, so this is
        not an unknown outcome and must not be reconciled as one.  A decision
        the strategy published before the refusal would otherwise look like a
        normal completed slot, so the durable record is replaced by a
        distinguishable failure that carries the miss reason.
        """
        detail = str(exc)
        self._finish_close_claim(day, "completed", f"未下传: {detail}")
        self._record_close_miss_signal(slot, day.isoformat(), detail)
        self._conclude_close_day(day)
        logger.warning(
            "30m 收盘决策已错过委托边界 {} {}: {}",
            self.runtime.runtime_id,
            day.isoformat(),
            detail,
        )

    def _record_close_miss_signal(self, slot: str, signal_date: str, detail: str) -> None:
        try:
            store = store_for(self.manager.tracking_store.path)
            store.record(
                runtime_id=self.runtime.runtime_id,
                portfolio_id=self.runtime.portfolio_id,
                source=ACTUAL,
                slot=slot,
                signal_date=signal_date,
                status=FAILED,
                bar_interval=self.interval,
                strategy_id=str(getattr(self.runtime, "strategy_id", "") or ""),
                error=f"收盘委托边界已错过，未下传: {detail}"[:500],
            )
        except Exception as exc:  # noqa: BLE001 - diagnostics must not break trading
            logger.warning("收盘错过信号记录失败 {}: {}", self.runtime.runtime_id, exc)

    def _mark_needs_reconciliation(self, day: datetime.date, slot: str, *, reason: str) -> None:
        """Persist the uncertain outcome and stop; never claim success/failure."""
        self._finish_close_claim(day, "needs_reconciliation", reason)
        self._record_close_reconcile_signal(slot, day.isoformat(), reason)
        self._block_close_day(day)
        logger.warning(
            "30m 收盘委托待核对 {} {}: {}",
            self.runtime.runtime_id,
            day.isoformat(),
            reason,
        )

    async def _daily_close_window_signal(self, now: datetime.datetime) -> None:
        """Run a daily close decision while live quotes are available.

        Daily ``cheat_on_close`` follows the same durable claim and delegation
        guard as the admitted 30m path.  The strategy remains responsible for
        deciding whether its live panel is complete.  A retryable
        ``awaiting_data`` result releases the claim for another tick in the
        window, while a submitted order or terminal decision closes the day.
        """
        day = now.date()
        if self.close_day == day:
            return
        from quantide.service.execution_clock import (
            cheat_on_close_decision_time,
            session_close_time,
        )

        naive = self._exchange_naive(now)
        close_at = datetime.datetime.combine(day, session_close_time(None, day))
        planned_at = datetime.datetime.combine(
            day,
            cheat_on_close_decision_time(self._close_lead_minutes(), day=day),
        )
        slot = day.isoformat()
        if naive >= close_at:
            self._handle_missed_close_window(
                day,
                SimpleNamespace(planned_time=planned_at, data_bar=close_at),
                slot=slot,
            )
            return
        if naive < planned_at:
            return
        claim = self._claim_close_window(day, slot)
        if claim is None:
            return
        if self._adopt_concluded_slot(day, slot):
            return
        original = self.strategy.broker
        guard = _CloseWindowBroker(
            original,
            lambda: self.manager.tracking_store.mark_close_window_order_attempt(
                self.runtime.runtime_id, day.isoformat()
            ),
            lambda: self._verify_close_submit(day, now),
        )
        self.strategy.broker = guard
        signal_date = day.isoformat()
        try:
            self.strategy._current_time = now
            await self.strategy.on_bar(now)
        except CloseSubmitWindowMissed as exc:
            self._finish_guard_refusal(day, slot, guard, exc)
            return
        except Exception as exc:
            if self._close_attempted(day):
                self._mark_needs_reconciliation(
                    day,
                    slot,
                    reason=f"收盘决策异常且已尝试委托，结果未知，需人工对账: {exc}",
                )
            else:
                self._record_actual_signal(slot=slot, signal_date=signal_date, error=exc)
                self._finish_close_claim(day, "no_order", f"异常且未尝试委托: {exc}")
            raise
        finally:
            self.strategy.broker = original
        if guard.missed is not None:
            self._finish_guard_refusal(day, slot, guard, guard.missed)
            return
        self._conclude_close_outcome(day, slot, signal_date)

    async def _close_window_signal(
        self, now: datetime.datetime, completed: datetime.datetime | None
    ) -> None:
        """Run one 30m close decision per trading day, inside its window.

        A durable claim is written before ``on_bar`` can submit.  A restart that
        finds a claim without a recorded outcome marks it for reconciliation and
        never resends; only a clean return with no order attempt is released as
        ``no_order`` for an in-window retry.  A tick at or after the close is an
        explicit miss: no back-dated read, no previous bucket as a proxy, no
        post-close order.
        """
        day = now.date()
        if self.close_day == day:
            # This trading day's close decision is already concluded (or was
            # explicitly missed).  Do not re-run it and do not write a second
            # signal; the ordinary 15:00 tick still records the factual
            # snapshot, which is when the auction fills are visible.
            self._record_closed_snapshot(completed, now)
            return
        if completed is None:
            # No closed 30m bar exists for today (weekend/holiday or before the
            # session), so there is no close window to decide in.
            return
        self._record_closed_snapshot(completed, now)
        decision = self._resolve_close_window(now)
        if decision.missed_window:
            self._handle_missed_close_window(day, decision)
            return
        if not decision.decides_now:
            return
        slot = bar_slot_text(decision.data_bar)
        signal_date = decision.data_bar.date().isoformat()
        claim = self._claim_close_window(day, slot)
        if claim is None:
            return
        if self._adopt_concluded_slot(day, slot):
            return
        original = self.strategy.broker
        guard = _CloseWindowBroker(
            original,
            lambda: self.manager.tracking_store.mark_close_window_order_attempt(
                self.runtime.runtime_id, day.isoformat()
            ),
            lambda: self._verify_close_submit(day, now),
        )
        self.strategy.broker = guard
        try:
            self.strategy._current_time = now
            await self.strategy.on_bar(now)
        except CloseSubmitWindowMissed as exc:
            # The guard proved this call never reached the broker.  If an
            # earlier order in the same callback already left, the outcome is
            # partial/unknown; otherwise this is an explicit close miss.
            self._finish_guard_refusal(day, slot, guard, exc)
            return
        except Exception as exc:
            if self._close_attempted(day):
                # An order may already be at the broker: never retry.
                self._mark_needs_reconciliation(
                    day,
                    slot,
                    reason=f"收盘决策异常且已尝试委托，结果未知，需人工对账: {exc}",
                )
            else:
                self._record_actual_signal(slot=slot, signal_date=signal_date, error=exc)
                self._finish_close_claim(day, "no_order", f"异常且未尝试委托: {exc}")
            raise
        finally:
            self.strategy.broker = original
        if guard.missed is not None:
            # A strategy that swallowed the guard's exception must not be
            # recorded as a normal completion: the refused order never left.
            self._finish_guard_refusal(day, slot, guard, guard.missed)
            return
        self._conclude_close_outcome(day, slot, signal_date)

    def _finish_guard_refusal(
        self,
        day: datetime.date,
        slot: str,
        guard: _CloseWindowBroker,
        exc: CloseSubmitWindowMissed,
    ) -> None:
        if guard.delegated:
            self._mark_needs_reconciliation(
                day,
                slot,
                reason=(
                    f"后续委托在收盘边界被拒，已有 {guard.delegated} 笔下传，需人工对账: {exc}"
                ),
            )
        else:
            self._mark_close_submit_missed(day, slot, exc)

    def _conclude_close_outcome(self, day: datetime.date, slot: str, signal_date: str) -> None:
        attempted = self._close_attempted(day)
        status = self._decision_status()
        if status in RETRYABLE_STATUSES:
            if attempted:
                # The strategy returned awaiting_data/failed after an order call.
                self._mark_needs_reconciliation(
                    day,
                    slot,
                    reason=f"已尝试委托但策略返回 {status}，结果未知，需人工对账",
                )
                return
            self._record_actual_signal(slot=slot, signal_date=signal_date)
            self._finish_close_claim(day, "no_order", f"未尝试委托: {status}")
            return
        self._record_actual_signal(slot=slot, signal_date=signal_date)
        self._finish_close_claim(day, "completed")
        # The close slot is still forming, so its factual snapshot is written by
        # the ordinary 15:00 closed tick (which sees the auction fills).  Only
        # the signal is concluded here.
        self._conclude_close_day(day)
        self.manager.tracking_store.update_run(self.runtime.runtime_id, last_signal_slot=slot)

    def _close_slot_concluded(self, slot: str) -> bool:
        """Whether a previous attempt already finished this close slot."""
        try:
            signal = store_for(self.manager.tracking_store.path).get(
                self.runtime.runtime_id,
                source="actual",
                slot=slot,
                bar_interval=self.interval,
            )
        except Exception as exc:  # noqa: BLE001 - a diagnostic read must not decide trading
            logger.warning("收盘槽位信号查询失败 {}: {}", self.runtime.runtime_id, exc)
            return False
        return signal is not None and signal.status not in RETRYABLE_STATUSES

    def _decision_status(self) -> str:
        decision = getattr(self.strategy, "_decision", None)
        return str(decision.get("status") or "") if isinstance(decision, dict) else ""

    async def _bar_on_bar(
        self, completed: datetime.datetime, *, slot: str, signal_date: str
    ) -> None:
        """Run one closed bar's ``on_bar``; keep its failure signal, then raise."""
        try:
            if self.queued:
                await self._dispatch(completed, self._proxy(self.bar_proxy, signal_bar=completed))
            else:
                self.strategy._current_time = completed
                await self.strategy.on_bar(completed)
        except Exception as exc:
            # A published decision is kept (an order failure is not a selection
            # failure); a known slot with no decision is recorded as failed.
            self._record_actual_signal(slot=slot, signal_date=signal_date, error=exc)
            raise

    def _previous_actual_trade_ids(self, runtime_id: str) -> set[str]:
        rows = self.manager.tracking_store.list_bars(runtime_id, source="actual", limit=-1)
        return {
            str(trade.get("tid") or "")
            for row in rows
            for trade in row.get("trades") or []
            if trade.get("tid")
        }

    @staticmethod
    def _fill_payload(
        trade: Any, completed: datetime.datetime, seen: set[str]
    ) -> dict[str, Any] | None:
        moment = getattr(trade, "tm", None)
        if isinstance(moment, datetime.datetime):
            if moment.tzinfo is not None:
                moment = moment.astimezone(datetime.timezone(datetime.timedelta(hours=8)))
                moment = moment.replace(tzinfo=None)
            if moment > completed:
                return None
        payload = trade.to_dict() if hasattr(trade, "to_dict") else dict(trade)
        tid = str(payload.get("tid") or "")
        return None if tid and tid in seen else payload

    def _actual_fills(self, broker: Any, completed: datetime.datetime) -> list[dict[str, Any]]:
        query = getattr(broker, "query_trades", None)
        raw = query() if callable(query) else list(getattr(broker, "trades", []) or [])
        seen = self._previous_actual_trade_ids(self.runtime.runtime_id)
        run = self.manager.tracking_store.get_run(self.runtime.runtime_id) or {}
        try:
            start_date = datetime.date.fromisoformat(str(run.get("start_date") or ""))
        except ValueError:
            start_date = None
        fills = [self._fill_payload(trade, completed, seen) for trade in raw]
        return [
            fill
            for fill in fills
            if fill is not None
            and (
                start_date is None
                or not isinstance(fill.get("tm"), (str, datetime.datetime))
                or str(fill.get("tm"))[:10] >= start_date.isoformat()
            )
        ]

    def _record_actual_bar(self, completed: datetime.datetime, *, write_once: bool = True) -> None:
        """Persist a factual bar; waiting slots remain updatable until decided."""
        broker = getattr(self, "broker", None)
        if broker is None:
            return
        slot_text = bar_slot_text(completed)
        store = self.manager.tracking_store
        existing = store.get_bar(self.runtime.runtime_id, slot_text, source="actual")
        if write_once and existing is not None:
            return
        try:
            asset = broker.asset
            from quantide.service.shadow_support import position_snapshots

            positions = position_snapshots(broker)
            trades = list((existing or {}).get("trades") or [])
            trades.extend(self._actual_fills(broker, completed))
            model_ref = str(getattr(self.strategy, "_model_ref", "") or "")
            model_hash = model_ref.rsplit("/", 1)[-1] if model_ref else ""
            if state := checkpoint(self.strategy):
                model_hash = model_digest(state)
                save_checkpoint(store, self.runtime.runtime_id, "actual", state)
            store.save_bar(
                runtime_id=self.runtime.runtime_id,
                portfolio_id=self.runtime.portfolio_id,
                bar_slot=slot_text,
                bar_interval="30m",
                source="actual",
                nav=float(getattr(asset, "total", 0) or 0),
                cash=float(getattr(asset, "cash", 0) or 0),
                market_value=float(getattr(asset, "market_value", 0) or 0),
                positions=positions,
                trades=trades,
                model_hash=model_hash,
                model_ref=model_ref,
                write_once=write_once,
            )
        except Exception as exc:
            logger.warning("实际 30m 快照失败 {}: {}", self.runtime.runtime_id, exc)

    async def _daily_signal(self, now: datetime.datetime) -> None:
        day = self.manager._next_open_decision_day(now)
        if day is None or day == self.last_decision:
            return
        try:
            await self._dispatch(now, self._proxy(self.daily_proxy, signal_date=day))
        except Exception as exc:
            # The closed slot is known: keep a published decision, otherwise
            # record this attempt as failed, then preserve the original raise.
            self._record_actual_signal(slot=day.isoformat(), signal_date=day.isoformat(), error=exc)
            raise
        self._record_actual_signal(slot=day.isoformat(), signal_date=day.isoformat())
        decision = getattr(self.strategy, "_decision", None)
        status = str(decision.get("status") or "") if isinstance(decision, dict) else ""
        if status in RETRYABLE_STATUSES:
            # The slot is not decided yet.  Leave ``last_decision`` untouched so
            # a later tick retries and the successful run can upgrade the record.
            return
        self.last_decision = day
        with self.manager._lock:
            spec = self.manager._runtime_specs.get(self.runtime.runtime_id)
            if spec is not None:
                spec["last_decision_date"] = day.isoformat()
                self.manager._save_specs()

    def _published_signal_date(self) -> str:
        """Return the slot date the strategy published for the current call, if any."""
        decision = getattr(self.strategy, "_decision", None)
        if not isinstance(decision, dict):
            return ""
        return str(decision.get("signal_date") or "")

    def _record_actual_signal(
        self,
        *,
        slot: str | None = None,
        signal_date: str | None = None,
        error: Exception | None = None,
    ) -> None:
        """Keep published decisions even when a subsequent order fails."""
        published = self._published_signal_date()
        resolved = signal_date or published
        if not resolved:
            # No closed slot is known and nothing was published.
            return
        if published and published != resolved:
            # The decision belongs to another slot, so it is never filed here.
            # The attempt on this known slot still genuinely failed, though.
            if error is None:
                return
            published = ""
        try:
            store = store_for(self.manager.tracking_store.path)
            self._write_actual_signal(store, slot or resolved, resolved, published, error)
        except Exception as exc:  # noqa: BLE001 - diagnostics must not break trading
            logger.warning("选股信号记录失败 {}: {}", self.runtime.runtime_id, exc)

    def _write_actual_signal(
        self,
        store: Any,
        slot: str,
        signal_date: str,
        published: str,
        error: Exception | None,
    ) -> None:
        common = {
            "runtime_id": self.runtime.runtime_id,
            "portfolio_id": self.runtime.portfolio_id,
            "source": ACTUAL,
            "slot": slot,
            "signal_date": signal_date,
            "strategy_id": str(getattr(self.runtime, "strategy_id", "") or ""),
            "bar_interval": self.interval,
        }
        if published:
            safe_record_decision(self.strategy, store=store, **common)
        elif error is not None:
            safe_record(
                store,
                status=FAILED,
                error=f"{type(error).__name__}: {error}"[:500],
                **common,
            )
