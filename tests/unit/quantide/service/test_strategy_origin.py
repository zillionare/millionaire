"""Trusted strategy origin: identity, not a self-declared name or module string."""

from __future__ import annotations

import pytest

from quantide.service.strategy_origin import (
    classify_origin,
    is_builtin_strategy,
)
from quantide.strategies.example.dual_ma import DualMAStrategy
from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy
from quantide.strategies.templates.rule_rotation import RuleRotationStrategy


def test_exact_shipped_class_is_builtin() -> None:
    for strategy_class in (LightGBM1DStrategy, DualMAStrategy, RuleRotationStrategy):
        origin = classify_origin(strategy_class)
        assert origin.kind == "builtin"
        assert origin.builtin is True
        assert is_builtin_strategy(strategy_class) is True


def test_subclass_is_user_even_with_the_same_name() -> None:
    from quantide.strategies.example.dual_ma import DualMAStrategy as Shipped

    class DualMAStrategy(Shipped):  # noqa: N801 - deliberate name collision
        pass

    origin = classify_origin(DualMAStrategy)
    assert origin.kind == "user"
    assert is_builtin_strategy(DualMAStrategy) is False


def test_module_string_spoof_stays_user() -> None:
    """Rewriting ``__module__`` cannot turn user code into the shipped class."""
    user = type(
        "LightGBM1DStrategy",
        (),
        {"__module__": "quantide.strategies.example.lightgbm_1d"},
    )
    assert is_builtin_strategy(user) is False


def test_non_class_is_user() -> None:
    assert is_builtin_strategy(object()) is False
    assert is_builtin_strategy("LightGBM1DStrategy") is False


def test_registry_failure_fails_closed(monkeypatch) -> None:
    from quantide.service import strategy_origin

    def _boom() -> dict[str, type]:
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr(strategy_origin, "canonical_builtin_classes", _boom)
    origin = strategy_origin.classify_origin(LightGBM1DStrategy)
    assert origin.kind == "user"
    assert origin.builtin is False


@pytest.mark.parametrize("strategy_class", [LightGBM1DStrategy, DualMAStrategy])
def test_release_qualified_uses_the_origin(strategy_class: type) -> None:
    from quantide.service.strategy_qualification import (
        RELEASE_QUALIFIED,
        qualification_for,
    )

    verdict = qualification_for(strategy_class, config={})
    assert verdict.status == RELEASE_QUALIFIED
    assert verdict.origin == "builtin"
