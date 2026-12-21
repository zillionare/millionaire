"""Wind-tunnel request scoping: sample assets, date windows and sec_types."""

from __future__ import annotations

import polars as pl

from quantide.data.datasets.ports import DatasetCapability, DatasetRequest
from tests.support.provider_fixture import adapt_provider_source, all_caps
from quantide.data.datasets.samples import load_manifest, read_sample
from quantide.data.datasets.wind_tunnel import (
    L2_MINIMUMS,
    evaluate_provider,
    sample_scope_for,
)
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
    # The default declaration is stock-only: the index rows in the committed
    # sample are not required from a stock list.
    assert set(list_scope["sec_type"].to_list()) == {"stock"}


def test_security_list_index_rows_are_compared_only_when_declared() -> None:
    frames = _sample_frames()
    capability = DatasetCapability(
        dataset="security_list", markets=("SH",), sec_types=("stock", "index")
    )
    scope = sample_scope_for(
        capability, DatasetRequest(dataset="security_list", markets=("SH",)), frames
    )
    assert set(scope["sec_type"].to_list()) == {"stock", "index"}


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


def test_isolated_runner_carries_sample_assets_and_window():
    """Isolated path plan uses the same sample-scope assets/window as in-process."""
    from quantide.service import provider_runner

    frames = _sample_frames()
    capability = DatasetCapability(dataset="bars:1d", markets=("SH",), interval="1d")
    in_process = _requests_for(capability, frames)[0]
    isolated_spec = provider_runner._requests_from_scope(
        [capability],
        {
            "bars:1d": [
                {
                    "date": row["date"].isoformat(),
                    "asset": row["asset"],
                    "sec_type": row["sec_type"],
                }
                for row in frames["bars:1d"].iter_rows(named=True)
            ]
        },
    )[0]
    assert tuple(isolated_spec["assets"]) == in_process.assets
    assert isolated_spec["start"] == in_process.start
    assert isolated_spec["end"] == in_process.end
    assert isolated_spec["assets"]


def test_declared_missing_environment_is_inconclusive_without_reading(tmp_path):
    from pathlib import Path

    from quantide.data.datasets.discovery import LoadedProvider
    from quantide.data.datasets.wind_tunnel import Status, compose_verdict
    from quantide.service.provider_service import _run_checks

    called = False

    class _Probe:
        def __getattr__(self, name):
            if name.startswith("read_"):
                returned = pl.DataFrame()

                def _call(request):
                    nonlocal called
                    called = True
                    return returned

                return _call
            raise AttributeError(name)

    provider = LoadedProvider(
        provider_id="needs_token",
        display_name="needs token",
        version="1.0.0",
        path=Path(tmp_path) / "needs_token.py",
        source_hash="hash",
        capabilities=all_caps(("SH",)),
        provider=_Probe(),
        env_requirements=("MISSING_TOKEN",),
    )
    checks, coverage, first = _run_checks(provider, load_manifest())

    assert called is False
    assert first is None
    assert coverage.rows_compared == 0
    assert compose_verdict(checks) is Status.INCONCLUSIVE
    assert checks[0].details["code"] == "missing_env"
    assert checks[0].details["missing"] == ["MISSING_TOKEN"]


def test_advisory_st_check_never_blocks():
    from quantide.data.datasets.wind_tunnel import Status, WindTunnelCheck, advisory_st_check

    check = WindTunnelCheck(
        check_id="L2.sample",
        layer="L2",
        dataset="st_status",
        required=True,
        status=Status.FAIL,
        message="mismatch",
    )
    advisory = advisory_st_check(check)
    assert advisory.status is Status.WARN
    assert advisory.required is False
    assert advisory.check_id == "L2.sample"


