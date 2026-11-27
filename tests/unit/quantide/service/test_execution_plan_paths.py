"""One ``fill_mode`` declaration must drive every execution path identically.

Backtest, paper, live and shadow used to read only the legacy ``fill_timing``
key, so a config produced by the wizard (``fill_mode="next_open"``) silently
took a different path in each one.  These tests pin the shared resolver and the
legacy-key priority that keeps old saved configs working.
"""

from __future__ import annotations

import datetime as dt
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
        ({"fill_mode": "cheat_on_close"}, _Strategy, "cheat_on_close", False),
        ({"fill_timing": "auction_close"}, _Strategy, "cheat_on_close", False),
        ({"cheat_on_close": True}, _Strategy, "cheat_on_close", False),
        ({"cheat_on_close": False}, _Strategy, "next_open", True),
        ({}, _AuctionStrategy, "cheat_on_close", False),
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
    assert (
        _plan({"fill_mode": "cheat_on_close"}, _DefaultNextOpenStrategy).variant
        == "cheat_on_close"
    )
    # documented priority: fill_mode > fill_timing > cheat_on_close > class/default
    assert _plan({"fill_mode": "next_open", "fill_timing": "auction_close"}).variant == (
        "next_open"
    )
    assert _plan({"fill_timing": "auction_close", "cheat_on_close": False}).variant == (
        "cheat_on_close"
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


def test_cheat_on_close_decides_n_minutes_before_the_close(monkeypatch) -> None:
    """D-47: decision instant = close − n; n=3 → 14:57, n=5 → 14:55."""
    import quantide.service.backtest_options as options
    from quantide.service.execution_clock import cheat_on_close_decision_time

    monkeypatch.setattr(options, "get_cheat_on_close_lead_minutes", lambda: 3)
    default = _plan({"fill_mode": "cheat_on_close"})
    assert default.decision_time == (14, 57)
    assert default.lead_minutes == 3

    config = {"fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": 5}
    assert _plan(config).decision_time == (14, 55)
    # An early-close session moves the instant automatically.
    assert cheat_on_close_decision_time(3, day=None) == dt.time(14, 57)


def test_invalid_lead_minutes_are_rejected(monkeypatch) -> None:
    import quantide.service.backtest_options as options

    monkeypatch.setattr(options, "get_cheat_on_close_lead_minutes", lambda: 3)
    for bad in (0, -1, 361):
        with pytest.raises(ValueError):
            _plan({"fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": bad})


class _ThirtyMinuteStrategy:
    BAR_INTERVAL = "30m"


def test_thirty_minute_cheat_on_close_is_rejected_regardless_of_lead_minutes(monkeypatch) -> None:
    """N-1: 30m rejects cheat_on_close for any lead_minutes value (no 1..29 special cap)."""
    import quantide.service.backtest_options as options

    monkeypatch.setattr(options, "get_cheat_on_close_lead_minutes", lambda: 3)
    for lead in (3, 29, 30):
        with pytest.raises(
            ValueError, match="30 分钟策略暂不支持收盘价成交（cheat_on_close），计划 v0.6"
        ):
            _plan(
                {"fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": lead},
                _ThirtyMinuteStrategy,
            )


def test_lead_minutes_precedence_config_over_class_over_defaults(monkeypatch) -> None:
    import quantide.service.backtest_options as options

    monkeypatch.setattr(options, "get_cheat_on_close_lead_minutes", lambda: 3)

    class _ClassLead:
        cheat_on_close_lead_minutes = 7

        @staticmethod
        def default_config() -> dict[str, object]:
            return {"cheat_on_close_lead_minutes": 9}

    # config wins over class and default_config
    assert _plan(
        {"cheat_on_close": True, "cheat_on_close_lead_minutes": 5}, _ClassLead
    ).lead_minutes == 5
    # class wins over default_config
    assert _plan({"cheat_on_close": True}, _ClassLead).lead_minutes == 7


#: The auction window constant's own definition is the one legitimate literal.
_GREP_ALLOWED = {"quantide/service/execution_clock.py"}


def test_no_decision_time_literal_remains_under_quantide() -> None:
    """D-47 grep gate: no ``time(14, 57)`` used as a decision instant.

    Parsed with ``ast`` so prose that explains the default ("即 14:57") is
    ignored while a real ``datetime.time(14, 57)`` literal is caught.  The
    closing-auction constant is an exchange rule; only ``execution_clock`` may
    define it, and nothing may hardcode it as the resolved decision time.
    """
    import ast
    import datetime as dt
    from pathlib import Path

    root = Path(__file__).resolve().parents[4] / "quantide"
    auction = dt.time(14, 57)
    offenders: list[str] = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root.parent).as_posix()
        if rel in _GREP_ALLOWED:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            func = node.func
            name = getattr(func, "attr", getattr(func, "id", ""))
            if name != "time":
                continue
            try:
                value = ast.literal_eval(node)
            except (ValueError, TypeError):
                continue
            if value == auction:
                offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, "D-47: decision-time literal still present:\n" + "\n".join(offenders)


