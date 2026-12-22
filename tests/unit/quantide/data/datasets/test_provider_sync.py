"""Sync gating and scope: only a registered PASS provider writes its own keys."""

from __future__ import annotations

import textwrap
from pathlib import Path

import polars as pl
import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.data.datasets.registry import (
    ProviderRegistryError,
    enable_provider,
    load_registry,
    record_check,
)
from quantide.data.datasets.samples import SAMPLE_VERSION, load_manifest, read_sample
from quantide.data.datasets.schema import schema_for
from quantide.data.datasets.store import read_aux
from quantide.service.provider_sync import SyncRefused, sync_provider
from tests.support.provider_fixture import adapt_provider_source, all_caps, write_dataset_parquet

_GOOD = """
import pathlib

import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = pathlib.Path(__file__).resolve().parent


def read(request: DatasetRequest) -> pl.DataFrame:
    frame = pl.read_parquet(_HERE / "st_status.parquet")
    if request.markets:
        frame = frame.filter(
            pl.col("asset").str.split(".").list.last().is_in(list(request.markets))
        )
    return frame


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="good_st",
    capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
    read=read,
)
"""

_OTHER = """
import pathlib

import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = pathlib.Path(__file__).resolve().parent


def read(request: DatasetRequest) -> pl.DataFrame:
    frame = pl.read_parquet(_HERE / "st_status.parquet")
    return frame.filter(pl.col("asset").str.starts_with("6"))


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="other_st",
    capabilities=(DatasetCapability(dataset="st_status", markets=("SH",)),),
    read=read,
)
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    config = tmp_path / "config"
    market = tmp_path / "market"
    previous = set_app_config_dir_override(config)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(market))
    directory = config / "providers"
    directory.mkdir(parents=True)
    write_dataset_parquet(directory, "st_status", read_sample("st_status"))
    write_dataset_parquet(directory, "calendar", read_sample("calendar"))
    write_dataset_parquet(directory, "bars:1d", read_sample("bars:1d"))
    yield directory, market
    set_app_config_dir_override(previous)


def _write(directory: Path, name: str, body: str) -> None:
    (directory / f"{name}.py").write_text(adapt_provider_source(textwrap.dedent(body), directory), encoding="utf-8")


def _register(provider_id: str, status: str = "PASS", markets=("SH", "SZ")) -> None:
    from quantide.data.datasets.ports import DatasetCapability
    from quantide.data.datasets.wind_tunnel import CHECKER_VERSION, provider_fingerprint

    capabilities = all_caps(markets)
    record_check(
        provider_id=provider_id,
        version="1.0.0",
        source_hash="hash",
        sample_version=SAMPLE_VERSION,
        sample_digest=load_manifest().sample_digest,
        checker_version=CHECKER_VERSION,
        fingerprint=provider_fingerprint(
            source_hash="hash",
            capabilities=capabilities,
            sample_version=SAMPLE_VERSION,
            sample_digest=load_manifest().sample_digest,
            checker_version=CHECKER_VERSION,
        ),
        status=status,
        capabilities=capabilities,
    )


def _current_hash(directory: Path, provider_id: str) -> str:
    from quantide.data.datasets.registry import source_hash_for

    return source_hash_for(directory / f"{provider_id}.py")


def _register_dataset(
    directory: Path, provider_id: str, dataset: str, interval: str | None = None
) -> None:
    """Register a PASS for a provider whose capability is not st_status."""
    from quantide.data.datasets.ports import DatasetCapability
    from quantide.data.datasets.wind_tunnel import CHECKER_VERSION, provider_fingerprint

    capabilities = fixture_caps(dataset, ("SH", "SZ"), interval)
    source_hash = _current_hash(directory, provider_id)
    record_check(
        provider_id=provider_id,
        version="1.0.0",
        source_hash=source_hash,
        sample_version=SAMPLE_VERSION,
        sample_digest=load_manifest().sample_digest,
        checker_version=CHECKER_VERSION,
        fingerprint=provider_fingerprint(
            source_hash=source_hash,
            capabilities=capabilities,
            sample_version=SAMPLE_VERSION,
            sample_digest=load_manifest().sample_digest,
            checker_version=CHECKER_VERSION,
        ),
        status="PASS",
        capabilities=capabilities,
    )


def _register_markets(
    directory: Path,
    provider_id: str,
    dataset: str,
    markets: tuple[str, ...],
    interval: str | None = None,
    st_verified: bool = False,
) -> None:
    """Register a PASS matching the provider's declared markets exactly."""
    from quantide.data.datasets.ports import DatasetCapability
    from quantide.data.datasets.wind_tunnel import CHECKER_VERSION, provider_fingerprint

    capabilities = fixture_caps(dataset, markets, interval)
    source_hash = _current_hash(directory, provider_id)
    record_check(
        provider_id=provider_id,
        version="1.0.0",
        source_hash=source_hash,
        sample_version=SAMPLE_VERSION,
        sample_digest=load_manifest().sample_digest,
        checker_version=CHECKER_VERSION,
        fingerprint=provider_fingerprint(
            source_hash=source_hash,
            capabilities=capabilities,
            sample_version=SAMPLE_VERSION,
            sample_digest=load_manifest().sample_digest,
            checker_version=CHECKER_VERSION,
        ),
        status="PASS",
        capabilities=capabilities,
        st_verified=st_verified,
    )


