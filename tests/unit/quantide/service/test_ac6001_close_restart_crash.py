"""Crash-gap safety for the 30m close-window decision (AC-6001).

The close-window order is submitted inside ``on_bar`` before the signal and the
per-day marker are persisted.  A real process crash in that gap used to let the
next process submit the same close order again.  These tests run the real
``StrategySession`` and a real on-disk ``TrackingStore`` in two processes and
count simulated order submissions via an fsynced sentinel file.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from quantide.service.strategy_signals import ACTUAL, FAILED, store_for
from quantide.service.strategy_tracking import TrackingStore, bar_slot_text

REPO = Path(__file__).resolve().parents[4]
RUNTIME_ID = "paper:crash"
DAY = "2024-01-02"
SLOT = bar_slot_text(__import__("datetime").datetime(2024, 1, 2, 15, 0))

_WORKER = textwrap.dedent(
    """
    import asyncio
    import datetime as dt
    import json
    import os
    import sys
    import threading
    from pathlib import Path
    from types import SimpleNamespace

    REPO = Path(os.environ["AC6001_REPO"])
    sys.path.insert(0, str(REPO))

    from quantide.data.models.calendar import calendar as exchange_calendar
    exchange_calendar.load(REPO / "tests/assets/baseline_calendar.parquet")
    from quantide.core.order_identity import client_order_id
    from quantide.service.strategy_session import StrategySession
    from quantide.service.strategy_tracking import TrackingStore

    DB = Path(os.environ["AC6001_DB"])
    SPEC = Path(os.environ["AC6001_SPEC"])
    SENTINEL = Path(os.environ["AC6001_SENTINEL"])
    RUNTIME_ID = "paper:crash"
    MODE = os.environ["AC6001_MODE"]
    HOUR, MINUTE = (int(part) for part in os.environ["AC6001_TIME"].split(":"))
    DAY = dt.date(2024, 1, 2)
    NOW = dt.datetime.combine(DAY, dt.time(HOUR, MINUTE))

    def append_line(path, text):
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text + "\\n")
            handle.flush()
            os.fsync(handle.fileno())

    def load_specs():
        if SPEC.exists():
            return json.loads(SPEC.read_text(encoding="utf-8"))
        return {RUNTIME_ID: {}}

    def save_specs():
        payload = json.dumps(SPECS, ensure_ascii=False, sort_keys=True)
        tmp = SPEC.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(SPEC)
        directory = os.open(SPEC.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    class Broker:
        supports_idempotent_orders = False

        def __init__(self):
            self.asset = SimpleNamespace(total=10_000.0, cash=10_000.0, market_value=0.0)
            self.positions = {}

        def query_trades(self):
            return []

        async def buy(self, asset, shares, price=0, order_time=None, timeout=0.5, **kwargs):
            append_line(SENTINEL, json.dumps({"asset": asset, "shares": shares, "tm": str(order_time), "id": client_order_id.get()}))
            return SimpleNamespace(qt_oid=client_order_id.get() or "anonymous", trades=[])

    class Clock:
        def now(self):
            return NOW

    class Strategy:
        _model_ref = ""

        def __init__(self, broker):
            self.broker = broker
            self._decision = None

        async def on_bar(self, tm):
            if MODE == "awaiting":
                self._decision = {
                    "signal_date": tm.date().isoformat(),
                    "status": "awaiting_data",
                    "candidates": [],
                    "targets": [],
                    "waiting_on": "行情缺口",
                }
                return
            if MODE == "awaiting_after_order":
                await self.broker.buy("000001.SZ", 100, order_time=tm)
                self._decision = {
                    "signal_date": tm.date().isoformat(),
                    "status": "awaiting_data",
                    "candidates": [],
                    "targets": [],
                    "waiting_on": "成交回报缺口",
                }
                return
            if MODE == "crash_before_order":
                os._exit(17)
            await self.broker.buy("000001.SZ", 100, order_time=tm)
            self._decision = {
                "signal_date": tm.date().isoformat(),
                "status": "ready",
                "candidates": [{"asset": "000001.SZ", "rank": 1, "score": 1.0}],
                "targets": ["000001.SZ"],
            }
            if MODE == "crash":
                os._exit(17)

    def latest_closed(now):
        end = dt.time(14, 30) if now.time() < dt.time(15, 0) else dt.time(15, 0)
        return dt.datetime.combine(now.date(), end)

    SPECS = load_specs()
    manager = SimpleNamespace(
        tracking_store=TrackingStore(DB),
        _lock=threading.RLock(),
        _runtime=SimpleNamespace(clock=Clock()),
        _runtime_specs=SPECS,
        _latest_completed_30m_bar=latest_closed,
        process_next_open_30m_intents=None,
        _save_specs=save_specs,
    )
    runtime = SimpleNamespace(
        runtime_id=RUNTIME_ID,
        portfolio_id="p1",
        strategy_id="s1",
        config={"cheat_on_close_lead_minutes": 3},
    )
    broker = Broker()
    strategy = Strategy(broker)
    session = StrategySession(
        manager,
        runtime,
        strategy,
        [],
        broker,
        "30m",
        "cheat_on_close",
        (None, None),
        clock=manager._runtime.clock,
    )
    asyncio.run(session._minute_signal(NOW))
    """
)


@pytest.fixture
def crash_env(tmp_path) -> dict[str, str]:
    worker = tmp_path / "close_window_worker.py"
    worker.write_text(_WORKER, encoding="utf-8")
    return {
        "worker": str(worker),
        "db": str(tmp_path / "tracking.db"),
        "spec": str(tmp_path / "runtime.json"),
        "sentinel": str(tmp_path / "orders.txt"),
    }


def _run(
    env: dict[str, str], *, mode: str, time: str = "14:57"
) -> subprocess.CompletedProcess[str]:
    child = {
        **os.environ,
        "AC6001_REPO": str(REPO),
        "AC6001_DB": env["db"],
        "AC6001_SPEC": env["spec"],
        "AC6001_SENTINEL": env["sentinel"],
        "AC6001_MODE": mode,
        "AC6001_TIME": time,
        "PYTHONPATH": str(REPO),
    }
    return subprocess.run(
        [sys.executable, env["worker"]],
        cwd=REPO,
        env=child,
        capture_output=True,
        text=True,
        timeout=90,
    )


def _orders(env: dict[str, str]) -> list[dict[str, object]]:
    path = Path(env["sentinel"])
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _claim(env: dict[str, str]) -> dict[str, object] | None:
    return TrackingStore(env["db"]).get_close_window_claim(RUNTIME_ID, DAY)


def _signal(env: dict[str, str]):
    return store_for(env["db"]).get(RUNTIME_ID, source=ACTUAL, slot=SLOT, bar_interval="30m")


def test_crash_after_order_marks_reconciliation_and_never_resubmits(crash_env) -> None:
    """Submitted, then died before the signal/day marker: no second submission."""
    first = _run(crash_env, mode="crash")
    assert first.returncode == 17, first.stderr
    assert len(_orders(crash_env)) == 1
    assert _claim(crash_env)["status"] == "claimed"

    second = _run(crash_env, mode="complete", time="14:58")
    assert second.returncode == 0, second.stderr
    assert len(_orders(crash_env)) == 1
    claim = _claim(crash_env)
    assert claim is not None
    assert claim["status"] == "needs_reconciliation"
    signal = _signal(crash_env)
    assert signal is not None
    assert signal.status == FAILED
    assert "对账" in signal.error


def test_normal_completion_then_restart_does_not_resubmit(crash_env) -> None:
    first = _run(crash_env, mode="complete")
    assert first.returncode == 0, first.stderr
    assert len(_orders(crash_env)) == 1
    assert _claim(crash_env)["status"] == "completed"

    second = _run(crash_env, mode="complete", time="14:58")
    assert second.returncode == 0, second.stderr
    assert len(_orders(crash_env)) == 1
    assert _claim(crash_env)["status"] == "completed"


def test_crash_before_any_order_is_not_retried_automatically(crash_env) -> None:
    """A claim with no outcome cannot prove no order was sent; refuse retry."""
    first = _run(crash_env, mode="crash_before_order")
    assert first.returncode == 17, first.stderr
    assert _orders(crash_env) == []
    assert _claim(crash_env)["status"] == "claimed"

    second = _run(crash_env, mode="complete", time="14:58")
    assert second.returncode == 0, second.stderr
    assert _orders(crash_env) == []
    assert _claim(crash_env)["status"] == "needs_reconciliation"


def test_an_order_attempt_followed_by_awaiting_data_is_not_retried(crash_env) -> None:
    """An order call happened before awaiting_data: the outcome is unknown."""
    first = _run(crash_env, mode="awaiting_after_order")
    assert first.returncode == 0, first.stderr
    assert len(_orders(crash_env)) == 1
    assert _claim(crash_env)["status"] == "needs_reconciliation"
    signal = _signal(crash_env)
    assert signal is not None and signal.status == FAILED
    assert "对账" in signal.error

    second = _run(crash_env, mode="complete", time="14:58")
    assert second.returncode == 0, second.stderr
    assert len(_orders(crash_env)) == 1
    assert _claim(crash_env)["status"] == "needs_reconciliation"


def test_a_data_gap_without_an_order_can_retry_safely(crash_env) -> None:
    """awaiting_data proves no order was placed, so the window may retry."""
    first = _run(crash_env, mode="awaiting")
    assert first.returncode == 0, first.stderr
    assert _orders(crash_env) == []
    assert _claim(crash_env)["status"] == "no_order"
    signal = _signal(crash_env)
    assert signal is not None and signal.status == "awaiting_data"

    second = _run(crash_env, mode="complete", time="14:58")
    assert second.returncode == 0, second.stderr
    assert len(_orders(crash_env)) == 1
    assert _claim(crash_env)["status"] == "completed"
    assert _signal(crash_env).status == "ready"


def test_a_persistent_data_gap_stays_safe_and_never_writes_failed(crash_env) -> None:
    for time in ("14:57", "14:58"):
        result = _run(crash_env, mode="awaiting", time=time)
        assert result.returncode == 0, result.stderr
    assert _orders(crash_env) == []
    assert _claim(crash_env)["status"] == "no_order"
    signal = _signal(crash_env)
    assert signal is not None and signal.status == "awaiting_data"