def test_accept_provider_differences_persists_accepted_and_invalidates_on_edit(monkeypatch):
    import textwrap

    import pytest

    from quantide.config.paths import set_app_config_dir_override
    from quantide.data.datasets.registry import (
        ProviderRegistryError,
        load_registry,
    )
    from quantide.data.datasets.samples import read_sample
    from quantide.service import provider_service
    from quantide.service.provider_service import accept_provider_differences
    from quantide.service.provider_sync import sync_provider
    from tests.support.provider_fixture import write_dataset_parquet

    tmp_path = __import__("pathlib").Path(
        __import__("tempfile").mkdtemp(prefix="accept-provider-")
    )
    config = tmp_path / "config"
    market = tmp_path / "market"
    previous = set_app_config_dir_override(config)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(market))
    directory = config / "providers"
    directory.mkdir(parents=True)
    # One tiny non-zero diff would exceed exact tolerance; use bars:1d with a
    # volume rounding offset within 0.1% on <=2% of sample rows.
    bars = read_sample("bars:1d")
    stock_sh = bars.filter(
        (pl.col("sec_type") == "stock") & pl.col("asset").str.ends_with(".SH")
    )
    first_date = stock_sh["date"].min()
    adjusted = bars.with_columns(
        pl.when((pl.col("date") == first_date) & (pl.col("asset") == "600519.SH"))
        .then(pl.col("volume") + 0.02)
        .otherwise(pl.col("volume"))
        .alias("volume")
    )
    write_dataset_parquet(directory, "bars:1d", adjusted)
    (directory / "minor_bars.py").write_text(
        adapt_provider_source(textwrap.dedent(
            """
import pathlib
import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = pathlib.Path(__file__).resolve().parent


def read(request: DatasetRequest) -> pl.DataFrame:
    frame = pl.read_parquet(_HERE / "bars_1d.parquet")
    if request.markets:
        frame = frame.filter(
            pl.col("asset").str.split(".").list.last().is_in(list(request.markets))
        )
    return frame


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="minor_bars",
    capabilities=(
        DatasetCapability(dataset="bars:1d", markets=("SH",), interval="1d"),
    ),
    read=read,
)
"""
        ), directory),
        encoding="utf-8",
    )
    try:
        outcome = accept_provider_differences("minor_bars", directory=directory, isolated=False)
        assert outcome.status.value == "FAIL"
        record = load_registry().providers["minor_bars"]
        assert record.status == "ACCEPTED"
        assert record.accepted_differences is not None
        assert record.accepted_differences["fingerprint"] == record.fingerprint
        assert record.accepted_differences["summary"]["minor_only"] is True

        # ACCEPTED enables and syncs through the same current-fingerprint gate.
        assert provider_service.enable(
            "minor_bars",
            dataset="bars:1d",
            market="SH",
            interval="1d",
            directory=directory,
        ) == "bars:1d|SH|1d"
        plan = sync_provider(
            "minor_bars",
            start="2024-01-01",
            end="2024-01-31",
            directory=directory,
        )
        assert plan.results and plan.results[0].rows_written > 0

        # Any source edit immediately makes the ACCEPTED record STALE.
        provider_file = directory / "minor_bars.py"
        provider_file.write_text(provider_file.read_text() + "\n# edited\n", encoding="utf-8")
        with pytest.raises(ProviderRegistryError, match="STALE"):
            provider_service.enable(
                "minor_bars",
                dataset="bars:1d",
                market="SH",
                interval="1d",
                directory=directory,
            )
        listing = provider_service.list_providers(directory)
        entry = next(item for item in listing["providers"] if item["provider_id"] == "minor_bars")
        assert entry["status"] == "STALE"
    finally:
        set_app_config_dir_override(previous)


def test_accept_provider_differences_rejects_non_minor_and_unit_errors():
    import textwrap

    import pytest

    from quantide.config.paths import set_app_config_dir_override
    from quantide.data.datasets.registry import ProviderRegistryError, load_registry
    from quantide.data.datasets.samples import read_sample
    from quantide.service.provider_service import accept_provider_differences
    from tests.support.provider_fixture import write_dataset_parquet

    root = __import__("pathlib").Path(__import__("tempfile").mkdtemp(prefix="reject-provider-"))
    config = root / "config"
    previous = set_app_config_dir_override(config)
    directory = config / "providers"
    directory.mkdir(parents=True)
    bars = read_sample("bars:1d").filter(pl.col("sec_type") == "stock")
    write_dataset_parquet(directory, "bars:1d", bars.with_columns(
        (pl.col("volume") * 100).alias("volume")
    ))
    (directory / "unit_bars.py").write_text(
        adapt_provider_source(textwrap.dedent(
            """
import pathlib
import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = pathlib.Path(__file__).resolve().parent


def read(request: DatasetRequest) -> pl.DataFrame:
    return pl.read_parquet(_HERE / "bars_1d.parquet")


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="unit_bars",
    capabilities=(DatasetCapability(dataset="bars:1d", markets=("SH", "SZ"), interval="1d"),),
    read=read,
)
"""
        ), directory),
        encoding="utf-8",
    )
    # Also a price mismatch case (not minor).
    price_bars = read_sample("bars:1d").filter(pl.col("sec_type") == "stock")
    write_dataset_parquet(directory, "bars_price", price_bars.with_columns(
        (pl.col("close") + 0.01).alias("close")
    ))
    (directory / "price_bars.py").write_text(
        adapt_provider_source(textwrap.dedent(
            """
import pathlib
import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = pathlib.Path(__file__).resolve().parent


def read(request: DatasetRequest) -> pl.DataFrame:
    return pl.read_parquet(_HERE / "bars_price.parquet")


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="price_bars",
    capabilities=(DatasetCapability(dataset="bars:1d", markets=("SH", "SZ"), interval="1d"),),
    read=read,
)
"""
        ), directory),
        encoding="utf-8",
    )
    try:
        with pytest.raises(ProviderRegistryError, match="轻微"):
            accept_provider_differences("unit_bars", directory=directory, isolated=False)
        with pytest.raises(ProviderRegistryError, match="轻微"):
            accept_provider_differences("price_bars", directory=directory, isolated=False)
        assert load_registry().providers == {}
    finally:
        set_app_config_dir_override(previous)