def _register_current(
    directory: Path, provider_id: str, status="PASS", st_verified: bool = True
) -> None:
    from quantide.data.datasets.ports import DatasetCapability
    from quantide.data.datasets.wind_tunnel import CHECKER_VERSION, provider_fingerprint

    capabilities = all_caps(("SH", "SZ"))
    source_hash = _current_hash(directory, provider_id)
    record_check(
        provider_id=provider_id,
        version="1.0.0",
        source_hash=source_hash,
        sample_version=SAMPLE_VERSION,
        sample_digest=load_manifest().sample_digest,
        checker_version=CHECKER_VERSION,
        fingerprint=provider_fingerprint(
            source_hash=source_hash,
            capabilities=capabilities,
            sample_version=SAMPLE_VERSION,
            sample_digest=load_manifest().sample_digest,
            checker_version=CHECKER_VERSION,
        ),
        status=status,
        capabilities=capabilities,
        st_verified=st_verified,
    )


def test_unregistered_provider_is_refused(env):
    directory, _ = env
    _write(directory, "good_st", _GOOD)
    with pytest.raises(SyncRefused, match="尚未注册"):
        sync_provider("good_st", directory=directory)


def test_stale_provider_is_refused(env):
    directory, _ = env
    _write(directory, "good_st", _GOOD)
    _register("good_st")  # fingerprint source hash "hash" never matches the file
    with pytest.raises(SyncRefused, match="STALE"):
        sync_provider("good_st", directory=directory)


def test_non_pass_provider_is_refused(env):
    directory, _ = env
    _write(directory, "good_st", _GOOD)
    _register_current(directory, "good_st", status="INCONCLUSIVE")
    with pytest.raises(SyncRefused, match="PASS"):
        sync_provider("good_st", directory=directory)


def test_enabled_key_is_written(env):
    directory, market = env
    _write(directory, "good_st", _GOOD)
    _register_current(directory, "good_st")
    enable_provider("good_st", dataset="st_status", market="SH")
    plan = sync_provider("good_st", start="2024-01-01", end="2024-12-31", directory=directory)
    assert plan.allowed == (("st_status", "SH"),)
    assert plan.as_dict()["rows_written"] > 0
    assert not read_aux("st_status", market).is_empty()


def test_unverified_st_is_never_written(env):
    """Only a provider whose st_status matched the sample may persist ST."""
    directory, market = env
    _write(directory, "good_st", _GOOD)
    _register_current(directory, "good_st", st_verified=False)
    enable_provider("good_st", dataset="st_status", market="SH")
    plan = sync_provider("good_st", start="2024-01-01", end="2024-12-31", directory=directory)
    result = plan.results[0]
    assert result.rows_written == 0
    assert "st_unverified" in result.skipped
    assert read_aux("st_status", market).is_empty()


def test_unenabled_market_is_refused_not_written(env):
    directory, market = env
    _write(directory, "good_st", _GOOD)
    _register_current(directory, "good_st")
    enable_provider("good_st", dataset="st_status", market="SH")
    plan = sync_provider("good_st", start="2024-01-01", end="2024-12-31", directory=directory)
    refused_keys = {item["key"] for item in plan.refused}
    assert "st_status|SZ|-" in refused_keys
    assert all(item["code"] == "not_enabled" for item in plan.refused)
    frame = read_aux("st_status", market)
    assert frame.filter(pl.col("asset").str.ends_with(".SZ")).is_empty()


