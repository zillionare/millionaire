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


def test_reloaded_shipped_module_refreshes_registry_identity() -> None:
    """A loader reload keeps the shipped class canonical, without name tolerance.

    Reload replaces the class objects inside the module.  The registry must
    refresh to the *live* class so strict identity still recognises the loaded
    built-in; a same-named user class remains a distinct object (still user).
    """
    import importlib

    from quantide.service import factor_presets
    from quantide.service.paper_admission import paper_execution_gap
    from quantide.service.strategy_qualification import (
        RELEASE_QUALIFIED,
        qualification_for,
    )
    from quantide.strategies.example import monthly_ma

    original = monthly_ma.MonthlyMAStrategy
    try:
        reloaded = importlib.reload(monthly_ma).MonthlyMAStrategy
        assert reloaded is not original

        live = factor_presets._builtin_strategies()["MonthlyMAStrategy"]
        # Strict identity: the registry now points at the live (reloaded) class.
        assert live is reloaded
        assert classify_origin(reloaded).kind == "builtin"
        assert qualification_for(reloaded, config={}).status == RELEASE_QUALIFIED
        assert paper_execution_gap(reloaded, {"fill_mode": "next_open"}) is None

        class UserMonthly(reloaded):
            STRATEGY_ID = "UserMonthlyStrategy"

        assert classify_origin(UserMonthly).kind == "user"
        assert qualification_for(UserMonthly, config={}).status != RELEASE_QUALIFIED
    finally:
        importlib.reload(monthly_ma)
        factor_presets._builtin_strategies()  # refresh to the restored live class
        assert factor_presets._builtin_strategies()["MonthlyMAStrategy"] is (
            monthly_ma.MonthlyMAStrategy
        )


def test_class_imported_before_a_reload_keeps_its_builtin_origin() -> None:
    """A reload must not turn a previously imported shipped class into user code.

    The full suite imports ``DualMAStrategy`` early and a later discovery scan
    reloads its module, so the early reference is a different object from the
    registry's current class.  It was canonical, so it must still classify as
    built-in; a subclass of the reloaded class must still be user code.
    """
    import importlib

    from quantide.service import factor_presets
    from quantide.strategies.example import dual_ma

    before = dual_ma.DualMAStrategy
    try:
        reloaded = importlib.reload(dual_ma).DualMAStrategy
        assert reloaded is not before
        assert classify_origin(before).kind == "builtin"

        class UserDualMA(reloaded):  # noqa: N801 - deliberate collision
            pass

        assert classify_origin(UserDualMA).kind == "user"
    finally:
        importlib.reload(dual_ma)
        factor_presets._builtin_strategies()
