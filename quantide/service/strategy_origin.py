"""Trusted origin of a strategy class: shipped framework built-in or user code.

Origin is decided by *class identity*, not by a self-declared name or module
string.  A user file that subclasses a shipped strategy, copies its class name,
or rewrites ``__module__`` is still a different class object and therefore user
code.  This is the single origin decision the qualification path trusts; a
lookalike name can never inherit release qualification.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

OriginKind = Literal["builtin", "user"]


@dataclass(frozen=True)
class StrategyOrigin:
    """One class's origin plus a short, stable explanation."""

    kind: OriginKind
    detail: str = ""

    @property
    def builtin(self) -> bool:
        return self.kind == "builtin"


def canonical_builtin_classes() -> dict[str, type]:
    """Return the shipped strategy classes by class name, imported lazily."""
    from quantide.service.factor_presets import _builtin_strategies

    return _builtin_strategies()


def classify_origin(strategy_class: object) -> StrategyOrigin:
    """Classify one strategy class by identity against the shipped built-ins.

    A subclass, a same-named user class or a class that only spoofs
    ``__module__`` is never the canonical object, so it stays user code.  When
    the built-in registry cannot be imported, every class fails closed as user
    code rather than being trusted by name.
    """
    if not isinstance(strategy_class, type):
        return StrategyOrigin("user", "不是策略类")
    try:
        canonical = canonical_builtin_classes().get(str(strategy_class.__name__))
        if canonical is strategy_class:
            return StrategyOrigin("builtin", "随版本发布的内置策略类")
        from quantide.service.factor_presets import _was_builtin_class

        if _was_builtin_class(strategy_class):
            # A shipped module reload replaced the class object; callers that
            # imported it before the reload still hold the canonical class.
            return StrategyOrigin("builtin", "随版本发布的内置策略类（重载前对象）")
    except Exception as exc:  # pragma: no cover - defensive fail-closed path
        return StrategyOrigin("user", f"内置策略注册表不可用：{type(exc).__name__}")
    return StrategyOrigin("user", "用户策略或内置策略的派生类")


def is_builtin_strategy(strategy_class: object) -> bool:
    """Return whether ``strategy_class`` is the exact shipped framework class."""
    return classify_origin(strategy_class).builtin


__all__ = [
    "OriginKind",
    "StrategyOrigin",
    "canonical_builtin_classes",
    "classify_origin",
    "is_builtin_strategy",
]
