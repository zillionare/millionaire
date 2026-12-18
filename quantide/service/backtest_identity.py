"""Advisory backtest compatibility, independent of admission and wind-tunnel evidence."""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from quantide.service.discovery import strategy_loader
from quantide.service.strategy_origin import is_builtin_strategy
from quantide.service.strategy_qualification import selected_factor_ids
from quantide.service.strategy_wind_tunnel import declaration_from_class

# Release contract: bump only for result-changing execution or evaluation changes,
# including shared strategy helpers not covered by the strategy class source.
BACKTEST_ENGINE_VERSION = "1"
EVALUATION_VERSION = "1"
_UNKNOWN = "未记录回测版本，无法确认结果是否适用"


@lru_cache(maxsize=8)
def _implementation(modules: tuple[str, ...]) -> str:
    """Once per installed process, independent of build paths and packaging versions."""
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for module in modules:
        digest.update((root / (module + ".py")).read_text(encoding="utf-8").encode())
    return digest.hexdigest()


def _engine_version(interval: str) -> str:
    modules: tuple[str, ...] = (
        "service/runner",
        "service/backtest_broker",
        "service/backtest_orders",
        "service/backtest_matching",
        "service/backtest_fill_prices",
        "service/backtest_params",
        "service/backtest_options",
        "core/strategy",
        "data/models/daily_bars",
    )
    if interval == "30m":
        modules += ("data/models/minute_bars",)
    return f"{BACKTEST_ENGINE_VERSION}:{_implementation(modules)}"


def _factor_versions(ids: tuple[str, ...], internal: tuple[str, ...]) -> dict[str, str]:
    """Use the daily formula bundle and individual minute/plugin sources, not the catalog."""
    from quantide.factors.alpha import FACTOR_VERSION, FEATURE_COLS
    from quantide.factors.plugins import discover_factor_plugins

    if not ids or ids == internal:
        return {}
    versions = dict.fromkeys((key for key in ids if key in FEATURE_COLS), FACTOR_VERSION)
    others = set(ids).difference(versions)
    if others:
        plugins = discover_factor_plugins()
        for key in others:
            plugin = plugins.by_id(key)
            if not plugin or not plugin.source_hash:
                raise ValueError(f"无法识别因子 {key}")
            versions[key] = plugin.source_hash
    return versions


def _identity(strategy: type, config: dict[str, Any]) -> dict[str, Any]:
    declaration = declaration_from_class(strategy)
    source = declaration.source_hash
    if is_builtin_strategy(strategy):
        # The qualification source token for shipped classes may be the package
        # version. A packaging-only upgrade must not invalidate every report.
        source = (
            hashlib.sha256(declaration.source.encode()).hexdigest() if declaration.source else ""
        )
    if not source:
        raise ValueError("无法识别策略源码")
    ids = selected_factor_ids(strategy, config)
    return {
        "engine": _engine_version(declaration.bar_interval),
        "evaluation": [EVALUATION_VERSION, _implementation(("service/metrics",))],
        "strategy": [
            declaration.strategy_id,
            declaration.version,
            declaration.bar_interval,
            source,
        ],
        "features": list(ids),
        "factors": _factor_versions(ids, declaration.internal_features),
    }


def backtest_metadata(name: str, config: dict[str, Any]) -> dict[str, Any]:
    """Snapshot implementation dependencies without making diagnostics a run gate."""
    try:
        identity = _identity(strategy_loader.load_from_cache()[name], config)
        encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    except Exception:
        # Missing plugins, unreadable source or unsupported extension factories.
        return {"backtest_fingerprint": "", "backtest_metadata": {}}
    return {
        "backtest_fingerprint": hashlib.sha256(encoded).hexdigest(),
        "backtest_metadata": identity,
    }


def backtest_spec(portfolio_id: str) -> dict[str, Any]:
    """Look up the original run, never a replacement with the same strategy name."""
    from quantide.service.strategy_runtime import strategy_runtime_manager

    return strategy_runtime_manager._load_persisted_spec(f"backtest:{portfolio_id}") or {}


def retest_reason(portfolio_id: str) -> str:
    """Return an advisory reason or an empty string; never update a running simulation."""
    if not portfolio_id:
        return ""
    spec = backtest_spec(portfolio_id)
    if spec.get("status") in ("failed", "running"):
        return ""
    if not spec.get("backtest_fingerprint"):
        return _UNKNOWN
    current = backtest_metadata(spec["strategy_name"], spec.get("config") or {})
    if not current["backtest_fingerprint"]:
        return "当前策略或依赖因子无法识别，请检查后重新回测"
    if current["backtest_fingerprint"] == spec["backtest_fingerprint"]:
        return ""
    before = spec.get("backtest_metadata") or {}
    after = current["backtest_metadata"]
    reasons = [
        label
        for key, label in (("engine", "回测引擎"), ("evaluation", "评估规则"), ("strategy", "策略"))
        if before.get(key) != after[key]
    ]
    if before.get("features") != after["features"] or before.get("factors") != after["factors"]:
        reasons.append("依赖因子")
    return "、".join(reasons or ["回测版本"]) + "已变化，建议重新回测"
