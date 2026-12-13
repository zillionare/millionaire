"""Stage a daily historical open, decision and closing valuation as a single ledger step."""

import asyncio
import datetime as dt
import math
from typing import Any

from quantide.core.errors import TradeError
from quantide.core.order_execution import stamp_submit_time
from quantide.service.paper_open import intent_asset
from quantide.service.shadow_broker import ShadowBroker
from quantide.service.shadow_support import position_snapshots
from quantide.service.strategy_tracking import TrackingStore


class DailyReplay:
    """No account mutation or outgoing intent escapes a failed replay."""

    def __init__(self, runtime: Any, day: dt.date, store: TrackingStore) -> None:
        self.runtime = runtime
        self.day = day
        self.store = store
        self.outgoing: list[dict[str, Any]] = []
        self.results: dict[str, str] = {}
        self.run = store.get_run(runtime.runtime_id) or {}

    def enqueue_next_open_intent(self, **kwargs: Any) -> None:
        """Buffer the next decision until its account snapshot can commit."""
        self.outgoing.append(kwargs)

    def execute_open(self, broker: ShadowBroker) -> bool:
        rows = self.store.list_next_open_intents(
            runtime_id=f"{self.runtime.runtime_id}:shadow", target_date=self.day
        )
        if not broker.has_daily_bar():
            return False
        last = self.run.get("last_tracking_date")
        self.missing = broker.adjust_session(dt.date.fromisoformat(last) if last else None)
        if self.missing:
            return False
        broker.settle_t1()
        required = set(broker.positions) | {intent_asset(row) for row in rows}
        if any(row["target_date"] != self.day.isoformat() or row["target_bar"] for row in rows):
            return False
        if not all(self._usable(broker, asset) for asset in required):
            return False
        for row in rows:
            opening = dt.datetime.combine(self.day, dt.time(9, 25))
            args, kwargs = stamp_submit_time(tuple(row["args"]), row["kwargs"], opening)
            try:
                result = asyncio.run(getattr(broker, row["method"])(*args, **kwargs))
                self.results[row["intent_id"]] = "" if result.qt_oid else "开盘未成交"
            except TradeError as exc:
                self.results[row["intent_id"]] = str(exc)
        return True

    @staticmethod
    def _usable(broker: ShadowBroker, asset: str) -> bool:
        values = (broker._close_price(asset), broker._open_cache.get(asset, 0))
        return all(math.isfinite(value) and value > 0 for value in values)

    def commit(self, broker: ShadowBroker, model_hash: str) -> dict[str, Any] | None:
        rid, pid = self.runtime.runtime_id, self.runtime.portfolio_id
        day = self.day.isoformat()
        result: dict[str, Any] = dict(
            nav=broker.total_assets,
            cash=broker.cash,
            positions=position_snapshots(broker),
            trades=list(broker.trades),
            model_hash=model_hash,
        )
        with self.store.transaction() as tx:
            current = tx.get_run(rid) or {}
            last = current.get("last_tracking_date", "")
            if last >= day or last != self.run.get("last_tracking_date", ""):
                return None
            if not current.get("dry_run_enabled", True):
                return None
            for identity, error in self.results.items():
                tx.mark_next_open_intent(
                    identity, status="failed" if error else "processed", error=error
                )
            for order in self.outgoing:
                tx.enqueue_next_open_intent(**order)
            tx.save_shadow_state(rid, pid, cash=broker.cash, positions=result["positions"])
            tx.save_daily(
                runtime_id=rid,
                portfolio_id=pid,
                day=day,
                source="dry_run",
                market_value=broker.total_assets - broker.cash,
                **result,
            )
            gaps = [gap for gap in current.get("gap_dates", []) if gap != day]
            tx.update_run(rid, last_tracking_date=day, gap_dates=gaps)
        return result
