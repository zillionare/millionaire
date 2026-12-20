"""Registry ownership helpers for the unified local data pipeline.

Once an extension provider is enabled for a ``(dataset, market, interval)`` key,
the built-in source must stop writing that dataset for that market.  Reads and
writes still use the same local files: data from all sources is fused and no
reader distinguishes the origin.
"""

from __future__ import annotations

from collections.abc import Iterable

import polars as pl

from quantide.data.datasets.registry import ProviderRegistryError, RegistryState, load_registry
from quantide.data.datasets.schema import DatasetId, market_for_asset, normalize_market


def _state_or_load(state: RegistryState | None) -> RegistryState:
    if state is not None:
        return state
    try:
        return load_registry()
    except ProviderRegistryError:
        # A broken registry is reported by readiness/provider commands; the
        # built-in pipeline must not crash because of it.
        return RegistryState()


def provider_owned_markets(
    dataset: DatasetId,
    *,
    state: RegistryState | None = None,
) -> frozenset[str]:
    """Return the markets whose ``dataset`` slice is owned by an extension provider."""
    registry = _state_or_load(state)
    prefix = f"{dataset}|"
    markets: set[str] = set()
    for key, owner in registry.enabled.items():
        if not owner or not key.startswith(prefix):
            continue
        parts = key.split("|")
        if len(parts) < 2:
            continue
        try:
            markets.add(normalize_market(parts[1]))
        except ValueError:
            continue
    return frozenset(markets)


def provider_owners_for(
    dataset: DatasetId,
    *,
    state: RegistryState | None = None,
) -> dict[str, list[str]]:
    """Map provider_id -> sorted enable keys owning ``dataset``."""
    registry = _state_or_load(state)
    prefix = f"{dataset}|"
    owners: dict[str, list[str]] = {}
    for key, owner in sorted(registry.enabled.items()):
        if owner and key.startswith(prefix):
            owners.setdefault(owner, []).append(key)
    return owners


def dataset_has_provider_owner(
    dataset: DatasetId,
    *,
    state: RegistryState | None = None,
) -> bool:
    return bool(provider_owned_markets(dataset, state=state))


def market_of(asset: str) -> str | None:
    try:
        return market_for_asset(asset)
    except ValueError:
        suffix = str(asset).strip().upper().rsplit(".", 1)
        return suffix[-1] if len(suffix) == 2 else None


def exclude_provider_owned_rows(
    frame: pl.DataFrame,
    dataset: DatasetId,
    *,
    state: RegistryState | None = None,
) -> pl.DataFrame:
    """Drop rows whose asset market is owned by an enabled extension provider."""
    owned = provider_owned_markets(dataset, state=state)
    if not owned or frame.is_empty() or "asset" not in frame.columns:
        return frame
    markets = frame["asset"].cast(pl.Utf8).map_elements(market_of, return_dtype=pl.Utf8)
    return frame.filter(~markets.is_in(sorted(owned)))


def exclude_provider_owned_assets(
    assets: Iterable[str],
    dataset: DatasetId,
    *,
    state: RegistryState | None = None,
) -> list[str]:
    owned = provider_owned_markets(dataset, state=state)
    if not owned:
        return list(assets)
    return [asset for asset in assets if market_of(asset) not in owned]


__all__ = [
    "dataset_has_provider_owner",
    "exclude_provider_owned_assets",
    "exclude_provider_owned_rows",
    "market_of",
    "provider_owned_markets",
    "provider_owners_for",
]
