"""Claim, submit and reconcile durable next-open intents."""

from __future__ import annotations

import datetime
import threading
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from loguru import logger

from quantide.core.errors import TradeError
from quantide.core.market_time import market_now
from quantide.core.order_execution import stamp_submit_time
from quantide.core.order_identity import client_order_id
from quantide.core.ports.broker import ExecutionResult
from quantide.data.models.calendar import calendar
from quantide.service.intent_execution import reconcile_processing_intents
from quantide.service.paper_open import (
    AUCTION_END,
    SESSION_END,
    daily_execution_order,
    intent_asset,
    opening_print,
    wait_for_prior_order,
)
from quantide.service.paper_support import exchange_naive
from quantide.service.runtime_proxies import (
    StrategyBrokerProxy,
)

if TYPE_CHECKING:
    from quantide.service.runtime_models import StrategyRuntime
    from quantide.service.strategy_tracking import TrackingStore


class RuntimeIntentExecution:
    """Claim, submit and reconcile durable next-open intents."""

    if TYPE_CHECKING:

        @property
        def tracking_store(self) -> TrackingStore: ...

        def get_runtime(self, runtime_id: str) -> StrategyRuntime | None: ...

    async def process_next_open_30m_intents(
        self, runtime_id: str, completed_bar: datetime.datetime
    ) -> int:
        """Submit durable 30m intents whose target bar has completed.

        Claim before submission. Uncertain processing rows require reconciliation;
        processed rows are never selected again, including after restart.
        """
        runtime = self.get_runtime(runtime_id)
        if runtime is None or runtime.status not in {"running", "stopping"}:
            return 0
        if str(getattr(runtime, "interval", "")) != "30m":
            return 0
        boundary = exchange_naive(completed_bar) or completed_bar
        reconcile_processing_intents(runtime_id, runtime.broker, self.tracking_store)
        try:
            if not calendar.is_trade_day(boundary):
                return 0
        except Exception:
            # Test doubles and a not-yet-loaded calendar are handled by the
            # same fail-closed target calculation in the enqueue path.
            pass
        tm = boundary.time()
        if (
            tm < datetime.time(9, 30)
            or datetime.time(11, 30) < tm < datetime.time(13, 0)
            or tm > datetime.time(15, 0)
        ):
            return 0
        broker = runtime.broker
        if runtime.mode == "live":
            broker = StrategyBrokerProxy(runtime.broker, runtime.strategy_id)
        rows = self.tracking_store.list_next_open_intents(
            runtime_id=runtime_id, target_bar=boundary
        )
        return await self._submit_intent_rows(broker, rows, boundary)

    async def process_next_open_intents(
        self, runtime_id: str, now: datetime.datetime | None = None
    ) -> int:
        """Submit due durable intents once at the next trading day's open."""
        runtime = self.get_runtime(runtime_id)
        current = exchange_naive(now) or market_now()
        if runtime is None or runtime.status not in {"running", "stopping"}:
            return 0
        if current.time() < AUCTION_END or getattr(runtime, "interval", "1d") != "1d":
            return 0
        lock_for = getattr(self, "_deploy_lock", None)
        lock = lock_for("open", runtime_id) if lock_for else threading.Lock()
        if not lock.acquire(blocking=False):
            return 0
        try:
            return await self._drain_daily(runtime_id, runtime, current)
        finally:
            lock.release()

    async def _drain_daily(
        self, runtime_id: str, runtime: StrategyRuntime, current: datetime.datetime
    ) -> int:
        reconcile_processing_intents(runtime_id, runtime.broker, self.tracking_store)
        # The persisted target date is the source of truth here.  A freshly
        # installed process may not have the calendar row for that date yet;
        # rejecting the durable intent in that case would strand an order.
        broker = runtime.broker
        if runtime.mode == "live":
            broker = StrategyBrokerProxy(runtime.broker, runtime.strategy_id)
        rows = self.tracking_store.list_next_open_intents(
            runtime_id=runtime_id, target_date=current.date()
        )
        daily = daily_execution_order(runtime, [r for r in rows if not r["target_bar"]])
        return await self._submit_intent_rows(broker, daily, current)

    def _opening_evidence(
        self, broker: Any, row: dict[str, Any], current: datetime.datetime
    ) -> tuple[bool, Any]:
        if not row.get("target_bar") and (
            current.date().isoformat() != row["target_date"] or current.time() > SESSION_END
        ):
            self.tracking_store.mark_next_open_intent(
                row["intent_id"], status="failed", error="目标交易日已结束，开盘委托过期"
            )
            return False, None
        port = getattr(broker, "port", broker)
        from quantide.service.sim_broker import PaperBroker

        if isinstance(port, PaperBroker):
            clock = exchange_naive(port._clock)
            if clock is not None and current > clock:
                port.set_clock(current)
            if not port.factors_ready({intent_asset(row)}):
                return False, None
        if row.get("target_bar"):
            return True, None
        read_open = getattr(port, "opening_snapshot", None)
        if not callable(read_open):
            return True, None
        snapshot = read_open(intent_asset(row), current)
        return snapshot is not None, snapshot

    def _ready_rows(
        self, broker: Any, rows: list[dict[str, Any]], current: datetime.datetime
    ) -> Iterator[tuple[dict[str, Any], Any]]:
        from quantide.service.sim_broker import PaperBroker

        paper = isinstance(getattr(broker, "port", broker), PaperBroker)
        for pending in rows:
            ready, snapshot = self._opening_evidence(broker, pending, current)
            if ready:
                yield pending, snapshot
            elif paper and wait_for_prior_order(pending, current):
                break

    async def _submit_intent_rows(
        self, broker: Any, rows: list[dict[str, Any]], current: datetime.datetime
    ) -> int:
        """Keep uncertain outcomes in processing for broker reconciliation on the next drain."""
        submitted = 0
        for pending, snapshot in self._ready_rows(broker, rows, current):
            row = self.tracking_store.claim_next_open_intent(pending["intent_id"])
            if row is None:
                continue
            context = opening_print.set(snapshot)
            try:
                result = await self._submit_claimed_intent(broker, row, current)
                if isinstance(result, ExecutionResult) and not result.qt_oid:
                    self.tracking_store.mark_next_open_intent(
                        row["intent_id"], status="failed", error=result.message or "未生成有效委托"
                    )
                    continue
                self.tracking_store.mark_next_open_intent(row["intent_id"], status="processed")
                submitted += 1
            except Exception as exc:
                # A transport timeout may occur after acceptance. Only a definitive
                # domain rejection can be terminal; unknown results require reconciliation.
                status = "failed" if isinstance(exc, TradeError) else "processing"
                self.tracking_store.mark_next_open_intent(
                    row["intent_id"], status=status, error=str(exc)
                )
                logger.warning("next_open intent {} {}: {}", status, row["intent_id"], exc)
            finally:
                opening_print.reset(context)
        return submitted

    @staticmethod
    async def _submit_claimed_intent(
        broker: Any, row: dict[str, Any], current: datetime.datetime
    ) -> Any:
        kwargs = dict(row.get("kwargs") or {})
        target = row.get("target_bar")
        target_time = datetime.datetime.fromisoformat(target) if target else current
        args, kwargs = stamp_submit_time(
            tuple(row.get("args") or []), kwargs, max(target_time, current)
        )
        method = getattr(broker, str(row["method"]))
        token = client_order_id.set(row["intent_id"])
        try:
            return await method(*args, **kwargs)
        finally:
            client_order_id.reset(token)
