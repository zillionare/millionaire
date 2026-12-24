"""Sample-scope planning shared by the in-process and isolated wind tunnels.

This module deliberately imports only ``ports``/``schema`` so the produce child
can plan the parent-verified request set without importing the bundled sample
reader or the comparison modules.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import polars as pl

from quantide.data.datasets.ports import DatasetCapability, DatasetRequest
from quantide.data.datasets.schema import DatasetId, normalize_market

#: Columns the request planner needs from a sample frame; values stay in the
#: sample reader and compare child, never in the scope payload.
SCOPE_COLUMNS: tuple[str, ...] = ("date", "asset", "sec_type", "exchange")


def declared_dates(capability: DatasetCapability) -> tuple[dt.date | None, dt.date | None]:
    """Return the capability's declared ISO start/end as dates."""
    start = dt.date.fromisoformat(capability.start) if capability.start else None
    end = dt.date.fromisoformat(capability.end) if capability.end else None
    return start, end


def _intersect(sample: pl.DataFrame, capability: DatasetCapability) -> pl.DataFrame:
    if sample.is_empty() or "date" not in sample.columns:
        return sample
    start, end = declared_dates(capability)
    frame = sample
    if start is not None:
        frame = frame.filter(pl.col("date").cast(pl.Date) >= start)
    if end is not None:
        frame = frame.filter(pl.col("date").cast(pl.Date) <= end)
    return frame


def _market_filter(sample: pl.DataFrame, capability: DatasetCapability) -> pl.DataFrame:
    markets = capability.normalized_markets()
    if not markets or sample.is_empty():
        return sample
    if "asset" in sample.columns:
        suffixes = pl.col("asset").str.to_uppercase().str.split(".").list.last()
        return sample.filter(suffixes.is_in(sorted(markets)))
    if "exchange" in sample.columns:
        from quantide.data.datasets.schema import exchange_for_market

        exchanges = [exchange_for_market(market) for market in sorted(markets)]
        return sample.filter(pl.col("exchange").is_in(exchanges))
    return sample


def _sec_type_filter(sample: pl.DataFrame, capability: DatasetCapability) -> pl.DataFrame:
    """Keep only sample rows whose ``sec_type`` the capability declares.

    ``security_list`` also honours this: the committed sample contains index
    rows, but a provider that only lists stocks must not be failed for not
    returning indices.  The default declaration is ``("stock",)``.
    """
    if (
        sample.is_empty()
        or "sec_type" not in sample.columns
        or capability.dataset not in {"security_list", "bars:1d", "bars:30m"}
    ):
        return sample
    allowed = list(capability.sec_types or ("stock",))
    return sample.filter(pl.col("sec_type").is_in(allowed))


def sample_scope_for(
    capability: DatasetCapability,
    request: DatasetRequest,
    sample_frames: dict[DatasetId, pl.DataFrame],
) -> pl.DataFrame:
    """Return expected sample rows for one request, without sample-only metadata.

    The slice honours the request's market, asset and date window and the
    capability's ``sec_types``.  ``sec_type`` is dropped for bar datasets so it
    stays a selection key rather than a compared field; ``security_list`` keeps
    it because there it is part of the published contract.
    """
    dataset = capability.dataset
    scope = _request_scope(capability, request)
    sample = sample_frames.get(dataset, pl.DataFrame())
    expected = _sec_type_filter(_market_filter(_intersect(sample, scope), scope), capability)
    if not expected.is_empty() and request.assets and "asset" in expected.columns:
        expected = expected.filter(pl.col("asset").is_in(list(request.assets)))
    if dataset in {"bars:1d", "bars:30m"} and "sec_type" in expected.columns:
        expected = expected.drop("sec_type")
    return expected


def _request_scope(capability: DatasetCapability, request: DatasetRequest) -> DatasetCapability:
    """Narrow the capability to the markets this request actually asked for."""
    if not request.markets:
        return capability
    requested = tuple(normalize_market(market) for market in request.markets)
    return DatasetCapability(
        dataset=capability.dataset,
        markets=requested,
        sec_types=capability.sec_types,
        interval=capability.interval,
        start=request.start if request.start is not None else capability.start,
        end=request.end if request.end is not None else capability.end,
        fields=capability.fields,
        units=capability.units,
        timezone=capability.timezone,
        pit=capability.pit,
        rate_limit=capability.rate_limit,
        permission=capability.permission,
    )


