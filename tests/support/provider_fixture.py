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

import re as _re
from pathlib import Path

import polars as pl

#: Provider source that reads a parquet named after the dataset beside itself.

SEVEN_METHOD_ADAPTER = """
from dataclasses import replace as _replace


class _Provider:
    def _route(self, dataset, request):
        return _serve(_replace(request, dataset=dataset))

    def read_calendar(self, request):
        return self._route("calendar", request)

    def read_security_list(self, request):
        return self._route("security_list", request)

    def read_bars_1d(self, request):
        return self._route("bars:1d", request)

    def read_adj_factor(self, request):
        return self._route("adj_factor", request)

    def read_limit_price(self, request):
        return self._route("limit_price", request)

    def read_bars_30m(self, request):
        return self._route("bars:30m", request)

    def read_st_status(self, request):
        return self._route("st_status", request)
"""


def with_seven_methods(source: str) -> str:
    """Wrap a legacy test ``_serve`` helper in the seven-method interface."""
    source = source.replace("def read(request", "def _serve(request")
    source = source.replace("read=read,", "provider=_Provider(),")
    source = source.replace("read=_serve,", "provider=_Provider(),")
    if "_Provider" in source and "class _Provider" not in source:
        source = source.replace("PROVIDER_PLUGIN =", SEVEN_METHOD_ADAPTER + "\nPROVIDER_PLUGIN =")
    return source


def seed_required(directory: Path) -> None:
    """Seed all five required sample parquets for seven-interface fixtures."""
    from quantide.data.datasets.samples import read_sample

    for dataset in ("calendar", "security_list", "bars:1d", "adj_factor", "limit_price"):
        write_dataset_parquet(directory, dataset, read_sample(dataset))

