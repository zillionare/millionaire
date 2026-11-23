"""Per-dataset provider ports and the adapter from a single plugin entry point.

Providers export one ``read`` function.  The framework adapts it into one small
port per dataset so consumers can depend on exactly one dataset, and so an
undeclared (dataset, market, interval) request is rejected before any provider
code runs.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

import polars as pl

from quantide.data.datasets.errors import NotSupportedError
from quantide.data.datasets.schema import (
    DatasetId,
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


class ReadFn(Protocol):
    """The single entry point every provider plugin implements."""

    def __call__(self, request: DatasetRequest) -> pl.DataFrame: ...


@dataclass(frozen=True)
class ProviderPlugin:
    """The declaration a provider file exports as ``PROVIDER_PLUGIN``.

    One ``read`` function serves every declared dataset; the framework adapts it
    into per-dataset ports and rejects undeclared requests before it runs.
    """

    provider_id: str
    capabilities: tuple[DatasetCapability, ...]
    read: ReadFn
    display_name: str = ""
    version: str = "0.0.0"
    env_requirements: tuple[str, ...] = ()
    allowed_hosts: tuple[str, ...] = ()


class CalendarProviderPort(Protocol):
    def read_calendar(self, request: DatasetRequest) -> pl.DataFrame: ...


class SecurityListProviderPort(Protocol):
    def read_security_list(self, request: DatasetRequest) -> pl.DataFrame: ...


class BarsProviderPort(Protocol):
    def read_bars(self, request: DatasetRequest) -> pl.DataFrame: ...


class StStatusProviderPort(Protocol):
    def read_st_status(self, request: DatasetRequest) -> pl.DataFrame: ...


class LimitPriceProviderPort(Protocol):
    def read_limit_price(self, request: DatasetRequest) -> pl.DataFrame: ...


class AdjustFactorProviderPort(Protocol):
    def read_adjust_factor(self, request: DatasetRequest) -> pl.DataFrame: ...


class SecurityHistoryProviderPort(Protocol):
    def read_security_history(self, request: DatasetRequest) -> pl.DataFrame: ...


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
    """Adapt one ``read`` function into per-dataset views with declaration checks."""

    def __init__(self, read: ReadFn, capabilities: Iterable[DatasetCapability]) -> None:
        self._read = read
        self._capabilities: dict[tuple[DatasetId, str | None], DatasetCapability] = {
            (capability.dataset, _interval_key(capability)): capability
            for capability in capabilities
        }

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

    def read(self, request: DatasetRequest) -> pl.DataFrame:
        """Validate the declaration then delegate to the plugin."""
        key = (request.dataset, _interval_key_for(request.dataset, request.interval))
        if key not in self._capabilities:
            raise NotSupportedError(f"provider does not declare dataset {request.dataset}")
        markets = frozenset(normalize_market(market) for market in request.markets)
        if markets:
            for market in markets:
                if not self._capabilities[key].covers(market):
                    raise NotSupportedError(
                        f"provider does not declare market {market} for {request.dataset}"
                    )
        declared_markets = self._capabilities[key].normalized_markets()
        if not _assets_market_compatible(request.assets, declared_markets):
            raise NotSupportedError("requested assets fall outside the declared markets")
        frame = self._read(request)
        if frame is None:
            return empty_frame(request.dataset)
        return frame

    # Per-dataset views -------------------------------------------------
    def read_calendar(self, request: DatasetRequest) -> pl.DataFrame:
        return self._read_as("calendar", request)

    def read_security_list(self, request: DatasetRequest) -> pl.DataFrame:
        return self._read_as("security_list", request)

    def read_bars(self, request: DatasetRequest) -> pl.DataFrame:
        if request.dataset not in {"bars:1d", "bars:30m"}:
            raise NotSupportedError(f"read_bars cannot serve {request.dataset}")
        return self.read(request)

    def read_st_status(self, request: DatasetRequest) -> pl.DataFrame:
        return self._read_as("st_status", request)

    def read_limit_price(self, request: DatasetRequest) -> pl.DataFrame:
        return self._read_as("limit_price", request)

    def read_adjust_factor(self, request: DatasetRequest) -> pl.DataFrame:
        return self._read_as("adj_factor", request)

    def read_security_history(self, request: DatasetRequest) -> pl.DataFrame:
        return self._read_as("security_history", request)

    def _read_as(self, dataset: DatasetId, request: DatasetRequest) -> pl.DataFrame:
        if request.dataset != dataset:
            request = _replace_dataset(request, dataset)
        return self.read(request)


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