def iso_day(value: Any) -> str:
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    return str(value)[:10]


def slice_bounds(expected: pl.DataFrame) -> tuple[str | None, str | None]:
    """Return the ISO date window of a sample slice, or ``(None, None)``."""
    if expected.is_empty() or "date" not in expected.columns:
        return None, None
    values = expected["date"].drop_nulls()
    if values.is_empty():
        return None, None
    return iso_day(values.min()), iso_day(values.max())


def sample_request(
    capability: DatasetCapability, market: str, sample_frames: dict[DatasetId, Any]
) -> DatasetRequest:
    """Build one market request carrying the sample assets and date window."""
    request = DatasetRequest(
        dataset=capability.dataset, markets=(market,), interval=capability.interval
    )
    expected = sample_scope_for(capability, request, sample_frames)
    assets: tuple[str, ...] = ()
    if "asset" in expected.columns and not expected.is_empty():
        assets = tuple(sorted(expected["asset"].drop_nulls().unique().to_list()))
    start, end = slice_bounds(expected)
    return DatasetRequest(
        dataset=capability.dataset,
        markets=(market,),
        assets=assets,
        start=start if start is not None else capability.start,
        end=end if end is not None else capability.end,
        interval=capability.interval,
    )


def requests_for(
    capability: DatasetCapability, sample_frames: dict[DatasetId, Any]
) -> list[DatasetRequest]:
    """One request per declared market, carrying the sample assets and window."""
    markets = sorted(capability.normalized_markets())
    if capability.dataset == "security_list":
        return [
            DatasetRequest(
                dataset=capability.dataset,
                markets=(market,),
                start=capability.start,
                end=capability.end,
                interval=capability.interval,
            )
            for market in markets
        ]
    return [sample_request(capability, market, sample_frames) for market in markets]


def read_sample_window(
    read: Callable[[DatasetRequest], pl.DataFrame],
    request: DatasetRequest,
    st_sample: pl.DataFrame | None,
) -> pl.DataFrame:
    """Fetch sparse PIT snapshots without expanding years between sample days.

    Keep the same asset universe across dates. The provider never receives
    the expected ST membership. Validation still sees one complete market.
    """
    if request.dataset != "st_status" or st_sample is None or "date" not in st_sample:
        return read(request)
    capability = DatasetCapability(dataset="st_status", markets=request.markets)
    scope = sample_scope_for(capability, request, {"st_status": st_sample})
    days = scope["date"].drop_nulls().unique().sort().to_list()
    if not days:
        return read(request)
    from quantide.data.datasets.validation import validate_frame

    parts = []
    for day in days:
        key = iso_day(day)
        frame = read(replace(request, start=key, end=key))
        # Some adapters return a superset. Keep duplicate keys within the day
        # visible to L1, and never coerce malformed provider columns.
        if frame.schema.get("date") == pl.Date:
            frame = frame.filter(pl.col("date").is_null() | (pl.col("date") == day))
        # Preserve the offending frame for L1 instead of coercing an invalid dtype.
        if validate_frame("st_status", frame):
            return frame
        parts.append(frame)
    return pl.concat(parts, how="diagonal_relaxed")


def scope_payload_rows(frame: pl.DataFrame) -> list[dict[str, Any]]:
    """Serialise only the scope columns so a child can plan without sample values."""
    columns = [name for name in SCOPE_COLUMNS if name in frame.columns]
    if not columns or frame.is_empty():
        return []
    rows: list[dict[str, Any]] = []
    for row in frame.select(columns).iter_rows(named=True):
        item = dict(row)
        if "date" in item and item["date"] is not None:
            item["date"] = iso_day(item["date"])
        rows.append(item)
    return rows


def scope_frames_from_rows(
    payload: dict[str, list[dict[str, Any]]] | None,
) -> dict[DatasetId, pl.DataFrame]:
    """Rebuild planning frames from a serialised scope payload."""
    frames: dict[DatasetId, pl.DataFrame] = {}
    for dataset, rows in (payload or {}).items():
        if isinstance(rows, list) and rows:
            frame = pl.DataFrame(rows)
            if "date" in frame.columns and frame.schema["date"] == pl.Utf8:
                frame = frame.with_columns(pl.col("date").str.to_date())
            frames[dataset] = frame  # type: ignore[index]
        else:
            frames[dataset] = pl.DataFrame()  # type: ignore[index]
    return frames
