"""Named configuration for backtest accounting and execution behavior."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, replace
from types import FunctionType
from typing import Any, Literal, Self

from quantide.config.settings import (
    DEFAULT_CHEAT_ON_CLOSE_LEAD_MINUTES,
    MAX_CHEAT_ON_CLOSE_LEAD_MINUTES,
    get_cheat_on_close_lead_minutes,
    parse_cheat_on_close_lead_minutes,
)
from quantide.service.execution_clock import cheat_on_close_decision_time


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
#: ``auction_close`` and ``close`` both resolve to ``cheat_on_close`` (D-47).
FillVariant = Literal["next_open", "cheat_on_close"]

#: Explicit execution keys understood by the unified resolver, in priority order.
_FILL_KEYS = ("fill_mode", "fill_timing")
#: Legacy input aliases that all mean "decide just before the close" (D-47).
_CLOSE_ALIASES = frozenset({"auction_close", "auction", "close", "cheat", "cheat_on_close"})
#: Message raised when a non-admitted 30m strategy requests close execution.
_UNSUPPORTED_30M_CHEAT_MESSAGE = "30 分钟策略暂不支持收盘价成交（cheat_on_close），计划 v0.6"


@dataclass(frozen=True)
class ExecutionPlan:
    """One resolved execution contract shared by backtest, paper, live and shadow.

    ``auction_close`` and ``close`` are the same plan (D-47): both decide at
    "session close − ``lead_minutes``".  ``decision_time`` is the resolved
    wall-clock instant; ``lead_minutes`` records the ``n`` that produced it.
    ``queued`` means the order waits for the next executable bar/open instead of
    being submitted immediately.
    """

    mode: FillMode
    variant: FillVariant
    queued: bool
    decision_time: tuple[int, int]
    explicit: bool
    lead_minutes: int = DEFAULT_CHEAT_ON_CLOSE_LEAD_MINUTES


def _normalize_variant(raw: Any) -> FillVariant | None:
    if raw is None:
        return None
    value = str(raw).strip().lower()
    if value in _CLOSE_ALIASES:
        return "cheat_on_close"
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
        return "cheat_on_close" if bool(cheat) else "next_open"
    return None


def resolve_fill_variant(
    config: Mapping[str, Any] | None, strategy_cls: type[Any] | None = None
) -> FillVariant:
    """Resolve the precise execution variant, honouring legacy configuration keys.

    Priority matches ``docs/execution.md``: explicit ``fill_mode`` >
    ``fill_timing`` > ``cheat_on_close`` > strategy class attributes >
    ``default_config()``.  A strategy's *default* ``fill_mode`` must never
    override a user's explicit legacy key.  ``auction_close`` and ``close`` are
    the same variant (D-47).
    """
    values = config or {}
    explicit = _variant_from_values(values)
    if explicit is not None:
        return explicit
    if "cheat_on_close" in values:
        return "cheat_on_close" if bool(values["cheat_on_close"]) else "next_open"
    declared = _variant_from_class(strategy_cls)
    if declared is not None:
        return declared
    defaults = _defaults(strategy_cls)
    default_variant = _variant_from_values(defaults)
    if default_variant is not None:
        return default_variant
    if "cheat_on_close" in defaults:
        return "cheat_on_close" if bool(defaults["cheat_on_close"]) else "next_open"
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


def _lead_minutes_from(values: Mapping[str, Any]) -> int | None:
    raw = values.get("cheat_on_close_lead_minutes")
    return None if raw is None else parse_cheat_on_close_lead_minutes(raw)


def resolve_lead_minutes(
    config: Mapping[str, Any] | None, strategy_cls: type[Any] | None = None
) -> int:
    """Resolve ``n`` (decision = close − n minutes) at the documented priority.

    ``config["cheat_on_close_lead_minutes"]`` > strategy class attribute >
    ``default_config()`` > the global setting.  Every value is validated; an
    invalid persisted global falls back to the default (D-47).
    """
    values = config or {}
    from_config = _lead_minutes_from(values)
    if from_config is not None:
        return from_config
    declared = getattr(strategy_cls, "cheat_on_close_lead_minutes", None)
    if declared is not None:
        return parse_cheat_on_close_lead_minutes(declared)
    from_defaults = _lead_minutes_from(_defaults(strategy_cls))
    if from_defaults is not None:
        return from_defaults
    return get_cheat_on_close_lead_minutes()


def _str_attr(obj: Any, *names: str) -> str:
    for name in names:
        value = getattr(obj, name, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _interval_of(config: Mapping[str, Any] | None, strategy_cls: type[Any] | None) -> str:
    from quantide.core.intervals import normalize_interval

    raw = ""
    if strategy_cls is not None:
        raw = _str_attr(strategy_cls, "BAR_INTERVAL", "bar_interval", "INTERVAL")
        if not raw:
            defaults = _defaults(strategy_cls)
            candidate = defaults.get("bar_interval") or defaults.get("interval")
            if isinstance(candidate, str):
                raw = candidate.strip()
    if not raw and config:
        candidate = config.get("bar_interval") or config.get("interval")
        if isinstance(candidate, str):
            raw = candidate.strip()
    return normalize_interval(raw) if raw else ""


def _validate_lead_minutes(lead: int) -> int:
    """Reject a lead time that would place the decision outside the trading day."""
    if not 1 <= lead <= MAX_CHEAT_ON_CLOSE_LEAD_MINUTES:
        raise ValueError(
            f"cheat_on_close_lead_minutes 必须在 1..{MAX_CHEAT_ON_CLOSE_LEAD_MINUTES} 之间，"
            f"当前 {lead}"
        )
    return lead


#: The 30m last slot spans 14:30–15:00; the decision must fall strictly inside.
_MIN_30M_CHEAT_ON_CLOSE_LEAD_MINUTES = 1
_MAX_30M_CHEAT_ON_CLOSE_LEAD_MINUTES = 29


def _explicit_lead_minutes(
    config: Mapping[str, Any] | None, strategy_cls: type[Any] | None
) -> int | None:
    """Return ``n`` when this run's config or strategy class declares it.

    ``config["cheat_on_close_lead_minutes"]`` and a class attribute are
    declarations by the caller/strategy.  ``default_config()`` and the persisted
    global setting are inherited fallbacks: a 30m run that merely inherits a
    value keeps the existing "unsupported" message instead of being blamed for a
    lead it never chose.  Non-integer explicit values raise the shared type
    error, so 30m and 1d report it identically.
    """
    raw = (config or {}).get("cheat_on_close_lead_minutes")
    if raw is None:
        raw = getattr(strategy_cls, "cheat_on_close_lead_minutes", None)
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        parse_cheat_on_close_lead_minutes(raw)
    return int(raw)


def _validate_30m_lead_minutes(lead: int) -> int:
    """Check an explicit 30m lead against the last-slot window (1..29)."""
    if not _MIN_30M_CHEAT_ON_CLOSE_LEAD_MINUTES <= lead <= (_MAX_30M_CHEAT_ON_CLOSE_LEAD_MINUTES):
        raise ValueError(
            "30 分钟策略的 cheat_on_close_lead_minutes 必须在 1..29 之间"
            "（决策时点必须严格落在最后一个 30 分钟槛位内部，常态为 14:30–15:00），"
            f"当前 {lead}"
        )
    return lead


def _decision_tuple(lead: int) -> tuple[int, int]:
    moment = cheat_on_close_decision_time(lead)
    return (moment.hour, moment.minute)


def resolve_execution(
    config: Mapping[str, Any] | None, strategy_cls: type[Any] | None = None
) -> ExecutionPlan:
    """Return the single execution plan consumed by every trading path.

    ``auction_close``, ``close`` and ``cheat_on_close`` all resolve to one
    ``cheat_on_close`` plan whose decision instant is ``close − n`` minutes
    (D-47); ``n`` is resolved and validated here so every caller reads one value.
    Daily strategies support ``cheat_on_close`` when their runtime has live
    quotes.  The public resolver still rejects 30m close execution so that only
    the exact built-in 30m strategy can enter its separately validated path.
    An explicit 30m lead outside the last-slot window (1..29) is reported first.
    """
    variant = resolve_fill_variant(config, strategy_cls)
    if variant == "cheat_on_close":
        if _interval_of(config, strategy_cls) == "30m":
            explicit = _explicit_lead_minutes(config, strategy_cls)
            if explicit is not None:
                _validate_30m_lead_minutes(explicit)
            raise ValueError(_UNSUPPORTED_30M_CHEAT_MESSAGE)
        lead = _validate_lead_minutes(resolve_lead_minutes(config, strategy_cls))
        return ExecutionPlan(
            mode="cheat_on_close",
            variant=variant,
            queued=False,
            decision_time=_decision_tuple(lead),
            explicit=True,
            lead_minutes=lead,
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


def resolve_execution_for_interval(
    config: Mapping[str, Any] | None,
    strategy_cls: type[Any] | None = None,
    interval: str = "",
) -> ExecutionPlan:
    """Resolve execution with an explicit interval fallback when omitted from config."""
    from quantide.core.intervals import normalize_interval

    values = dict(config or {})
    if "bar_interval" not in values and "interval" not in values and interval:
        values["bar_interval"] = normalize_interval(interval)
    return resolve_execution(values, strategy_cls)


def _is_builtin_30m_close_strategy(strategy_cls: type[Any] | None) -> bool:
    """Return whether this is the built-in 30m strategy (never a subclass).

    ``StrategyLoader`` may ``importlib.reload`` a module, which creates a new
    class object with the same source location.  Compare that provenance instead
    of object identity so a caller holding the pre-reload class still matches,
    while a subclass (different qualname) and a same-named class defined
    elsewhere (different defining file) are refused.  User config never
    participates.
    """
    if strategy_cls is None or not isinstance(strategy_cls, type):
        return False
    from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy

    if strategy_cls is LightGBM30mStrategy:
        return True
    if (
        strategy_cls.__name__ != LightGBM30mStrategy.__name__
        or strategy_cls.__qualname__ != LightGBM30mStrategy.__qualname__
        or strategy_cls.__module__ != LightGBM30mStrategy.__module__
    ):
        return False
    candidate = strategy_cls.__dict__.get("__init__")
    builtin = LightGBM30mStrategy.__dict__.get("__init__")
    if not isinstance(candidate, FunctionType) or not isinstance(builtin, FunctionType):
        return False
    return (
        candidate.__code__.co_filename == builtin.__code__.co_filename
        and candidate.__code__.co_firstlineno == builtin.__code__.co_firstlineno
    )


def accepts_trusted_backtest_plan(strategy_cls: type[Any] | None) -> bool:
    """Whether the trusted backtest entry may hand this class its resolved plan.

    Only the built-in ``LightGBM30mStrategy`` definition accepts an injected
    plan, so the runner never passes an ``execution=`` keyword to unrelated
    classes.
    """
    return _is_builtin_30m_close_strategy(strategy_cls)


def accepts_trusted_paper_plan(strategy_cls: type[Any] | None) -> bool:
    """Whether the trusted paper entry may hand this class its resolved plan.

    Same provenance rule as the backtest entry: only the built-in
    ``LightGBM30mStrategy`` definition, never a subclass or a same-named class
    from another source.
    """
    return _is_builtin_30m_close_strategy(strategy_cls)


def _trusted_30m_close_plan(
    values: Mapping[str, Any], strategy_cls: type[Any] | None
) -> ExecutionPlan | None:
    """Resolve the admitted 30m close plan, or ``None`` for every other case."""
    if not _is_builtin_30m_close_strategy(strategy_cls):
        return None
    variant = resolve_fill_variant(values, strategy_cls)
    if variant != "cheat_on_close" or _interval_of(values, strategy_cls) != "30m":
        return None
    explicit = _explicit_lead_minutes(values, strategy_cls)
    if explicit is not None:
        _validate_30m_lead_minutes(explicit)
    lead = _validate_30m_lead_minutes(resolve_lead_minutes(values, strategy_cls))
    return ExecutionPlan(
        mode="cheat_on_close",
        variant=variant,
        queued=False,
        decision_time=_decision_tuple(lead),
        explicit=True,
        lead_minutes=lead,
    )


def _values_with_interval(config: Mapping[str, Any] | None, interval: str) -> dict[str, Any]:
    from quantide.core.intervals import normalize_interval

    values = dict(config or {})
    if "bar_interval" not in values and "interval" not in values and interval:
        values["bar_interval"] = normalize_interval(interval)
    return values


def resolve_trusted_execution(
    config: Mapping[str, Any] | None,
    strategy_cls: type[Any] | None = None,
    interval: str = "",
) -> ExecutionPlan:
    """Resolve the admitted plan shared by the trusted backtest and paper entries.

    Consumers that must read the same contract as an admitted run (gate
    fingerprints, market perturbation, persisted run metadata) use this instead
    of the public guard.  It is still limited to the exact built-in class.
    """
    values = _values_with_interval(config, interval)
    plan = _trusted_30m_close_plan(values, strategy_cls)
    return plan if plan is not None else resolve_execution(values, strategy_cls)


def resolve_backtest_execution(
    config: Mapping[str, Any] | None,
    strategy_cls: type[Any] | None = None,
    interval: str = "",
) -> ExecutionPlan:
    """Resolve the one plan the trusted backtest entry passes to a run.

    The shared :func:`resolve_execution` refuses 30m ``cheat_on_close`` for every
    caller, including paper, live and shadow.  This entry may admit **only** the
    built-in ``LightGBM30mStrategy`` definition: a subclass, a same-named class
    from another source, a user config flag or a class attribute cannot
    impersonate it.  The backtest runner then passes this same plan to strategy
    construction and to the frame replay, so both ends read one validated
    contract.
    """
    values = _values_with_interval(config, interval)
    plan = _trusted_30m_close_plan(values, strategy_cls)
    return plan if plan is not None else resolve_execution(values, strategy_cls)


def resolve_paper_execution(
    config: Mapping[str, Any] | None,
    strategy_cls: type[Any] | None = None,
    interval: str = "",
) -> ExecutionPlan:
    """Resolve the one plan the trusted paper entry passes to a session.

    Paper deployment and restore share the same admission as the backtest entry.
    The built-in ``LightGBM30mStrategy`` definition may resolve a 30m
    ``cheat_on_close`` plan with a lead inside 1..29.  Daily close plans use the
    public resolver.  Every other class and interval goes through the public
    interval guard.
    """
    values = _values_with_interval(config, interval)
    plan = _trusted_30m_close_plan(values, strategy_cls)
    return plan if plan is not None else resolve_execution(values, strategy_cls)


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