def test_other_providers_key_is_not_overwritten(env):
    directory, _ = env
    _write(directory, "good_st", _GOOD)
    _write(directory, "other_st", _OTHER)
    _register_current(directory, "good_st")
    _register_current(directory, "other_st")
    enable_provider("other_st", dataset="st_status", market="SH")
    plan = sync_provider("good_st", markets=["SH"], directory=directory)
    assert plan.allowed == ()
    assert any(item["key"] == "st_status|SH|-" for item in plan.refused)
    assert load_registry().enabled["st_status|SH|-"] == "other_st"


def test_sync_is_idempotent(env):
    directory, market = env
    _write(directory, "good_st", _GOOD)
    _register_current(directory, "good_st")
    enable_provider("good_st", dataset="st_status", market="SH")
    first = sync_provider("good_st", start="2024-01-01", end="2024-12-31", directory=directory)
    second = sync_provider("good_st", start="2024-01-01", end="2024-12-31", directory=directory)
    assert first.as_dict()["rows_written"] == second.as_dict()["rows_written"]
    frame = read_aux("st_status", market)
    assert frame.select(["date", "asset"]).is_duplicated().sum() == 0


def test_dataset_filter_limits_the_scope(env):
    directory, _ = env
    _write(directory, "good_st", _GOOD)
    _register_current(directory, "good_st")
    enable_provider("good_st", dataset="st_status", market="SH")
    plan = sync_provider(
        "good_st", datasets=["limit_price"], directory=directory
    )
    assert plan.allowed == ()


def test_unknown_provider_raises(env):
    with pytest.raises(ProviderRegistryError, match="找不到"):
        sync_provider("ghost", directory=env[0])


_CALENDAR = """
import pathlib

import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = pathlib.Path(__file__).resolve().parent


def read(request: DatasetRequest) -> pl.DataFrame:
    return pl.read_parquet(_HERE / "calendar.parquet")


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="cal_st",
    capabilities=(DatasetCapability(dataset="calendar", markets=("SH", "SZ")),),
    read=read,
)
"""


def test_calendar_window_filters_returned_rows_without_changing_the_snapshot(env):
    """AC-5227: `--start/--end` narrows calendar rows, it never rewrites the snapshot.

    A calendar/security_list provider hands back a full snapshot; the sync
    reports only the rows inside the requested window, and the same call with
    no window reports the whole snapshot.  Neither path changes the other's
    semantics.
    """
    from quantide.data.datasets.ports import DatasetCapability
    from quantide.data.datasets.registry import source_hash_for
    from quantide.data.datasets.wind_tunnel import CHECKER_VERSION, provider_fingerprint

    directory, _ = env
    _write(directory, "cal_st", _CALENDAR)
    capabilities = all_caps(("SH", "SZ"))
    source_hash = source_hash_for(directory / "cal_st.py")
    record_check(
        provider_id="cal_st",
        version="1.0.0",
        source_hash=source_hash,
        sample_version=SAMPLE_VERSION,
        sample_digest=load_manifest().sample_digest,
        checker_version=CHECKER_VERSION,
        fingerprint=provider_fingerprint(
            source_hash=source_hash,
            capabilities=capabilities,
            sample_version=SAMPLE_VERSION,
            sample_digest=load_manifest().sample_digest,
            checker_version=CHECKER_VERSION,
        ),
        status="PASS",
        capabilities=capabilities,
    )
    enable_provider("cal_st", dataset="calendar", market="SH")

    import datetime as dt

    snapshot_path = env[1] / "data" / "calendar.parquet"
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    seed_snapshot = pl.DataFrame(
        {"exchange": ["SSE"], "date": [dt.date(2020, 1, 2)], "is_open": [True]}
    )
    seed_snapshot.write_parquet(snapshot_path)

    full = sync_provider("cal_st", directory=directory)
    windowed = sync_provider(
        "cal_st", start="2024-01-01", end="2024-06-30", directory=directory
    )
    assert full.results[0].rows_written > 0
    assert windowed.results[0].rows_written > 0
    assert full.results[0].rows_received > windowed.results[0].rows_received > 0
    merged = pl.read_parquet(snapshot_path)
    assert dt.date(2020, 1, 2) in merged["date"].to_list()
    assert merged["date"].max() >= dt.date(2024, 1, 1)
    # The window is an upsert, so re-running it is stable.
    before_again = snapshot_path.read_bytes()
    again = sync_provider(
        "cal_st", start="2024-01-01", end="2024-06-30", directory=directory
    )
    assert again.results[0].rows_written > 0
    assert snapshot_path.read_bytes() == before_again


