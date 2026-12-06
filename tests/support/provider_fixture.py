"""Test-only helper: a *legitimate* provider that does not import the answer key.

R-03 refuses a provider that imports ``quantide.data.datasets.samples`` (or the
comparison modules) because such a provider can return the expected values
without doing any work.  The wind-tunnel tests still need a provider that
passes honestly, so this helper serialises the sample frame to a parquet that
sits next to the provider file and the provider reads *that* file by path — a
normal data source, not the sample API.

Nothing here is imported by ``quantide/``; it exists only so tests exercise the
real comparison path without their fixtures tripping the static scan.
"""

from __future__ import annotations

from pathlib import Path

import polars as pl

#: Provider source that reads a parquet named after the dataset beside itself.
_PARQUET_PROVIDER = '''
import pathlib

import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = pathlib.Path(__file__).resolve().parent


def read(request: DatasetRequest) -> pl.DataFrame:
    path = _HERE / f"{request.dataset.replace(':', '_')}.parquet"
    frame = pl.read_parquet(path)
    if request.markets and "asset" in frame.columns:
        frame = frame.filter(
            pl.col("asset").str.split(".").list.last().is_in(list(request.markets))
        )
    return frame


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="{provider_id}",
    display_name="{display_name}",
    version="1.0.0",
    capabilities=({capabilities},),
    read=read,
)
'''


def write_dataset_parquet(directory: Path, dataset: str, frame: pl.DataFrame) -> None:
    """Persist ``frame`` where :data:`_PARQUET_PROVIDER` will read it."""
    target = directory / f"{dataset.replace(':', '_')}.parquet"
    frame.write_parquet(target)


def parquet_provider_source(
    provider_id: str,
    dataset: str,
    *,
    markets: tuple[str, ...] = ("SH", "SZ"),
    interval: str | None = None,
    display_name: str = "parquet-backed",
) -> str:
    """Return provider source that reads ``<dataset>.parquet`` beside itself.

    The returned source deliberately never mentions the sample API, so it passes
    the R-03 static scan while still returning real, comparable rows.
    """
    markets_arg = ", ".join(f'"{market}"' for market in markets)
    if interval is None:
        capability = (
            f'DatasetCapability(dataset="{dataset}", markets=({markets_arg},))'
            if len(markets) != 1
            else f'DatasetCapability(dataset="{dataset}", markets=("{markets[0]}",))'
        )
    else:
        capability = (
            f'DatasetCapability(dataset="{dataset}", markets=({markets_arg},), interval="{interval}")'
        )
    return _PARQUET_PROVIDER.format(
        provider_id=provider_id,
        display_name=display_name,
        capabilities=capability,
    )
