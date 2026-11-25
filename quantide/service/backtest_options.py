"""Named configuration for backtest accounting and execution behavior."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, replace
from typing import Any, Literal, Self

from quantide.config.settings import get_cheat_on_close_time


@dataclass(frozen=True)
class BacktestOptions:
    """Optional broker settings in the established positional argument order."""

    principal: float = 1000000
    commission: float = 0.0001
    stamp_duty: float = 0.0005
    min_commission: float = 5.0
    transfer_fee: float = 1e-05
    portfolio_name: str = "backtest"
    match_level: Literal["day", "minute"] = "day"
    desc: str = ""
    save_logs: bool = False
    risk_overlay: Any | None = None
    auction_epsilon: float = 0.001
    minute_bars: Any | None = None
    allow_same_bar_repurchase: bool = True
    #: Proportional execution cost applied to both fill modes. The user-facing
    #: default (0.001) is resolved by ``runner``/``BacktestOptions.resolve``
    #: callers so a bare broker keeps zero execution cost.
    slippage: float = 0.0

    @classmethod
    def resolve(
        cls, positional: Sequence[Any], configured: Self | None, overrides: Mapping[str, Any]
    ) -> Self:
        """Preserve legacy positional/keyword calls while supporting named configuration."""
        names = [field.name for field in fields(cls)]
        if len(positional) > len(names):
            raise TypeError("Too many positional backtest options")
        values = dict(zip(names, positional, strict=False))
        repeated = values.keys() & overrides.keys()
        if repeated:
            raise TypeError(f"Multiple values for backtest options: {sorted(repeated)}")
        values.update(overrides)
        return cls(**values) if configured is None else replace(configured, **values)


FillMode = Literal["next_open", "cheat_on_close"]
FillVariant = Literal["next_open", "auction_close", "close"]

#: Explicit execution keys understood by the unified resolver, in priority order.
_FILL_KEYS = ("fill_mode", "fill_timing")


@dataclass(frozen=True)
class ExecutionPlan:
    """One resolved execution contract shared by backtest, paper, live and shadow.

    ``variant`` keeps the legacy ``auction_close`` (14:57) and ``close``
    (``cheat_on_close_time``) distinction that the coarse ``mode`` intentionally
    drops.  ``queued`` means the order waits for the next executable bar/open
    instead of being submitted immediately.
    """

    mode: FillMode
    variant: FillVariant
    queued: bool
    decision_time: tuple[int, int]
    explicit: bool


def _normalize_variant(raw: Any) -> FillVariant | None:
    if raw is None:
        return None
    value = str(raw).strip().lower()
    if value in {"auction_close", "auction"}:
        return "auction_close"
    if value in {"close", "cheat_on_close", "cheat"}:
        return "close"
    if value in {"next_open", "open", "next"}:
        return "next_open"
    return None


def _defaults(strategy_cls: type[Any] | None) -> dict[str, Any]:
    if strategy_cls is None:
        return {}
    factory = getattr(strategy_cls, "default_config", None)
    if not callable(factory):
        return {}
    try:
        values = factory()
    except Exception:
        return {}
    return dict(values) if isinstance(values, Mapping) else {}


def _variant_from_values(values: Mapping[str, Any]) -> FillVariant | None:
    for key in _FILL_KEYS:
        variant = _normalize_variant(values.get(key))
        if variant is not None:
            return variant
    return None


def _variant_from_class(strategy_cls: type[Any] | None) -> FillVariant | None:
    if strategy_cls is None:
        return None
    for key in _FILL_KEYS:
        variant = _normalize_variant(getattr(strategy_cls, key, None))
        if variant is not None:
            return variant
    cheat = getattr(strategy_cls, "cheat_on_close", None)
    if cheat is not None:
        return "close" if bool(cheat) else "next_open"
    return None


def resolve_fill_variant(
    config: Mapping[str, Any] | None, strategy_cls: type[Any] | None = None
) -> FillVariant:
    """Resolve the precise execution variant, honouring legacy configuration keys.

    Priority matches ``docs/execution.md``: explicit ``fill_mode`` >
    ``fill_timing`` > ``cheat_on_close`` > strategy class attributes >
    ``default_config()``.  A strategy's *default* ``fill_mode`` must never
    override a user's explicit legacy key.
    """
    values = config or {}
    explicit = _variant_from_values(values)
    if explicit is not None:
        return explicit
    if "cheat_on_close" in values:
        return "close" if bool(values["cheat_on_close"]) else "next_open"
    declared = _variant_from_class(strategy_cls)
    if declared is not None:
        return declared
    defaults = _defaults(strategy_cls)
    default_variant = _variant_from_values(defaults)
    if default_variant is not None:
        return default_variant
    if "cheat_on_close" in defaults:
        return "close" if bool(defaults["cheat_on_close"]) else "next_open"
    return "next_open"


def _has_explicit_declaration(
    config: Mapping[str, Any] | None, strategy_cls: type[Any] | None
) -> bool:
    values = config or {}
    if any(values.get(key) is not None for key in _FILL_KEYS) or "cheat_on_close" in values:
        return True
    if _variant_from_class(strategy_cls) is not None:
        return True
    defaults = _defaults(strategy_cls)
    return any(defaults.get(key) is not None for key in _FILL_KEYS) or "cheat_on_close" in defaults


def resolve_execution(
    config: Mapping[str, Any] | None, strategy_cls: type[Any] | None = None
) -> ExecutionPlan:
    """Return the single execution plan consumed by every trading path."""
    variant = resolve_fill_variant(config, strategy_cls)
    if variant == "auction_close":
        return ExecutionPlan(
            mode="cheat_on_close",
            variant=variant,
            queued=False,
            decision_time=(14, 57),
            explicit=True,
        )
    if variant == "close":
        hour, minute = (int(part) for part in get_cheat_on_close_time().split(":"))
        return ExecutionPlan(
            mode="cheat_on_close",
            variant=variant,
            queued=False,
            decision_time=(hour, minute),
            explicit=True,
        )
    return ExecutionPlan(
        mode="next_open",
        variant="next_open",
        queued=True,
        decision_time=(9, 30),
        explicit=_has_explicit_declaration(config, strategy_cls),
    )


def resolve_fill_mode(
    config: Mapping[str, Any] | None, strategy_cls: type[Any] | None = None
) -> FillMode:
    """Coarse execution mode, accepting legacy ``fill_timing`` values."""
    return resolve_execution(config, strategy_cls).mode


def resolve_slippage(config: Mapping[str, Any] | None) -> float:
    """Resolve the unified slippage, accepting the legacy parameter names.

    ``auction_epsilon`` historically doubled as the auction limit buffer and as
    the execution cost in ``runner._config_slippage``.  We keep reading it as a
    last resort so legacy configurations keep their numeric behaviour, and the
    web wizard no longer exposes it directly (see ``docs/execution.md``).
    """
    values = config or {}
    for key in ("slippage", "slippage_pct", "auction_epsilon"):
        value = values.get(key)
        if value is None:
            continue
        try:
            return max(0.0, float(value))
        except (TypeError, ValueError):
            continue
    return 0.001
