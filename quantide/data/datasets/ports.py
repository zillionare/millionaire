"""Per-dataset provider ports for the seven-method dataset contract.

Providers implement seven independent dataset methods.  The framework routes
each request to its own method so consumers depend on exactly one dataset, and
an undeclared (dataset, market, interval) request is rejected before any
provider code runs.
"""

from __future__ import annotations

import gc
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, cast

import polars as pl

from quantide.data.datasets.errors import NotSupportedError
from quantide.data.datasets.schema import (
    ALL_DATASETS,
    DATASET_METHODS,
    DatasetId,
    DatasetProviderInterface,
    empty_frame,
    market_for_asset,
    normalize_market,
)


@dataclass(frozen=True)
class DatasetRequest:
    """One dataset read request scoped by market, asset and date range."""

    dataset: DatasetId
    markets: tuple[str, ...] = ()
    assets: tuple[str, ...] = ()
    start: str | None = None
    end: str | None = None
    interval: str | None = None


@dataclass(frozen=True)
class DatasetCapability:
    """What one provider promises to deliver for one dataset."""

    dataset: DatasetId
    markets: tuple[str, ...]
    sec_types: tuple[str, ...] = ("stock",)
    interval: str | None = None
    start: str | None = None
    end: str | None = None
    fields: tuple[str, ...] = ()
    units: Mapping[str, str] = field(default_factory=dict)
    timezone: str = "Asia/Shanghai"
    pit: bool = True
    rate_limit: str | None = None
    permission: str | None = None

    def normalized_markets(self) -> frozenset[str]:
        return frozenset(normalize_market(market) for market in self.markets)

    def covers(self, market: str) -> bool:
        return normalize_market(market) in self.normalized_markets()


def capability_payload(capability: DatasetCapability) -> dict[str, Any]:
    """Canonical serialisable declaration; exactly the fingerprint inputs.

    ``provider_fingerprint`` hashes this shape, so persisting it lets a stored
    declaration be re-fingerprinted without importing the provider module.
    Ordering is canonical (sorted) so a round-trip cannot change the hash.
    """
    return {
        "dataset": capability.dataset,
        "markets": sorted(capability.markets),
        "sec_types": sorted(capability.sec_types),
        "interval": capability.interval,
        "start": capability.start,
        "end": capability.end,
        "fields": sorted(capability.fields),
        "units": dict(sorted(capability.units.items())),
        "timezone": capability.timezone,
        "pit": capability.pit,
    }