_PARQUET_PROVIDER = '''
import pathlib

import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = pathlib.Path(__file__).resolve().parent


def _serve(request: DatasetRequest) -> pl.DataFrame:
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
    provider=_Provider(),
)
from dataclasses import replace as _replace


class _Provider:
    def _route(self, dataset, request):
        return _serve(_replace(request, dataset=dataset))

    def read_calendar(self, request):
        return self._route("calendar", request)

    def read_security_list(self, request):
        return self._route("security_list", request)

    def read_bars_1d(self, request):
        return self._route("bars:1d", request)

    def read_adj_factor(self, request):
        return self._route("adj_factor", request)

    def read_limit_price(self, request):
        return self._route("limit_price", request)

    def read_bars_30m(self, request):
        return self._route("bars:30m", request)

    def read_st_status(self, request):
        return self._route("st_status", request)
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


_REQUIRED = ("calendar", "security_list", "bars:1d", "adj_factor", "limit_price")


def _find_matching(text: str, start: int) -> int:
    """Return index of the closing paren matching text[start] == '('."""
    depth = 0
    for index in range(start, len(text)):
        char = text[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index
    return -1


def _declared_datasets(source: str) -> list[str]:
    return _re.findall(r'dataset="([^"]+)"', source)


def _markets_from_source(source: str) -> str:
    match = _re.search(r'DatasetCapability\([^)]*markets=\(([^\)]*)\)', source)
    return match.group(1) if match else '"SH", "SZ"'


def adapt_provider_source(source: str, directory: Path) -> str:
    """Adapt a legacy single-read test provider to the seven-method contract.

    Every adapted fixture declares the five required datasets plus ``st_status``
    (and ``bars:30m`` when the original declared it), so registration helpers
    can use :func:`all_caps` consistently.  Missing sample parquets are seeded
    beside the provider file.
    """
    if "provider=_Provider()" in source or (
        "provider=" in source and "ProviderPlugin" in source
    ):
        return source
    declared = _declared_datasets(source)
    markets = _markets_from_source(source)
    has_30m = "bars:30m" in declared
    source = source.replace("def read(request", "def _serve(request")
    methods = {
        "calendar": "read_calendar",
        "security_list": "read_security_list",
        "bars:1d": "read_bars_1d",
        "adj_factor": "read_adj_factor",
        "limit_price": "read_limit_price",
        "bars:30m": "read_bars_30m",
        "st_status": "read_st_status",
    }
    original = set(declared)
    unavailable_datasets = {"bars:30m"} if not has_30m else set()
    seeded = ["calendar", "security_list", "bars:1d", "adj_factor", "limit_price", "st_status"]
    if has_30m:
        seeded.append("bars:30m")
    # Keep original capability declarations intact; append only missing
    # required datasets plus st_status so registration helpers match.
    add_caps = [
        d for d in ("calendar", "security_list", "bars:1d", "adj_factor", "limit_price", "st_status")
        if d not in original
    ]
    if add_caps and "capabilities=(" in source:
        open_index = source.index("capabilities=(") + len("capabilities=")
        close_index = _find_matching(source, open_index)
        match = _re.search(r'([\w.]+DatasetCapability)\s*\(', source)
        ctor = match.group(1) if match else "DatasetCapability"
        existing = source[open_index + 1:close_index]
        caps = []
        for dataset in add_caps:
            interval = ' interval="1d"' if dataset == "bars:1d" else ""
            caps.append(
                f'        {ctor}(dataset="{dataset}", markets=({markets}),{interval}),'
            )
        source = (
            source[:open_index + 1]
            + "\n"
            + "\n".join(caps)
            + "\n"
            + existing
            + source[close_index:]
        )
    lines = [
        "from dataclasses import replace as _replace",
        "from quantide.data.datasets.schema import empty_frame as _empty",
    ]
    if "_HERE" not in source:
        lines.append("import pathlib as _pathlib")
        lines.append("_HERE = _pathlib.Path(__file__).resolve().parent")
    lines.extend(["", "class _Provider:"])
    for dataset, method in methods.items():
        lines.append(f"    def {method}(self, request):")
        if dataset in original:
            lines.append(f'        return _serve(_replace(request, dataset="{dataset}"))')
            continue
        lines.append("        import polars as pl")
        if dataset in unavailable_datasets:
            lines.append(f'        return _empty("{dataset}")')
            continue
        lines.append(f'        frame = pl.read_parquet(_HERE / "{dataset.replace(":", "_")}.parquet")')
        lines.append('        if request.markets and "asset" in frame.columns:')
        lines.append(
            "            frame = frame.filter("
            "pl.col(\"asset\").str.split(\".\").list.last()"
            ".is_in(list(request.markets)))"
        )
        lines.append("        return frame")
    adapter = "\n".join(lines) + "\n\n"
    source = source.replace("PROVIDER_PLUGIN =", adapter + "PROVIDER_PLUGIN =")
    source = source.replace("read=read,", "provider=_Provider(),")
    if not has_30m:
        source = source.replace(
            "provider=_Provider(),",
            'provider=_Provider(),\n    unavailable_reasons={"bars:30m": "test fixture: source does not provide bars:30m"},',
        )
    from quantide.data.datasets.samples import read_sample

    for dataset in seeded:
        target = directory / f"{dataset.replace(':', '_')}.parquet"
        if not target.exists():
            read_sample(dataset).write_parquet(target)
    bars_target = directory / "bars_1d.parquet"
    if bars_target.exists():
        existing_bars = pl.read_parquet(bars_target)
        if "sec_type" in existing_bars.columns:
            existing_bars.filter(pl.col("sec_type") == "stock").write_parquet(bars_target)
    return source


def all_caps(
    markets: tuple[str, ...] = ("SH", "SZ"), *, include_30m: bool = False
) -> tuple:
    """Return the six standard fixture capabilities, optionally with bars:30m."""
    from quantide.data.datasets.ports import DatasetCapability

    caps = [
        DatasetCapability(dataset="calendar", markets=markets),
        DatasetCapability(dataset="security_list", markets=markets),
        DatasetCapability(dataset="bars:1d", markets=markets, interval="1d"),
        DatasetCapability(dataset="adj_factor", markets=markets),
        DatasetCapability(dataset="limit_price", markets=markets),
        DatasetCapability(dataset="st_status", markets=markets),
    ]
    if include_30m:
        caps.append(DatasetCapability(dataset="bars:30m", markets=markets, interval="30m"))
    return tuple(caps)