def test_no_cheat_on_close_time_string_remains() -> None:
    """D-47: the retired ``cheat_on_close_time`` settings string is gone."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[4] / "quantide"
    offenders = [
        path.relative_to(root.parent).as_posix()
        for path in sorted(root.rglob("*.py"))
        if "get_cheat_on_close_time" in path.read_text(encoding="utf-8")
        or "parse_cheat_on_close_time" in path.read_text(encoding="utf-8")
    ]
    assert not offenders, "retired cheat_on_close_time API still imported: " + ", ".join(offenders)


class _ClassCheat30m:
    BAR_INTERVAL = "30m"
    cheat_on_close = True


class _ClassFillModeCheat30m:
    BAR_INTERVAL = "30m"
    fill_mode = "cheat_on_close"


class _ClassIntervalAttr30m:
    INTERVAL = "30m"
    cheat_on_close = True


@pytest.mark.parametrize(
    ("config", "cls"),
    [
        ({"fill_mode": "cheat_on_close"}, _ThirtyMinuteStrategy),
        ({"fill_timing": "auction_close"}, _ThirtyMinuteStrategy),
        ({"fill_timing": "close"}, _ThirtyMinuteStrategy),
        ({"cheat_on_close": True}, _ThirtyMinuteStrategy),
        ({"bar_interval": "30m", "fill_mode": "cheat_on_close"}, None),
        ({"interval": "30m", "cheat_on_close": True}, None),
    ],
)
def test_n1_30m_config_cheat_on_close_is_rejected(config, cls) -> None:
    """N-1: 30m + cheat_on_close via config must fail with the v0.6 message."""
    with pytest.raises(ValueError, match="30 分钟策略暂不支持收盘价成交（cheat_on_close），计划 v0.6"):
        _plan(config, cls)


@pytest.mark.parametrize("cls", [_ClassCheat30m, _ClassFillModeCheat30m, _ClassIntervalAttr30m])
def test_n1_30m_class_declared_cheat_on_close_is_rejected(cls) -> None:
    """N-1: 30m strategy class declaring cheat_on_close/fill_mode must fail too."""
    with pytest.raises(ValueError, match="30 分钟策略暂不支持收盘价成交（cheat_on_close），计划 v0.6"):
        _plan({}, cls)


def test_n1_1d_cheat_on_close_behaviour_is_unchanged(monkeypatch) -> None:
    """N-1 guard: 1d cheat_on_close and its 1..360 lead window stay intact."""
    import quantide.service.backtest_options as options

    class _DailyStrategy:
        BAR_INTERVAL = "1d"

    monkeypatch.setattr(options, "get_cheat_on_close_lead_minutes", lambda: 3)
    plan_default = _plan({"fill_mode": "cheat_on_close"}, _DailyStrategy)
    assert plan_default.mode == "cheat_on_close"
    assert plan_default.decision_time == (14, 57)
    plan_30 = _plan(
        {"fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": 30},
        _DailyStrategy,
    )
    assert plan_30.mode == "cheat_on_close"
    assert plan_30.decision_time == (14, 30)