def test_out_of_market_rows_are_refused_not_written(env):
    """R-15: an SH-only provider returning SZ rows must not overwrite SZ data."""
    directory, market = env
    # A provider enabled for SH that returns both SH and SZ rows.
    _write(
        directory,
        "leaky_st",
        """
import pathlib

import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = pathlib.Path(__file__).resolve().parent


def read(request: DatasetRequest) -> pl.DataFrame:
    return pl.read_parquet(_HERE / "st_status.parquet")


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="leaky_st",
    capabilities=(DatasetCapability(dataset="st_status", markets=("SH",)),),
    read=read,
)
""",
    )
    _register_markets(directory, "leaky_st", "st_status", ("SH",), st_verified=True)
    enable_provider("leaky_st", dataset="st_status", market="SH")
    plan = sync_provider("leaky_st", start="2024-01-01", end="2024-12-31", directory=directory)
    assert any("refused_market_rows" in item for result in plan.results for item in result.skipped)
    frame = read_aux("st_status", market)
    assert not frame.is_empty()
    assert not frame.filter(pl.col("asset").str.ends_with(".SH")).is_empty()
    assert frame.filter(pl.col("asset").str.ends_with(".SZ")).is_empty()


def test_minute_dataset_is_written_to_the_minute_store(env):
    """bars:30m is optional but writable; it lands in data/bars/minute30."""
    directory, _ = env
    _write(
        directory,
        "minute_st",
        """
import pathlib

import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = pathlib.Path(__file__).resolve().parent


def read(request: DatasetRequest) -> pl.DataFrame:
    return pl.read_parquet(_HERE / "bars_30m.parquet")


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="minute_st",
    capabilities=(
        DatasetCapability(dataset="bars:30m", markets=("SH", "SZ"), interval="30m"),
    ),
    read=read,
)
""",
    )
    from quantide.data.datasets.samples import read_sample
    from tests.support.provider_fixture import adapt_provider_source, all_caps, write_dataset_parquet

    write_dataset_parquet(directory, "bars:30m", read_sample("bars:30m"))
    _register_dataset(directory, "minute_st", "bars:30m", "30m")
    enable_provider("minute_st", dataset="bars:30m", market="SH", interval="30m")
    plan = sync_provider("minute_st", start="2024-01-01", end="2024-12-31", directory=directory)
    assert plan.results[0].rows_written > 0
    assert "not_writable" not in plan.results[0].skipped
    minute_root = env[1] / "data" / "bars" / "minute30"
    assert any(minute_root.rglob("*.parquet"))

    from quantide.service.provider_sync import sync_provider_isolated

    outcome = sync_provider_isolated(
        "minute_st", start="2024-01-01", end="2024-12-31", directory=directory
    )
    assert outcome.status == "succeeded"
    assert outcome.ok is True


