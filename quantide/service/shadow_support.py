"""Shared builders for daily and 30m dry-run shadow execution."""

from __future__ import annotations

import asyncio
import datetime
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from loguru import logger

if TYPE_CHECKING:
    from quantide.service.runtime_models import StrategyRuntime


def config_symbols(
    config: Mapping[str, Any] | None, *, include_universe: bool = False
) -> list[str]:
    """Extract configured securities using the strategy's alias precedence."""
    values = config or {}
    keys = ["symbols", "symbol", "asset", "assets", "security", "securities", "signal_asset"]
    if include_universe:
        keys.insert(1, "universe")
    for key in keys:
        value = values.get(key)
        if isinstance(value, str):
            symbols = [item.strip() for item in value.split(",") if item.strip()]
        elif isinstance(value, (list, tuple, set)):
            symbols = [str(item).strip() for item in value if str(item).strip()]
        else:
            symbols = []
        if symbols:
            return symbols
    return []


def quote_symbols(config: Mapping[str, Any] | None) -> list[str]:
    """Include ML candidate pools in realtime demand, not in historical eligibility checks."""
    values = config or {}
    symbols = config_symbols(values, include_universe=True)
    pool = config_symbols({"symbols": values.get("pool")})
    return list(dict.fromkeys([*symbols, *pool]))


def runtime_symbols(runtime: StrategyRuntime) -> list[str]:
    return list(runtime.symbols) if runtime.symbols else quote_symbols(runtime.config)


def fill_payload(trade: Any, completed: datetime.datetime, seen: set[str]) -> dict[str, Any] | None:
    moment = getattr(trade, "tm", None)
    if isinstance(moment, datetime.datetime):
        if moment.tzinfo is not None:
            moment = moment.astimezone(datetime.timezone(datetime.timedelta(hours=8)))
            moment = moment.replace(tzinfo=None)
        if moment > completed:
            return None
    payload = trade.to_dict() if hasattr(trade, "to_dict") else dict(trade)
    tid = str(payload.get("tid") or "")
    return None if tid and tid in seen else payload


def position_snapshots(broker: Any) -> list[dict[str, Any]]:
    raw = getattr(broker, "positions", {}) or {}
    values = raw.values() if isinstance(raw, dict) else raw
    return [
        {
            "asset": pos.asset,
            "shares": float(pos.shares),
            "avail": float(pos.avail),
            "price": float(pos.price),
            "mv": float(pos.mv),
        }
        for pos in values
    ]


def _shadow_instance(
    runtime: StrategyRuntime, strategy_cls: Any, broker: Any, config: dict[str, Any]
) -> Any:
    """Build the shadow instance with the runtime's admitted plan when it has one."""
    from quantide.service.backtest_options import accepts_trusted_paper_plan

    merged = {**config, "_shadow_mode": True}
    plan = getattr(runtime, "execution_plan", None)
    if plan is not None and accepts_trusted_paper_plan(strategy_cls):
        return strategy_cls(broker, merged, execution=plan)
    return strategy_cls(broker, merged)


def can_replay_model(runtime: StrategyRuntime, day: datetime.date, store: Any) -> bool:
    """Allow a dated replay loader to look behind a newer model."""
    try:
        meta = store.metadata(runtime.config.get("_model_key", ""))
        if meta is None or datetime.date.fromisoformat(str(meta.effective_from)) <= day:
            return True
    except Exception:
        return True  # The actual loader still enforces effective dates.
    from quantide.service.discovery import strategy_loader

    cls = strategy_loader.load_from_cache().get(runtime.strategy_name)
    return (
        getattr(runtime, "mode", None) == "paper"
        and runtime.interval == "1d"
        and runtime.config.get("fill_mode", "next_open") == "next_open"
        and callable(getattr(cls, "prepare_replay_model", None))
    )


def build_shadow_strategy(
    runtime: StrategyRuntime, broker: Any, day: Any, config: dict[str, Any]
) -> Any | None:
    """Instantiate a shadow strategy with an effective model, or return None."""
    from quantide.service.discovery import strategy_loader

    strategy_cls = strategy_loader.load_from_cache().get(runtime.strategy_name)
    if strategy_cls is None:
        logger.warning("dry-run 策略不存在: {}", runtime.strategy_name)
        return None
    strategy: Any = _shadow_instance(runtime, strategy_cls, broker, config)
    try:
        asyncio.run(strategy.init())
        load = getattr(strategy, "_load_model_from_store", None)
        if getattr(runtime, "mode", None) == "paper" and getattr(runtime, "interval", "1d") == "1d":
            load = getattr(strategy, "prepare_replay_model", load)
        if callable(load):
            strategy._model = None
            if not load(day):
                logger.warning("dry-run 缺少 {} 生效的模型: {}", day, runtime.runtime_id)
                return None
    except Exception as exc:
        logger.exception("dry-run 初始化失败 {}: {}", runtime.runtime_id, exc)
        return None
    return strategy


__all__ = [
    "build_shadow_strategy",
    "config_symbols",
    "position_snapshots",
    "runtime_symbols",
]
