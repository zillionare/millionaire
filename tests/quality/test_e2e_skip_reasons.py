"""R-19: e2e skips must be explainable, not silently permanent.

The synthetic-fixture-driven suites (FR-014 calendar, FR-011 day strategy,
FR-013 risk strategy) skip when ``tests/assets/synthetic/`` is absent.  That
directory is deliberately git-ignored because the generated daily-bars fixture
is ~3 MB, so the skips are a known, documented limitation rather than an
oversight.  This gate pins the *reason* of every skip so a new unconditional
skip cannot be added without an explicit, reviewed reason, and pins that the
retired placeholder skips are now ``xfail`` with a reason.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

#: Skip reasons that are allowed to remain unconditional (fixture absence).
_ALLOWED_SKIP_REASONS = (
    "calendar fixture missing",
    "neither real nor synthetic fixtures generated",
    "no ST assets in fixture",
    "zero-volume day injection only in synthetic fixture",
    "no suspended assets in fixture",
    "synthetic ticks fixture not generated",
    "synthetic_30m_bars",
    "no strategies discovered",
)


def _e2e_files() -> list[Path]:
    return sorted((ROOT / "tests" / "e2e").rglob("test_*.py"))


def _call_name(node: ast.AST) -> str | None:
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    return getattr(func, "attr", getattr(func, "id", None))


def _first_string_arg(node: ast.Call) -> str:
    for arg in node.args:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return arg.value
        if isinstance(arg, ast.JoinedStr):
            # An f-string reason: join its literal parts.
            return "".join(
                part.value
                for part in arg.values
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
            )
    return ""


def test_every_unconditional_e2e_skip_has_an_allowlisted_reason() -> None:
    offenders: list[str] = []
    for path in _e2e_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if _call_name(node) != "skip":
                continue
            reason = _first_string_arg(node)
            if not any(marker in reason for marker in _ALLOWED_SKIP_REASONS):
                offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}: {reason!r}")
    assert not offenders, "unexplained e2e skip(s):\n" + "\n".join(offenders)


def test_retired_placeholder_skips_are_now_xfail() -> None:
    """R-19: the FR-125/FR-360/runner placeholders were converted to xfail."""
    source = (ROOT / "tests/e2e/risk_strategy/test_fr_013_risk_structure.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)
    for name in (
        "test_stop_does_not_withdraw_orders",
        "test_restart_new_activation",
        "test_backtest_runner_not_yet_extended",
    ):
        function = next(
            (
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.FunctionDef) and node.name == name
            ),
            None,
        )
        assert function is not None, f"{name} missing"
        has_xfail = any(
            _call_name(decorator) == "xfail"
            for decorator in function.decorator_list
            if isinstance(decorator, ast.Call)
        )
        assert has_xfail, f"{name} must be an xfail with a reason, not a bare skip"
        # No bare ``pytest.skip`` remains in the body.
        assert not any(_call_name(node) == "skip" for node in ast.walk(function))
