"""Stage a daily historical open, decision and closing valuation as a single ledger step."""

import asyncio
import datetime as dt
import math
from pathlib import Path
from typing import Any

from quantide.core.errors import TradeError
from quantide.core.order_execution import stamp_submit_time
from quantide.service.paper_open import daily_execution_order, intent_asset
from quantide.service.shadow_broker import ShadowBroker
from quantide.service.shadow_support import position_snapshots
from quantide.service.strategy_tracking import TrackingStore


def _confirmed_halts(day: dt.date) -> set[str]:
    """Only a dated suspension record may excuse a missing daily price."""
    from quantide.config.settings import get_data_home
    from quantide.service.local_market_rules import read_store_suspensions

    root = get_data_home()
    if not root:
        return set()
    records = read_store_suspensions(Path(root) / "data")
    return {asset for stamp, asset in records.select("date", "asset").iter_rows() if stamp == day}


class DailyReplay:
    """No account mutation or outgoing intent escapes a failed replay."""

    def __init__(self, runtime: Any, day: dt.date, store: TrackingStore) -> None:
        self.runtime = runtime
        self.day = day
        self.store = store
        self.outgoing: list[dict[str, Any]] = []
        self.results: dict[str, str] = {}
        self.missing: set[str] = set()
        self.run = store.get_run(runtime.runtime_id) or {}
        self.open_snapshot = store.open_snapshot(runtime.runtime_id, day)
        self.filled = store.processed_shadow_orders(runtime.runtime_id, day)

    def opening_state(self) -> dict[str, Any] | None:
        """Rebuild from post-open snapshot or pre-open balances without double settling."""
        if self.open_snapshot is not None:
            return self.open_snapshot
        rid = self.runtime.runtime_id
        basis = self.store.open_basis(rid, self.day)
        if basis:
            return basis
        if not self.filled:
            return self.store.get_shadow_state(rid) or {}
        # Upgrades can encounter fills from before the opening checkpoint existed.
        previous = self.store.latest_daily(rid, "dry_run")
        if previous and previous["date"] == self.run.get("last_tracking_date"):
            return previous
        return None

    def enqueue_next_open_intent(self, **kwargs: Any) -> None:
        """Buffer the next decision until its account snapshot can commit."""
        self.outgoing.append(kwargs)

    def execute_open(self, broker: ShadowBroker) -> bool:
        if not broker.has_daily_bar():
            return False
        rows = self.store.list_next_open_intents(
            runtime_id=f"{self.runtime.runtime_id}:shadow", target_date=self.day
        )
        if self.open_snapshot is not None:
            # opening_state() already supplied post-fill cash, positions and T+1 locks.
            # The final bar can update valuation, never the size of an existing fill.
            broker.trades = list(self.open_snapshot["trades"])
        else:
            rows = self.filled + rows
            last = self.run.get("last_tracking_date")
            self.missing = broker.adjust_session(dt.date.fromisoformat(last) if last else None)
            if self.missing:
                return False
            broker.settle_t1()
        return self._execute_intents(broker, rows)

    def _execute_intents(self, broker: ShadowBroker, rows: list[dict[str, Any]]) -> bool:
        required = set(broker.positions) | {intent_asset(row) for row in rows}
        required.update(trade["asset"] for trade in broker.trades)
        if any(row["target_date"] != self.day.isoformat() or row["target_bar"] for row in rows):
            return False
        missing = {asset for asset in required if not self._usable(broker, asset)}
        if missing and (
            not missing <= _confirmed_halts(self.day)
            or any(trade["asset"] in missing for trade in broker.trades)
        ):
            return False
        return self._execute_ready(broker, rows, missing)

    def _execute_ready(
        self, broker: ShadowBroker, rows: list[dict[str, Any]], missing: set[str]
    ) -> bool:
        for row in daily_execution_order(self.runtime, rows):
            if intent_asset(row) in missing:
                if row["status"] != "pending":
                    return False
                self.results[row["intent_id"]] = "目标日停牌，开盘未成交"
                continue
            opening = dt.datetime.combine(self.day, dt.time(9, 30))
            args, kwargs = stamp_submit_time(tuple(row["args"]), row["kwargs"], opening)
            try:
                result = asyncio.run(getattr(broker, row["method"])(*args, **kwargs))
                error = "" if result.qt_oid else "开盘未成交"
            except TradeError as exc:
                error = str(exc)
            if row["status"] == "pending":
                self.results[row["intent_id"]] = error
            elif error:
                return False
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


def process_open_orders(
    rows: list[dict[str, Any]], broker: ShadowBroker, current: dt.datetime, tx: TrackingStore
) -> int:
    """Claim and simulate the morning shadow queue in a single transaction."""
    processed = 0
    for pending in rows:
        row = tx.claim_next_open_intent(pending["intent_id"])
        if row is None:
            continue
        args, kwargs = stamp_submit_time(
            tuple(row.get("args") or ()), dict(row.get("kwargs") or {}), current
        )
        try:
            result = asyncio.run(getattr(broker, row["method"])(*args, **kwargs))
        except Exception as exc:
            tx.mark_next_open_intent(row["intent_id"], status="failed", error=str(exc))
            continue
        if not getattr(result, "qt_oid", ""):
            tx.mark_next_open_intent(row["intent_id"], status="failed", error="开盘未成交")
            continue
        tx.mark_next_open_intent(row["intent_id"], status="processed")
        processed += 1
    return processed


def save_open_state(
    runtime_id: str,
    runtime: Any,
    state: dict[str, Any],
    broker: ShadowBroker,
    current: dt.datetime,
    tx: TrackingStore,
) -> None:
    """Persist a provisional live valuation without consuming the close replay."""
    positions = position_snapshots(broker)
    tx.save_shadow_state(
        runtime_id,
        runtime.portfolio_id,
        cash=broker.cash,
        positions=positions,
        last_bar_slot=str(state.get("last_bar_slot") or ""),
        market_value=broker.total_assets - broker.cash,
        nav=broker.total_assets,
        last_quote_at=current.isoformat(timespec="seconds"),
    )
    # T+1 settlement can precede the first confirmed quote. Checkpoint even a
    # zero-fill opening so a retry cannot apply the overnight factor twice.
    if positions or broker.trades:
        existing = tx.open_snapshot(runtime_id, current.date())
        trades = [*(existing["trades"] if existing else []), *broker.trades]
        tx.save_open_snapshot(
            runtime_id,
            current.date(),
            {"cash": broker.cash, "positions": positions, "trades": trades},
        )