def test_multi_slice_partial_failure_is_reported_not_succeeded(env):
    """R-16: when one slice succeeds and a later slice raises, report partial + slices."""
    from quantide.service.provider_sync import sync_provider_isolated

    directory, market = env
    _write(
        directory,
        "multi_partial_st",
        """
import pathlib

import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = pathlib.Path(__file__).resolve().parent


def read(request: DatasetRequest) -> pl.DataFrame:
    if request.markets == ("SZ",):
        raise RuntimeError("sz slice failed")
    frame = pl.read_parquet(_HERE / "st_status.parquet")
    return frame.filter(pl.col("asset").str.ends_with(".SH"))


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="multi_partial_st",
    capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
    read=read,
)
""",
    )
    _register(provider_id="multi_partial_st")
    from quantide.data.datasets.ports import DatasetCapability
    from quantide.data.datasets.wind_tunnel import CHECKER_VERSION, provider_fingerprint

    source_hash = _current_hash(directory, "multi_partial_st")
    capabilities = all_caps(("SH", "SZ"))
    record_check(
        provider_id="multi_partial_st",
        version="1.0.0",
        source_hash=source_hash,
        sample_version=SAMPLE_VERSION,
        sample_digest=load_manifest().sample_digest,
        checker_version=CHECKER_VERSION,
        fingerprint=provider_fingerprint(
            source_hash=source_hash,
            capabilities=capabilities,
            sample_version=SAMPLE_VERSION,
            sample_digest=load_manifest().sample_digest,
            checker_version=CHECKER_VERSION,
        ),
        status="PASS",
        capabilities=capabilities,
        st_verified=True,
    )
    enable_provider("multi_partial_st", dataset="st_status", market="SH")
    enable_provider("multi_partial_st", dataset="st_status", market="SZ")

    outcome = sync_provider_isolated(
        "multi_partial_st", start="2024-01-01", end="2024-12-31", directory=directory
    )
    assert outcome.status == "partial"
    assert outcome.ok is False
    assert outcome.plan is not None
    assert len(outcome.plan.written_slices) == 1
    assert outcome.plan.written_slices[0]["market"] == "SH"
    assert len(outcome.plan.failed_slices) == 1
    assert outcome.plan.failed_slices[0]["market"] == "SZ"
    assert not read_aux("st_status", market).is_empty()


