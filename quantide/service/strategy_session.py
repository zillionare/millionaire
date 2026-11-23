"""One strategy's callbacks, risk checks and durable signal dispatch."""

from __future__ import annotations

import datetime
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from loguru import logger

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
    ) -> None:
        self.manager = manager
        self.runtime = runtime
        self.strategy = strategy
        self.risks = risks
        self.broker = broker
        self.interval = interval
        self.timing = str(timing or "").strip().lower()
        self.queued = self.timing in {"next_open", "open"}
        self.daily_proxy, self.bar_proxy = proxies
        self.risk_day: datetime.date | None = None
        self.last_bar: datetime.datetime | None = None
        self._actual_trade_mark = 0
        self.last_decision = self._load_decision()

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
        for strategy in [self.strategy, *self.risks]:
            await strategy.init()
            await strategy.on_start()

    async def stop(self) -> None:
        """Give every strategy an opportunity to release its own resources."""
        for strategy in [*self.risks, self.strategy]:
            try:
                await strategy.on_stop()
            except Exception:
                logger.exception("策略停止回调失败")

    async def tick(self, now: datetime.datetime) -> None:
        """Run risk checks before dispatching a new host signal."""
        if hasattr(self.runtime.broker, "set_clock"):
            self.runtime.broker.set_clock(now)
        self.strategy._current_time = now
        await self._check_risk(now)
        if self.interval == "30m":
            await self._minute_signal(now)
        elif self.interval == "1M":
            await self._run_direct(now)
        elif self.queued:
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
        # A slot that is still waiting for data is retried on a later tick and
        # may trade then, so its snapshot must stay updatable; a concluded slot
        # is guarded by ``_signal_already_processed`` above and needs no
        # second write-once barrier.
        self._record_actual_bar(completed, write_once=False)
        self._record_actual_signal(slot=slot, signal_date=signal_date)
        decision = getattr(self.strategy, "_decision", None)
        status = str(decision.get("status") or "") if isinstance(decision, dict) else ""
        if status in RETRYABLE_STATUSES:
            # The bar is not decided yet: leave ``last_bar`` so a later tick
            # retries it and a successful run can upgrade the durable record.
            return
        self.manager.tracking_store.update_run(self.runtime.runtime_id, last_signal_slot=slot)
        self.last_bar = completed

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
        rows = self.manager.tracking_store.list_bars(runtime_id, source="actual")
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
        """Persist the factual account after this real paper bar.

        ``write_once`` makes the snapshot immutable for an ordinary bar.  A
        retried 30m slot passes ``write_once=False`` because its first attempt
        may legitimately have ended ``awaiting_data`` and the successful retry
        owns the fills recorded here.
        """
        broker = getattr(self, "broker", None)
        if broker is None:
            return
        slot_text = bar_slot_text(completed)
        store = self.manager.tracking_store
        if (
            write_once
            and store.get_bar(self.runtime.runtime_id, slot_text, source="actual") is not None
        ):
            return
        try:
            asset = broker.asset
            from quantide.service.shadow_support import position_snapshots

            positions = position_snapshots(broker)
            trades = self._actual_fills(broker, completed)
            model_ref = str(getattr(self.strategy, "_model_ref", "") or "")
            model_hash = model_ref.rsplit("/", 1)[-1] if model_ref else ""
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
        """Persist this instance's own selection for the closed slot it decided on.

        The selection is whatever ``on_bar`` published for *this* call; nothing is
        inferred from fills, and the shadow instance writes only its own
        ``source`` key.  When ``on_bar`` raised, a decision published before the
        failure is kept (an order failure is not a selection failure); only a
        known slot with no published decision is recorded as ``failed``.

        Signal bookkeeping is diagnostic: a store initialisation/query error is
        logged and never allowed to escape into matching or replay.
        """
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
