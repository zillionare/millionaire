"""Wind-tunnel request scoping: sample assets, date windows and sec_types."""

from __future__ import annotations

import polars as pl

from quantide.data.datasets.ports import DatasetCapability, DatasetRequest
from quantide.data.datasets.samples import read_sample
from quantide.data.datasets.wind_tunnel import (
    L2_MINIMUMS,
    evaluate_provider,
    sample_scope_for,
)
from quantide.data.datasets.samples import load_manifest
from quantide.service.provider_service import _requests_for


def _sample_frames() -> dict[str, pl.DataFrame]:
    return {
        "bars:1d": read_sample("bars:1d"),
        "bars:30m": read_sample("bars:30m"),
        "security_list": read_sample("security_list"),
        "calendar": read_sample("calendar"),
    }


def test_requests_carry_the_sample_assets_and_date_window() -> None:
    frames = _sample_frames()
    capability = DatasetCapability(dataset="bars:1d", markets=("SH",), interval="1d")
    request = _requests_for(capability, frames)[0]

    sh_rows = frames["bars:1d"].filter(
        (pl.col("sec_type") == "stock") & pl.col("asset").str.ends_with(".SH")
    )
    assert set(request.assets) == set(sh_rows["asset"].unique().to_list())
    assert request.start == sh_rows["date"].min().isoformat()
    assert request.end == sh_rows["date"].max().isoformat()
    assert request.markets == ("SH",)


def test_default_sec_types_excludes_index_but_index_declaration_includes_it() -> None:
    frames = _sample_frames()
    stock_only = DatasetCapability(dataset="bars:1d", markets=("SH",), interval="1d")
    with_index = DatasetCapability(
        dataset="bars:1d", markets=("SH",), sec_types=("stock", "index"), interval="1d"
    )
    stock_assets = set(_requests_for(stock_only, frames)[0].assets)
    index_assets = set(_requests_for(with_index, frames)[0].assets)

    assert "000001.SH" not in stock_assets and "000300.SH" not in stock_assets
    assert {"000001.SH", "000300.SH"} <= index_assets
    assert stock_assets < index_assets


def test_security_list_is_requested_per_market_without_asset_filter() -> None:
    frames = _sample_frames()
    capability = DatasetCapability(dataset="security_list", markets=("SH", "SZ"))
    requests = _requests_for(capability, frames)

    assert [request.markets for request in requests] == [("SH",), ("SZ",)]
    assert all(request.assets == () for request in requests)


def test_calendar_request_uses_the_sample_window_without_assets() -> None:
    frames = _sample_frames()
    capability = DatasetCapability(dataset="calendar", markets=("SH",))
    request = _requests_for(capability, frames)[0]
    calendar = frames["calendar"]

    assert request.assets == ()
    assert request.start == calendar["date"].min().isoformat()
    assert request.end == calendar["date"].max().isoformat()


def test_bars_scope_drops_sec_type_but_security_list_keeps_it() -> None:
    frames = _sample_frames()
    bars_cap = DatasetCapability(dataset="bars:1d", markets=("SH",), interval="1d")
    bars_scope = sample_scope_for(
        bars_cap, DatasetRequest(dataset="bars:1d", markets=("SH",), interval="1d"), frames
    )
    list_cap = DatasetCapability(dataset="security_list", markets=("SH",))
    list_scope = sample_scope_for(
        list_cap, DatasetRequest(dataset="security_list", markets=("SH",)), frames
    )

    assert "sec_type" not in bars_scope.columns
    assert "sec_type" in list_scope.columns
    assert set(list_scope["sec_type"].to_list()) == {"stock", "index"}


def test_declared_window_intersects_the_sample_window() -> None:
    frames = _sample_frames()
    capability = DatasetCapability(
        dataset="bars:1d", markets=("SH",), interval="1d",
        start="2024-06-01", end="2024-12-31",
    )
    request = _requests_for(capability, frames)[0]

    # The request window is the sample slice inside the declared bounds.
    assert request.start == "2024-06-03"
    assert request.end == "2024-12-31"


def test_stock_and_index_declaration_compares_index_rows_too() -> None:
    frames = _sample_frames()
    frame = frames["bars:1d"]
    capability = DatasetCapability(
        dataset="bars:1d",
        markets=("SH", "SZ"),
        sec_types=("stock", "index"),
        interval="1d",
    )
    request = _requests_for(capability, frames)[0]
    checks, coverage, first = evaluate_provider(
        provider_id="probe_index",
        capability=capability,
        request=DatasetRequest(
            dataset="bars:1d", markets=capability.markets, interval="1d"
        ),
        read=lambda _request: frame,
        samples=load_manifest(),
        sample_frames=frames,
    )
    rows, days = L2_MINIMUMS["bars:1d"]
    assert first is None
    assert {"000001.SH", "000300.SH"} <= set(request.assets)
    assert coverage.rows_compared >= rows
    assert coverage.days_compared >= days
    assert all(check.status.value == "PASS" for check in checks)
