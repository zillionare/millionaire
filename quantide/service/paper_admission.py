"""Paper admission and runtime assembly for close-execution plans.

The paper entry mirrors the accepted backtest entry.  Daily
``cheat_on_close`` uses the public execution contract and is available when the
runtime has live quotes.  The built-in 30m strategy keeps its separately
validated close-window entry.  Everything else keeps the public resolver and
its interval-specific guards.
"""

from __future__ import annotations

from typing import Any

_UNALIGNED = (
    "当前 {interval} 仿真仅支持下一根 bar 开盘成交（next_open）对齐；"
    "回测成交口径为 {variant}，仿真端尚未对齐该模式，不能转入仿真。"
)


def paper_execution_gap(strategy_cls: Any, config: dict[str, Any] | None) -> str | None:
    """Refuse when paper simulation cannot align with the backtest's timing.

    Daily ``cheat_on_close`` is admitted through the public resolver.  Its
    strategy callback is restricted to the close window and the runtime must
    provide live quotes.  The built-in ``LightGBM30mStrategy`` has a separate
    trusted path whose lead must stay inside 1..29.  Subclasses, same-named
    impostors and non-built-in 30m strategies keep their refusal.
    """
    from quantide.service import strategy_gate as sg
    from quantide.service.backtest_options import (
        accepts_trusted_paper_plan,
        resolve_paper_execution,
    )
    from quantide.web.pages.strategy_execution_keys import validate_execution_keys

    interval = sg.class_interval(strategy_cls)
    if not sg.supports_local_replay(interval):
        return sg.LOCAL_REPLAY_GAP
    if interval == "1M" and not _monthly_intent_strategy(strategy_cls):
        return (
            "1M 仿真仅对齐使用持久化月末意图、下月首个交易日 09:30 执行的"
            " MonthlyMAStrategy/LightGBM1MStrategy；当前策略无可验证的月度执行适配。"
        )
    merged = sg.canonical_config(strategy_cls, config)
    trusted = accepts_trusted_paper_plan(strategy_cls)
    try:
        validate_execution_keys(
            merged,
            strategy_cls,
            resolver=resolve_paper_execution if trusted else None,
        )
    except ValueError as exc:
        return str(exc)
    plan = resolve_paper_execution(merged, strategy_cls)
    if plan.mode == "cheat_on_close":
        if interval == "1d" and plan.lead_minutes:
            return None
        if trusted and plan.lead_minutes:
            return None
        return _UNALIGNED.format(interval=interval, variant=plan.variant)
    if not plan.explicit:
        return (
            "当前回测未显式声明 next_open 成交模式：回测按当 bar 即时成交，"
            "而仿真实例按下一根 bar 开盘排队成交，二者未对齐；"
            "请使用 fill_mode=next_open 重新回测。"
        )
    return None


def _monthly_intent_strategy(strategy_cls: Any) -> bool:
    """Only admit the shipped 1M strategies whose paper and backtest share intents.

    Compares against the live built-in registry (which refreshes after a module
    reload), so a reloaded shipped class is still recognised by identity while a
    user subclass or same-named class is not.
    """
    from quantide.service.factor_presets import _builtin_strategies

    builtins = _builtin_strategies()
    shipped = tuple(
        builtins[name] for name in ("MonthlyMAStrategy", "LightGBM1MStrategy") if name in builtins
    )
    try:
        return any(strategy_cls is candidate for candidate in shipped)
    except TypeError:
        return False


def trusted_runtime_plan(
    mode: str,
    strategy_name: str,
    config: dict[str, Any],
    interval: str,
) -> Any | None:
    """Resolve the admitted paper plan for one runtime, or ``None`` otherwise.

    Only paper (never live) may use the trusted 30m close entry, and only when
    the loaded class is the exact built-in ``LightGBM30mStrategy``.  Daily
    close plans use the strategy's public resolver and therefore do not need an
    injected trusted plan.
    """
    if mode != "paper":
        return None
    from quantide.service.backtest_options import (
        accepts_trusted_paper_plan,
        resolve_paper_execution,
    )
    from quantide.service.discovery import strategy_loader

    try:
        strategy_cls = strategy_loader.load_from_cache().get(strategy_name)
    except Exception:
        return None
    if not accepts_trusted_paper_plan(strategy_cls):
        return None
    plan = resolve_paper_execution(config, strategy_cls, interval)
    if plan.mode == "cheat_on_close" and plan.lead_minutes:
        return plan
    return None


def runtime_execution_plan(runtime: Any) -> Any | None:
    """Return this runtime's validated paper plan, if it was admitted."""
    plan = getattr(runtime, "execution_plan", None)
    if plan is not None:
        return plan
    return trusted_runtime_plan(
        str(getattr(runtime, "mode", "") or ""),
        str(getattr(runtime, "strategy_name", "") or ""),
        dict(getattr(runtime, "config", None) or {}),
        str(getattr(runtime, "interval", "") or ""),
    )


def build_runtime_strategy(
    strategy_cls: Any,
    broker: Any,
    config: dict[str, Any],
    plan: Any | None,
) -> Any:
    """Construct a strategy, passing the trusted plan only where accepted."""
    from quantide.service.backtest_options import accepts_trusted_paper_plan

    if plan is not None and accepts_trusted_paper_plan(strategy_cls):
        return strategy_cls(broker, config, execution=plan)
    return strategy_cls(broker, config)


__all__ = [
    "build_runtime_strategy",
    "paper_execution_gap",
    "runtime_execution_plan",
    "trusted_runtime_plan",
]