def _string_tuple(value: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(value, list | tuple):
        return default
    return tuple(str(item) for item in value)


def capability_from_payload(entry: Any) -> DatasetCapability | None:
    """Rebuild a declaration from :func:`capability_payload` or return ``None``."""
    if not isinstance(entry, dict):
        return None
    dataset = str(entry.get("dataset") or "")
    if dataset not in ALL_DATASETS:
        return None
    units = entry.get("units")
    normalized_units = (
        {str(key): str(value) for key, value in units.items()} if isinstance(units, dict) else {}
    )
    return DatasetCapability(
        dataset=dataset,
        markets=_string_tuple(entry.get("markets"), ()),
        sec_types=_string_tuple(entry.get("sec_types"), ("stock",)),
        interval=entry.get("interval"),
        start=entry.get("start"),
        end=entry.get("end"),
        fields=_string_tuple(entry.get("fields"), ()),
        units=normalized_units,
        timezone=str(entry.get("timezone") or "Asia/Shanghai"),
        pit=bool(entry.get("pit", True)),
    )


@dataclass(frozen=True)
class ProviderPlugin:
    """The declaration a provider file exports as ``PROVIDER_PLUGIN``.

    ``provider`` implements all seven dataset methods (an instance or module
    object).  Optional datasets that the source does not provide are declared
    in ``unavailable_reasons`` with a non-empty reason.
    """

    provider_id: str
    capabilities: tuple[DatasetCapability, ...]
    provider: DatasetProviderInterface
    display_name: str = ""
    version: str = "0.0.0"
    env_requirements: tuple[str, ...] = ()
    dependencies: tuple[str, ...] = ()
    allowed_hosts: tuple[str, ...] = ()
    unavailable_reasons: Mapping[str, str] = field(default_factory=dict)


def effective_capabilities(
    capabilities: Iterable[DatasetCapability],
    unavailable_reasons: Mapping[str, str] | None = None,
) -> tuple[DatasetCapability, ...]:
    """Include declared unavailable optional datasets as wind-tunnel slices."""
    items = list(capabilities)
    reasons = dict(unavailable_reasons or {})
    declared = {item.dataset for item in items}
    if not items or not reasons:
        return tuple(items)
    markets = tuple(dict.fromkeys(market for item in items for market in item.markets))
    bars = next((item for item in items if item.dataset == "bars:1d"), None)
    extra = [
        DatasetCapability(
            dataset=cast(DatasetId, dataset),
            markets=markets,
            interval="30m" if dataset == "bars:30m" else None,
            start=bars.start if bars else None,
            end=bars.end if bars else None,
        )
        for dataset in ("bars:30m", "st_status")
        if dataset in reasons and dataset not in declared
    ]
    return tuple([*items, *extra])


def _assets_market_compatible(assets: Iterable[str], markets: frozenset[str]) -> bool:
    if not markets:
        return True
    for asset in assets:
        try:
            market = market_for_asset(asset)
        except ValueError:
            return False
        if market not in markets:
            return False
    return True


class ProviderDatasetPorts:
    """Route requests to the seven independent dataset methods."""

    def __init__(
        self,
        provider: DatasetProviderInterface,
        capabilities: Iterable[DatasetCapability],
        unavailable_reasons: Mapping[str, str] | None = None,
    ) -> None:
        self._provider = provider
        self._capabilities: dict[tuple[DatasetId, str | None], DatasetCapability] = {
            (capability.dataset, _interval_key(capability)): capability
            for capability in capabilities
        }
        self._unavailable: dict[str, str] = dict(unavailable_reasons or {})

    @property
    def capabilities(self) -> tuple[DatasetCapability, ...]:
        return tuple(self._capabilities.values())

    def declares(self, dataset: DatasetId, *, interval: str | None = None) -> bool:
        return (dataset, _interval_key_for(dataset, interval)) in self._capabilities

    def capability_for(
        self, dataset: DatasetId, market: str, *, interval: str | None = None
    ) -> DatasetCapability:
        capability = self._capabilities.get((dataset, _interval_key_for(dataset, interval)))
        if capability is None or not capability.covers(market):
            raise NotSupportedError(
                f"provider does not declare {dataset} for market {market}"
                + (f" interval {interval}" if interval else "")
            )
        return capability

    def _validate_declaration(
        self, request: DatasetRequest, *, servicing_unavailable: bool
    ) -> None:
        if servicing_unavailable:
            return
        key = (request.dataset, _interval_key_for(request.dataset, request.interval))
        capability = self._capabilities[key]
        markets = frozenset(normalize_market(market) for market in request.markets)
        for market in markets:
            if not capability.covers(market):
                raise NotSupportedError(
                    f"provider does not declare market {market} for {request.dataset}"
                )
        if not _assets_market_compatible(request.assets, capability.normalized_markets()):
            raise NotSupportedError("requested assets fall outside the declared markets")

    def _check_unavailable(self, dataset: DatasetId, result: pl.DataFrame) -> pl.DataFrame:
        from quantide.data.datasets.validation import validate_frame

        violations = validate_frame(dataset, result)
        if violations:
            first = violations[0]
            raise NotSupportedError(
                f"{dataset} 已声明不可用但返回的表不符合标准空表：{first.field} {first.message}"
            )
        if not result.is_empty():
            raise NotSupportedError(f"{dataset} 已声明不可用却返回 {result.height} 行数据")
        return empty_frame(dataset)

    def read(self, request: DatasetRequest) -> pl.DataFrame:
        """Validate the declaration then call the dataset's own method."""
        key = (request.dataset, _interval_key_for(request.dataset, request.interval))
        servicing_unavailable = (
            key not in self._capabilities and str(request.dataset) in self._unavailable
        )
        if key not in self._capabilities and not servicing_unavailable:
            raise NotSupportedError(f"provider does not declare dataset {request.dataset}")
        self._validate_declaration(request, servicing_unavailable=servicing_unavailable)
        method_name = DATASET_METHODS.get(request.dataset)
        method = getattr(self._provider, method_name, None) if method_name else None
        if not callable(method):
            raise NotSupportedError(f"provider does not implement {method_name or request.dataset}")
        result: pl.DataFrame | None = method(request)
        if result is None:
            return empty_frame(request.dataset)
        if request.dataset in self._unavailable:
            return self._check_unavailable(request.dataset, result)
        return result

    # Per-dataset views -------------------------------------------------
    def read_calendar(self, request: DatasetRequest) -> pl.DataFrame:
        return self._read_as("calendar", request)

    def read_security_list(self, request: DatasetRequest) -> pl.DataFrame:
        return self._read_as("security_list", request)

    def read_bars_1d(self, request: DatasetRequest) -> pl.DataFrame:
        return self._read_as("bars:1d", request)

    def read_adj_factor(self, request: DatasetRequest) -> pl.DataFrame:
        return self._read_as("adj_factor", request)

    def read_limit_price(self, request: DatasetRequest) -> pl.DataFrame:
        return self._read_as("limit_price", request)

    def read_bars_30m(self, request: DatasetRequest) -> pl.DataFrame:
        return self._read_as("bars:30m", request)

    def read_st_status(self, request: DatasetRequest) -> pl.DataFrame:
        return self._read_as("st_status", request)

    def _read_as(self, dataset: DatasetId, request: DatasetRequest) -> pl.DataFrame:
        if request.dataset != dataset:
            request = _replace_dataset(request, dataset)
        return self.read(request)


def release_provider_memory(provider: object) -> None:
    """Release optional read caches between bounded provider work units.

    The provider contract does not require a cache, but generated providers
    commonly keep response pages in a private ``_cache``.  A provider may
    expose the explicit ``release_memory`` hook when it needs custom cleanup.
    Clearing only that optional cache and collecting unreachable objects keeps
    long historical syncs bounded without changing the provider's data API.
    """
    releaser = getattr(provider, "release_memory", None)
    if callable(releaser):
        try:
            releaser()
        except Exception:
            pass
    cache = getattr(provider, "_cache", None)
    if isinstance(cache, dict):
        cache.clear()
    gc.collect()


def _replace_dataset(request: DatasetRequest, dataset: DatasetId) -> DatasetRequest:
    payload: dict[str, Any] = {
        "dataset": dataset,
        "markets": request.markets,
        "assets": request.assets,
        "start": request.start,
        "end": request.end,
        "interval": request.interval if dataset.startswith("bars:") else None,
    }
    return DatasetRequest(**payload)


def _interval_key(capability: DatasetCapability) -> str | None:
    return capability.interval if capability.dataset.startswith("bars:") else None


def _interval_key_for(dataset: DatasetId, interval: str | None) -> str | None:
    return interval if dataset.startswith("bars:") else None
