"""R-06: deploy_to_paper holds a per-portfolio lock across check → gate → start.

Without it, a double click or a retry after the slow gate could create two paper
accounts for the same backtest.
"""

from __future__ import annotations

import threading

from quantide.service.strategy_runtime import StrategyRuntimeManager


def test_deploy_lock_is_per_portfolio_and_reused() -> None:
    manager = StrategyRuntimeManager.__new__(StrategyRuntimeManager)
    manager._lock = threading.RLock()
    manager._deploy_locks = {}

    first = manager._deploy_lock("paper", "bt1")
    assert manager._deploy_lock("paper", "bt1") is first
    assert manager._deploy_lock("paper", "bt2") is not first
    # Live and paper never block each other for the same backtest.
    assert manager._deploy_lock("live", "bt1") is not first


def test_deploy_to_paper_serialises_concurrent_calls(monkeypatch) -> None:
    """Two concurrent deploys of the same backtest run one at a time."""
    manager = StrategyRuntimeManager.__new__(StrategyRuntimeManager)
    manager._lock = threading.RLock()
    manager._deploy_locks = {}

    active = {"now": 0, "peak": 0}
    guard = threading.Lock()

    def _fake_locked(*args, **kwargs):
        with guard:
            active["now"] += 1
            active["peak"] = max(active["peak"], active["now"])
        try:
            # Simulate the slow gate while holding the deploy lock.
            threading.Event().wait(0.05)
        finally:
            with guard:
                active["now"] -= 1
        return object()

    monkeypatch.setattr(manager, "_deploy_to_paper_locked", _fake_locked)

    threads = [
        threading.Thread(
            target=lambda: manager.deploy_to_paper("bt1", 1.0, None, None, None)
        )
        for _ in range(3)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert active["peak"] == 1
