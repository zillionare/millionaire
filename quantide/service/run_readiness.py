"""Resolve a backtest's effective scope and gate its dataset readiness.

Web and CLI backtests must validate the *same* request the engine will run:
the strategy defaults merged with the selected preset and explicit parameters,
then the resulting symbols, markets, window and immutable interval.  This
module owns that narrow entry point; dataset-level checks live in
:mod:`quantide.data.datasets.readiness`.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from quantide.data.datasets.readiness import (
    DatasetNotReady,
    ReadinessReport,
    active_markets,
    check_readiness,
    declared_datasets,
    markets_for_assets,
    require_ready,
    resolve_data_home,
    security_list_markets,
)


@dataclass(frozen=True)
class RunScope:
    """Effective symbols/markets a run will read, or why they are unknown."""

    assets: tuple[str, ...] = ()
    markets: tuple[str, ...] = ()
    universe: str = ""
    reason: str = ""


def _default_config(
    strategy_class: type | None, config: Mapping[str, Any] | None
) -> dict[str, Any]:
    values = dict(config or {})
    default_fn = getattr(strategy_class, "default_config", None)
    defaults = default_fn() if callable(default_fn) else getattr(strategy_class, "PARAMS", {})
    return {**(defaults or {}), **values}


def _index_codes(config: Mapping[str, Any]) -> tuple[str, ...]:
    raw = config.get("index_pool_codes")
    if isinstance(raw, str):
        values = [item.strip() for item in raw.split(",")]
    elif isinstance(raw, (list, tuple, set)):
        values = [str(item).strip() for item in raw]
    else:
        values = []
    return tuple(dict.fromkeys(value for value in values if value))


def _index_store(root: Path) -> Any:
    from quantide.data.models.calendar import Calendar
    from quantide.data.stores.index_weight import IndexWeightStore

    return IndexWeightStore(root, Calendar())


def _index_assets(
    config: Mapping[str, Any], *, end: dt.date, home: str | Path | None
) -> tuple[tuple[str, ...], str]:
    """Resolve index-pool markets through the existing PIT constituent store."""
    codes = _index_codes(config)
    if not codes:
        return (), "按指数成分选池时未配置指数代码"
    root = resolve_data_home(home) / "data" / "index_weight"
    if not root.exists():
        return (), f"缺少指数成分数据（{root}），无法核实选池涉及的市场"
    try:
        store = _index_store(root)
    except Exception as exc:  # unreadable store: never guess the market
        return (), f"指数成分存储不可用：{exc}"
    assets: set[str] = set()
    for code in codes:
        try:
            frame = store.constituents(code, as_of=end, include_weight=False)
        except Exception as exc:
            return (), f"读取指数 {code} 成分失败：{exc}"
        if frame is None or frame.is_empty():
            return (), f"指数 {code} 在 {end} 之前没有可核实的成分快照"
        assets.update(str(asset) for asset in frame["con_code"].to_list() if str(asset).strip())
    return tuple(sorted(assets)), ""


def _assets_scope(assets: tuple[str, ...], universe: str) -> RunScope:
    try:
        markets = markets_for_assets(assets)
    except ValueError as exc:
        return RunScope(assets, (), universe, f"标的池包含无法识别市场的代码：{exc}")
    return RunScope(assets, markets, universe, "")


def resolve_run_scope(
    config: Mapping[str, Any] | None,
    *,
    start: dt.date,
    end: dt.date,
    home: str | Path | None = None,
    strategy_class: type | None = None,
) -> RunScope:
    """Resolve the effective universe exactly as the run will read it.

    Explicit ``symbols``/``pool`` lists are authoritative.  ``index_pit`` uses
    the existing PIT constituent store.  A store-defined (whole market)
    universe uses the markets actually present in the local daily window; it
    never falls back to a hard-coded market list.
    """
    values = _default_config(strategy_class, config)
    from quantide.service.strategy_gate import local_universe

    explicit = local_universe(strategy_class, values)
    if explicit:
        return _assets_scope(explicit, "explicit")
    mode = str(values.get("universe_mode") or "").strip()
    if mode == "index_pit":
        assets, reason = _index_assets(values, end=end, home=home)
        if reason:
            return RunScope((), (), "index_pit", reason)
        return _assets_scope(assets, "index_pit")
    # A whole-market universe is the security master's market set, so a store
    # with only one market's bars cannot silently shrink "all A-shares" to it.
    markets = security_list_markets(home) or active_markets(home, start=start, end=end)
    if not markets:
        return RunScope(
            (),
            (),
            "market",
            f"本地证券主数据与日线在 {start}~{end} 都没有市场数据，无法核实全市场股票池",
        )
    return RunScope((), markets, "market")


def check_run_readiness(
    strategy_class: type | None,
    *,
    config: Mapping[str, Any] | None,
    start: dt.date,
    end: dt.date,
    interval: str | None = None,
    home: str | Path | None = None,
    state: Any | None = None,
    source: str | None = None,
) -> ReadinessReport:
    required = declared_datasets(strategy_class)
    if not required:
        return ReadinessReport(required=())
    scope = resolve_run_scope(
        config, start=start, end=end, home=home, strategy_class=strategy_class
    )
    return check_readiness(
        required=required,
        assets=scope.assets,
        markets=scope.markets,
        start=start,
        end=end,
        interval=interval,
        home=home,
        state=state,
        source=source,
        unresolved_reason=scope.reason,
    )


def require_run_ready(
    strategy_class: type | None,
    *,
    config: Mapping[str, Any] | None,
    start: dt.date,
    end: dt.date,
    interval: str | None = None,
    home: str | Path | None = None,
    state: Any | None = None,
    source: str | None = None,
) -> ReadinessReport:
    """Raise :class:`DatasetNotReady` unless the effective run scope is ready."""
    report = check_run_readiness(
        strategy_class,
        config=config,
        start=start,
        end=end,
        interval=interval,
        home=home,
        state=state,
        source=source,
    )
    require_ready(report)
    return report


__all__ = [
    "DatasetNotReady",
    "RunScope",
    "check_run_readiness",
    "require_run_ready",
    "resolve_run_scope",
]