def test_bars_1d_sync_writes_daily_bars_preserving_existing_aux_columns_and_reads_back(env):
    """bars:1d writes data/bars/daily, keeps existing aux columns, and is factor-ready."""
    import datetime as dt

    import polars as pl

    from quantide.data.datasets.samples import read_sample
    from quantide.data.datasets.store import daily_bars_root
    from quantide.data.models.daily_bars import DailyBars
    from quantide.factors import compute_alpha_features

    directory, market = env
    # This provider claims ST on every bar, but only a verified st_status
    # declaration may persist it; the physical column must stay NULL.
    sample = read_sample("bars:1d").with_columns(pl.lit(True, dtype=pl.Boolean).alias("is_st"))
    write_dataset_parquet(directory, "bars:1d", sample)
    _write(
        directory,
        "bars_st",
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
    provider_id="bars_st",
    capabilities=(
        DatasetCapability(dataset="bars:1d", markets=("SH", "SZ"), interval="1d"),
    ),
    read=read,
)
""",
    )
    _register_dataset(directory, "bars_st", "bars:1d", "1d")
    enable_provider("bars_st", dataset="bars:1d", market="SH", interval="1d")
    enable_provider("bars_st", dataset="adj_factor", market="SH")
    enable_provider("bars_st", dataset="limit_price", market="SH")

    # Seed one existing partition row that the provider sync must upsert.
    root = daily_bars_root(market)
    target = root / "partition_key_year=2024" / "partition_key_month=05" / "part-0.parquet"
    target.parent.mkdir(parents=True, exist_ok=True)
    existing_date = sample.filter(
        (pl.col("asset") == "600519.SH") & (pl.col("date") == dt.date(2024, 5, 6))
    )["date"][0]
    pl.DataFrame(
        [
            {
                "date": existing_date,
                "asset": "600519.SH",
                "open": 1.0,
                "high": 1.0,
                "low": 1.0,
                "close": 1.0,
                "volume": 1.0,
                "amount": 1.0,
                "adjust": 2.5,
                "is_st": True,
                "up_limit": 11.0,
                "down_limit": 9.0,
            }
        ]
    ).with_columns(pl.col("date").cast(pl.Date)).write_parquet(target)

    plan = sync_provider(
        "bars_st", datasets=["bars:1d"], start="2024-01-01", end="2024-12-31",
        directory=directory,
    )
    if not plan.results:
        raise AssertionError(plan.failed_slices)
    result = plan.results[0]
    assert result.dataset == "bars:1d"
    assert result.rows_written > 0
    assert result.rows_merged_into_daily == result.rows_written
    assert result.rows_written_to_aux == 0
    assert "not_writable" not in result.skipped

    # The incoming minimum daily row replaces the seeded row; the partition is
    # rewritten in the single 12-column physical layout.
    stored = pl.read_parquet(target)
    assert stored.columns == list(schema_for("bars:1d").columns) + [
        "adjust",
        "is_st",
        "up_limit",
        "down_limit",
    ] or list(stored.columns) == [
        "date", "asset", "open", "high", "low", "close", "volume", "amount",
        "adjust", "is_st", "up_limit", "down_limit",
    ]
    row = stored.filter(
        (pl.col("asset") == "600519.SH") & (pl.col("date") == existing_date)
    ).row(0, named=True)
    expected = sample.filter(
        (pl.col("asset") == "600519.SH") & (pl.col("date") == existing_date)
    ).row(0, named=True)
    assert row["adjust"] > 0
    assert row["close"] == expected["close"]
    # Unverified ST is never persisted: the physical column stays NULL.
    assert row["is_st"] is None

    # Real DailyBars reads the partitions back and built-in factors compute.
    calendar_path = market / "data" / "calendar.parquet"
    calendar_path.parent.mkdir(parents=True, exist_ok=True)
    dates = sorted(set(sample["date"].to_list()))
    pl.DataFrame({"date": dates}).with_columns(
        pl.col("date").cast(pl.Date), pl.lit(1, dtype=pl.Int64).alias("is_open")
    ).write_parquet(calendar_path)
    reader = DailyBars()
    reader.connect(root, calendar_path, fetch_missing=False)
    frame = reader.get_bars_in_range(dt.date(2024, 1, 1), dt.date(2024, 12, 31), adjust=None)
    assert not frame.is_empty()
    assert "adjust" in frame.columns
    assert frame.filter(pl.col("asset") == "600519.SH").height > 0

    stock = frame.filter(pl.col("asset").str.starts_with("600")).sort(["asset", "date"])
    features = compute_alpha_features(stock)
    assert not features.is_empty()
    assert "ma10_slope" in features.columns
    assert features["close"].is_not_null().any()


def test_asset_scope_is_enforced_even_when_provider_ignores_it(env):
    """A one-asset sample sync must not write the provider's whole market."""
    import datetime as dt

    directory, market = env
    sample = read_sample("bars:1d")
    write_dataset_parquet(directory, "bars:1d", sample)
    _write(
        directory,
        "leaky_bars",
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
    # Deliberately ignore request.assets: the framework must still filter.
    return frame


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="leaky_bars",
    capabilities=(
        DatasetCapability(dataset="bars:1d", markets=("SH",), interval="1d"),
    ),
    read=read,
)
""",
    )
    _register_markets(directory, "leaky_bars", "bars:1d", ("SH",), "1d")
    enable_provider("leaky_bars", dataset="bars:1d", market="SH", interval="1d")

    plan = sync_provider(
        "leaky_bars",
        start="2024-01-01",
        end="2024-12-31",
        assets=["600519.SH"],
        directory=directory,
    )
    result = plan.results[0]
    assert any(item.startswith("refused_assets:") for item in result.skipped)
    frame = pl.read_parquet(
        market
        / "data"
        / "bars"
        / "daily"
        / "partition_key_year=2024"
        / "partition_key_month=05"
        / "part-0.parquet"
    )
    assert set(frame["asset"].unique().to_list()) == {"600519.SH"}
    assert frame.filter(pl.col("date") >= dt.date(2024, 1, 1)).height > 0


def test_daily_bars_scans_and_saves_across_provider_and_legacy_schemas(tmp_path):
    """Every read/write partition keeps the single 12-column physical schema."""
    import datetime as dt

    from quantide.data.models.daily_bars import DailyBars

    root = tmp_path / "daily"
    oct_file = root / "partition_key_year=2025" / "partition_key_month=10" / "part-0.parquet"
    nov_file = root / "partition_key_year=2025" / "partition_key_month=11" / "part-0.parquet"
    oct_file.parent.mkdir(parents=True)
    nov_file.parent.mkdir(parents=True)

    # Legacy 12-column partition (e.g. Tushare)
    pl.DataFrame(
        [
            {
                "date": dt.date(2025, 10, 31),
                "asset": "000001.SZ",
                "open": 10.0,
                "high": 10.2,
                "low": 9.9,
                "close": 10.1,
                "volume": 100.0,
                "amount": 1010.0,
                "adjust": 1.0,
                "is_st": False,
                "up_limit": 11.11,
                "down_limit": 9.09,
            }
        ]
    ).write_parquet(oct_file)

    # Wider 18-column partition (after write_daily_bars)
    pl.DataFrame(
        [
            {
                "date": dt.date(2025, 11, 3),
                "asset": "000001.SZ",
                "open": 10.1,
                "high": 10.3,
                "low": 10.0,
                "close": 10.2,
                "volume": 120.0,
                "amount": 1224.0,
                "price_status": "ok",
                "turnover_rate": 0.5,
                "turnover_status": "ok",
                "adjust": 1.0,
                "is_st": False,
                "up_limit": 11.22,
                "down_limit": 9.18,
                "st_status": "ok",
                "limit_status": "ok",
                "adj_status": "ok",
            }
        ]
    ).write_parquet(nov_file)

    calendar_path = tmp_path / "calendar.parquet"
    pl.DataFrame(
        {
            "date": [dt.date(2025, 10, 31), dt.date(2025, 11, 3), dt.date(2025, 11, 4)],
            "is_open": [1, 1, 1],
        }
    ).write_parquet(calendar_path)

    reader = DailyBars()
    reader.connect(root, calendar_path, fetch_missing=False)
    counts = reader.rec_counts_per_date()
    assert counts == {dt.date(2025, 10, 31): 1, dt.date(2025, 11, 3): 1}

    frame = reader.get_bars_in_range(dt.date(2025, 10, 1), dt.date(2025, 11, 30), adjust=None)
    assert frame.height == 2

    # Appending a 12-column row into the wider November partition preserves status columns.
    incoming = pl.DataFrame(
        [
            {
                "date": dt.date(2025, 11, 4),
                "asset": "000001.SZ",
                "open": 10.2,
                "high": 10.4,
                "low": 10.1,
                "close": 10.3,
                "volume": 130.0,
                "amount": 1339.0,
                "adjust": 1.0,
                "is_st": False,
                "up_limit": 11.33,
                "down_limit": 9.27,
            }
        ]
    )
    reader._save_as_partition(incoming)
    nov_after = pl.read_parquet(nov_file).sort("date")
    assert nov_after.height == 2
    assert "adjust" in nov_after.columns
    assert nov_after.filter(pl.col("date") == dt.date(2025, 11, 3))["adjust"].item() == 1.0


def test_daily_sync_splits_windows_and_releases_provider_cache(tmp_path, monkeypatch):
    """Historical daily writes keep one bounded window in provider memory."""
    import datetime as dt

    from quantide.data.datasets.ports import DatasetCapability
    from quantide.data.datasets.store import SyncResult
    from quantide.service import provider_sync

    class _Provider:
        provider = type("_Source", (), {"_cache": {"stale": [1, 2, 3]}})()
        capabilities = (
            DatasetCapability(dataset="bars:1d", markets=("SH",), interval="1d"),
        )

    calls: list[tuple[dt.date | None, dt.date | None]] = []

    def _fake_execute(_provider, _capability, _market, bounds, _home, _prior, _assets):
        calls.append(bounds)
        return SyncResult("bars:1d", 1, 1, 0, rows_received=1), None

    monkeypatch.setattr(provider_sync, "_execute_slice", _fake_execute)
    plan = provider_sync.SyncPlan(allowed=(("bars:1d", "SH"),))
    results, written, failed = provider_sync._run_writes(
        _Provider(),
        plan,
        (dt.date(2024, 1, 1), dt.date(2024, 3, 31)),
        tmp_path,
    )

    assert len(calls) == 3
    assert calls[0] == (dt.date(2024, 1, 1), dt.date(2024, 1, 31))
    assert calls[-1] == (dt.date(2024, 3, 3), dt.date(2024, 3, 31))
    assert results[0].rows_written == 3
    assert results[0].rows_received == 3
    assert written[0]["rows_written"] == 3
    assert failed == []
    assert _Provider.provider._cache == {}


def fixture_caps(dataset: str, markets: tuple[str, ...], interval: str | None = None):
    from quantide.data.datasets.ports import DatasetCapability

    caps = list(all_caps(markets, include_30m=dataset == "bars:30m"))
    if not any(item.dataset == dataset and item.interval == interval for item in caps):
        kwargs = {"interval": interval} if interval else {}
        caps.append(DatasetCapability(dataset=dataset, markets=markets, **kwargs))
    return tuple(caps)
