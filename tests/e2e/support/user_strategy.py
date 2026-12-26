"""Importable user strategy for wind tunnel and paper deployment journeys."""

from pytest import MonkeyPatch

from quantide.service.discovery import strategy_loader
from quantide.strategies.example.dual_ma import DualMAStrategy


class UserDualMA(DualMAStrategy):
    """A subclass does not inherit the built-in strategy's release qualification."""


def register_user_dual_ma(monkeypatch: MonkeyPatch) -> str:
    name = UserDualMA.__name__
    registry = {**strategy_loader.load_from_cache(), name: UserDualMA}
    monkeypatch.setattr(strategy_loader, "load_from_cache", lambda: registry)
    return name
