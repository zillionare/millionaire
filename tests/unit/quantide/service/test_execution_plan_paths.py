"""One ``fill_mode`` declaration must drive every execution path identically.

Backtest, paper, live and shadow used to read only the legacy ``fill_timing``
key, so a config produced by the wizard (``fill_mode="next_open"``) silently
took a different path in each one.  These tests pin the shared resolver and the
legacy-key priority that keeps old saved configs working.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from quantide.service import strategy_session
from quantide.service.strategy_session import StrategySession


class _Strategy:
    fill_timing = None
    cheat_on_close = None


class _AuctionStrategy:
    fill_timing = "auction_close"


class _DefaultNextOpenStrategy:
    @staticmethod
    def default_config() -> dict[str, object]:
        return {"fill_mode": "next_open"}


def _plan(config, cls=_Strategy):
    return strategy_session.execution_plan(cls, config)


@pytest.mark.parametrize(
    ("config", "cls", "variant", "queued"),
    [
        ({"fill_mode": "next_open"}, _Strategy, "next_open", True),
        ({"fill_mode": "cheat_on_close"}, _Strategy, "close", False),
        ({"fill_timing": "auction_close"}, _Strategy, "auction_close", False),
        ({"cheat_on_close": True}, _Strategy, "close", False),
        ({"cheat_on_close": False}, _Strategy, "next_open", True),
        ({}, _AuctionStrategy, "auction_close", False),
        ({}, _DefaultNextOpenStrategy, "next_open", True),
    ],
)
def test_execution_plan_is_shared_by_the_session(config, cls, variant, queued) -> None:
    plan = _plan(config, cls)

    assert plan.variant == variant
    assert plan.queued is queued
    assert strategy_session.fill_timing(cls, config) == variant


def test_fill_mode_beats_a_strategy_default_and_a_legacy_key() -> None:
    # The strategy's default must not override the user's explicit fill_mode.
    assert _plan({"fill_mode": "cheat_on_close"}, _DefaultNextOpenStrategy).variant == "close"
    # documented priority: fill_mode > fill_timing > cheat_on_close > class/default
    assert _plan({"fill_mode": "next_open", "fill_timing": "auction_close"}).variant == (
        "next_open"
    )
    assert _plan({"fill_timing": "auction_close", "cheat_on_close": False}).variant == (
        "auction_close"
    )


def _session(timing: str) -> StrategySession:
    manager = SimpleNamespace(_lock=threading.RLock(), _runtime_specs={})
    return StrategySession(
        manager,
        SimpleNamespace(runtime_id="paper:p1"),
        SimpleNamespace(),
        [],
        SimpleNamespace(positions={}),
        "1d",
        timing,
        (None, None),
    )


def test_session_queues_only_for_next_open_variants() -> None:
    assert _session(strategy_session.fill_timing(_Strategy, {"fill_mode": "next_open"})).queued
    assert not _session(
        strategy_session.fill_timing(_Strategy, {"fill_mode": "cheat_on_close"})
    ).queued
    assert not _session(
        strategy_session.fill_timing(_Strategy, {"fill_timing": "auction_close"})
    ).queued
