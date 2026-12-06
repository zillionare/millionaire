"""R-19: e2e skips and placeholder xfails must not exist silently."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

#: Skip reasons allowed in tests/e2e/test_*.py (none: R-19 retired all fixture/placeholder skips).
_ALLOWED_SKIP_REASONS: tuple[str, ...] = ()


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
            return "".join(
                part.value
                for part in arg.values
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
            )
    return ""


def _is_non_strict_xfail(node: ast.Call) -> bool:
    if _call_name(node) != "xfail":
        return False
    return any(
        kw.arg == "strict" and isinstance(kw.value, ast.Constant) and kw.value.value is False
        for kw in node.keywords
    )


def test_every_unconditional_e2e_skip_has_an_allowlisted_reason() -> None:
    offenders: list[str] = []
    for path in _e2e_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if _call_name(node) != "skip":
                continue
            reason = _first_string_arg(node)
            if not _ALLOWED_SKIP_REASONS or not any(
                marker in reason for marker in _ALLOWED_SKIP_REASONS
            ):
                offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}: {reason!r}")
    assert not offenders, "unexplained e2e skip(s):\n" + "\n".join(offenders)


def test_no_placeholder_xfails_in_e2e() -> None:
    """R-19: retired FR-125/FR-360/runner placeholders are real tests, never strict=False stubs."""
    placeholder_offenders: list[str] = []
    for path in _e2e_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if _call_name(node) == "fail" and "placeholder" in _first_string_arg(node).lower():
                placeholder_offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert not placeholder_offenders, (
        "placeholder pytest.fail(s) forbidden:\n" + "\n".join(placeholder_offenders)
    )

    risk_path = ROOT / "tests/e2e/risk_strategy/test_fr_013_risk_structure.py"
    risk_tree = ast.parse(risk_path.read_text(encoding="utf-8"), filename=str(risk_path))
    non_strict = [
        f"{risk_path.relative_to(ROOT)}:{node.lineno}"
        for node in ast.walk(risk_tree)
        if isinstance(node, ast.Call) and _is_non_strict_xfail(node)
    ]
    assert not non_strict, "non-strict xfail(s) forbidden in risk structure tests"
    functions = {
        node.name: node for node in ast.walk(risk_tree) if isinstance(node, ast.FunctionDef)
    }
    assert "test_backtest_runner_not_yet_extended" not in functions
    for name in ("test_stop_does_not_withdraw_orders", "test_restart_new_activation"):
        fn = functions.get(name)
        assert fn is not None, f"{name} missing"
        assert not any(
            _call_name(dec) in {"skip", "xfail"}
            for dec in fn.decorator_list
            if isinstance(dec, ast.Call)
        )
        assert not any(_call_name(node) == "skip" for node in ast.walk(fn))
