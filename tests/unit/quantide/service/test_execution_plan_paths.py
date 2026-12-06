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


def test_thirty_minute_cheat_on_close_keeps_unsupported_guard_for_in_range_lead(
    monkeypatch,
) -> None:
    """AC-6002 slice: 1/3/29 pass the 30m range check, then the v0.6 guard still fires."""
    import quantide.service.backtest_options as options

    monkeypatch.setattr(options, "get_cheat_on_close_lead_minutes", lambda: 3)
    for lead in (1, 3, 29):
        with pytest.raises(
            ValueError, match="30 分钟策略暂不支持收盘价成交（cheat_on_close），计划 v0.6"
        ):
            _plan(
                {"fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": lead},
                _ThirtyMinuteStrategy,
            )


@pytest.mark.parametrize("lead", [0, 30])
def test_thirty_minute_explicit_out_of_range_lead_reports_the_1_to_29_window(
    monkeypatch, lead
) -> None:
    """AC-6002 slice: explicit 0/30 are out of the last-slot window (14:30, 15:00)."""
    import quantide.service.backtest_options as options

    monkeypatch.setattr(options, "get_cheat_on_close_lead_minutes", lambda: 3)
    with pytest.raises(ValueError, match=r"1\.\.29"):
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


def _docstring_node_ids(tree: object) -> set[int]:
    """Return AST node IDs for module/class/function/attribute docstrings."""
    import ast

    ids: set[int] = set()
    for node in ast.walk(tree):  # type: ignore[arg-type]
        body = getattr(node, "body", None)
        if not isinstance(body, list):
            continue
        for idx, stmt in enumerate(body):
            if not (
                isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                continue
            is_container_doc = idx == 0 and isinstance(
                node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            )
            is_attr_doc = idx > 0 and isinstance(body[idx - 1], (ast.Assign, ast.AnnAssign))
            if is_container_doc or is_attr_doc:
                ids.add(id(stmt.value))
    return ids


def _int_constant(node: object) -> int | None:
    import ast

    if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
        return int(node.value)
    return None


def _is_time_call_for(node: object, hour: int, minute: int) -> bool:
    import ast

    if not isinstance(node, ast.Call):
        return False
    name = getattr(node.func, "attr", getattr(node.func, "id", ""))
    if name != "time":
        return False
    by_name: dict[str, int] = {}
    positional_names = ("hour", "minute", "second", "microsecond")
    if len(node.args) > len(positional_names):
        return False
    for param, arg in zip(positional_names, node.args, strict=False):
        val = _int_constant(arg)
        if val is None:
            return False
        by_name[param] = val
    for kw in node.keywords:
        if kw.arg is None:
            return False
        val = _int_constant(kw.value)
        if val is None:
            return False
        by_name[kw.arg] = val
    return (
        by_name.get("hour") == hour
        and by_name.get("minute") == minute
        and by_name.get("second", 0) == 0
    )


def _is_tuple_for(node: object, hour: int, minute: int) -> bool:
    import ast

    if not isinstance(node, ast.Tuple) or len(node.elts) not in (2, 3):
        return False
    vals = [_int_constant(elt) for elt in node.elts]
    if any(v is None for v in vals):
        return False
    return vals[0] == hour and vals[1] == minute and (len(vals) == 2 or vals[2] == 0)


def find_decision_time_literals(source: str, rel_path: str = "<string>") -> list[str]:
    """Detect hardcoded ``14:57`` / ``(14, 57)`` / ``time(14, 57)`` literals in Python code.

    Docstrings (module/class/function/attribute) and comments are excluded so
    explanatory prose ("默认 3，即 14:57") stays allowed while every executable
    time call, tuple literal, and string expression is rejected.
    """
    import ast
    import re

    tree = ast.parse(source, filename=rel_path)
    doc_ids = _docstring_node_ids(tree)
    time_text = re.compile(r"\b14:57(?::00)?\b")
    offenders: list[str] = []
    for node in ast.walk(tree):
        if _is_time_call_for(node, 14, 57) or _is_tuple_for(node, 14, 57):
            offenders.append(f"{rel_path}:{node.lineno}")
            continue
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in doc_ids
            and time_text.search(node.value)
        ):
            offenders.append(f"{rel_path}:{node.lineno}")
    return offenders


def test_no_decision_time_literal_remains_under_quantide() -> None:
    """D-47 AST gate: no hardcoded 14:57 literal anywhere under ``quantide/``."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[4] / "quantide"
    offenders: list[str] = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root.parent).as_posix()
        offenders.extend(find_decision_time_literals(path.read_text(encoding="utf-8"), rel))
    assert not offenders, "D-47: decision-time literal still present:\n" + "\n".join(offenders)


@pytest.mark.parametrize(
    "snippet",
    [
        "t = time(14, 57)\n",
        "t = time(14, 57, 0)\n",
        "t = dt.time(14, 57)\n",
        "t = datetime.time(14, 57)\n",
        "t = datetime.time(hour=14, minute=57)\n",
        "t = time(14, minute=57)\n",
        "t = dt.time(hour=14, minute=57, second=0)\n",
        "t = (14, 57)\n",
        "t = (14, 57, 0)\n",
        't = "14:57"\n',
        't = "14:57:00"\n',
    ],
)
def test_decision_time_literal_scanner_catches_all_forms(snippet: str) -> None:
    """Self-test: AST gate catches every call, keyword, tuple and string form."""
    hits = find_decision_time_literals(snippet, "sample.py")
    assert hits == ["sample.py:1"], f"expected AST gate to reject {snippet!r}, got {hits}"


def test_decision_time_literal_scanner_ignores_explanatory_docstrings() -> None:
    """Explanatory prose in docstrings is not treated as a runtime literal."""
    source = '"""默认 n=3，即 14:57。"""\n\ndef f():\n    """默认 14:57"""\n    x: int = 3\n    """默认 3，即 14:57"""\n    return x\n'
    assert find_decision_time_literals(source, "doc.py") == []


@pytest.mark.parametrize("bad", [0, -3, "bad", 500, True, False, 3.5])
def test_class_declared_invalid_lead_minutes_raises(bad) -> None:
    """D-47: invalid class-level cheat_on_close_lead_minutes must raise ValueError."""
    from quantide.service.backtest_options import resolve_execution, resolve_lead_minutes

    class _CheatWithBadLead:
        cheat_on_close = True
        cheat_on_close_lead_minutes = bad

    class _PlainWithBadLead:
        cheat_on_close_lead_minutes = bad

    with pytest.raises(ValueError):
        resolve_lead_minutes({}, _CheatWithBadLead)
    with pytest.raises(ValueError):
        resolve_execution({}, _CheatWithBadLead)
    with pytest.raises(ValueError):
        resolve_execution({"fill_mode": "cheat_on_close"}, _PlainWithBadLead)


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
