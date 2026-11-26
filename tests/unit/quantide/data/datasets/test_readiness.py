"""Consumer-side readiness: declarations, market routing and window coverage."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import polars as pl
import pytest

from quantide.data.datasets.example_pool import (
    EXAMPLE_POOL_30M,
    MINUTE30_MODES,
    example_pool_markets,
)
from quantide.data.datasets.readiness import (
    DatasetNotReady,
    check_readiness,
    completeness_gaps,
    coverage_summary,
    declared_datasets,
    local_coverage_gaps,
    markets_for_assets,
    require_ready,
    routing_gaps,
)
from quantide.data.datasets.registry import (
    ProviderRecord,
    RegistryState,
    save_registry,
)

START = dt.date(2024, 1, 2)
END = dt.date(2024, 1, 31)


class _Needs30m:
    REQUIRED_DATASETS = ("bars:1d", "bars:30m")


class _Undeclared:
    pass


def _state(**enabled: str) -> RegistryState:
    return RegistryState(enabled=dict(enabled))


def _write_daily(root: Path, assets: tuple[str, ...], *, days: int = 5) -> None:
    rows = [
        {
            "date": START + dt.timedelta(days=offset),
            "asset": asset,
            "open": 10.0,
            "high": 10.5,
            "low": 9.5,
            "close": 10.0,
            "volume": 1000.0,
            "amount": 10_000.0,
        }
        for offset in range(days)
        for asset in assets
    ]
    frame = pl.DataFrame(rows)
    target = root / "data" / "bars" / "daily"
    for (year, month), chunk in frame.with_columns(
        pl.col("date").dt.year().alias("_y"), pl.col("date").dt.month().alias("_m")
    ).group_by(["_y", "_m"]):
        path = target / f"partition_key_year={year}" / f"partition_key_month={month:02d}"
        path.mkdir(parents=True, exist_ok=True)
        chunk.drop(["_y", "_m"]).write_parquet(path / "part-0.parquet")


def _write_minute(root: Path, assets: tuple[str, ...]) -> None:
    rows = [
        {
            "date": dt.datetime(2024, 1, 2, 10, 0, tzinfo=dt.timezone(dt.timedelta(hours=8))),
            "asset": asset,
            "open": 10.0,
            "high": 10.5,
            "low": 9.5,
            "close": 10.0,
            "volume": 1000.0,
            "amount": 10_000.0,
        }
        for asset in assets
    ]
    target = root / "data" / "bars" / "minute30" / "partition_key_year=2024"
    target.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows).write_parquet(target / "part-0.parquet")


def _write_calendar(root: Path, *, exchange: str = "SSE") -> None:
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    rows = [
        {"exchange": exchange, "date": START + dt.timedelta(days=offset), "is_open": True}
        for offset in range(5)
    ]
    pl.DataFrame(rows).write_parquet(data / "calendar.parquet")


def _write_security_list(root: Path, assets: tuple[str, ...]) -> None:
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"asset": list(assets)}).write_parquet(data / "stock_list.parquet")


def _write_aux(root: Path, dataset: str, assets: tuple[str, ...], *, value: float = 1.0) -> None:
    rows = [{"date": START, "asset": asset, "value": value, "status": "ok"} for asset in assets]
    frame = pl.DataFrame(rows)
    if dataset == "st_status":
        frame = frame.with_columns(pl.col("value").cast(pl.Boolean).alias("is_st")).select(
            "date", "asset", "is_st", "status"
        )
    elif dataset == "limit_price":
        frame = frame.with_columns(
            pl.col("value").alias("up_limit"), pl.col("value").alias("down_limit")
        ).select("date", "asset", "up_limit", "down_limit", "status")
    else:
        frame = frame.with_columns(pl.col("value").alias("adjust")).select(
            "date", "asset", "adjust", "status"
        )
    target = root / "data" / "aux" / dataset / "partition_key_year=2024"
    target.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(target / "part-0.parquet")


def _seed_complete(root: Path, assets: tuple[str, ...] = ("600000.SH",)) -> None:
    _write_calendar(root)
    _write_security_list(root, assets)
    _write_daily(root, assets)
    for dataset in ("st_status", "limit_price", "adj_factor"):
        _write_aux(root, dataset, assets)


def _record(provider_id: str, dataset: str, markets: tuple[str, ...]) -> ProviderRecord:
    from quantide.data.datasets.ports import DatasetCapability

    return ProviderRecord(
        provider_id=provider_id,
        version="1.0",
        source_hash="h",
        sample_version="v2",
        sample_digest="d",
        checker_version="c",
        fingerprint="f",
        status="PASS",
        checked_at="2024-01-01T00:00:00+00:00",
        capabilities=(DatasetCapability(dataset=dataset, markets=markets, interval="1d"),),
    )


def test_declared_datasets_reads_the_class_attribute():
    assert declared_datasets(_Needs30m) == ("bars:1d", "bars:30m")
    assert declared_datasets(None) == ()


def test_markets_for_assets_is_deduplicated():
    assert markets_for_assets(["600519.SH", "000001.SZ", "600036.SH"]) == ("SH", "SZ")


def test_missing_market_is_a_routing_gap():
    state = _state(**{"bars:1d|SH|1d": "p"})
    gaps = routing_gaps(state, "bars:1d", ("SH", "SZ"))
    assert [gap.market for gap in gaps] == ["SZ"]
    assert gaps[0].code == "no_enabled_provider"
    assert "不会自动换源" in gaps[0].message


def test_all_markets_enabled_has_no_gap():
    state = _state(**{"bars:1d|SH|1d": "p", "bars:1d|SZ|1d": "q"})
    assert routing_gaps(state, "bars:1d", ("SH", "SZ")) == []


def test_completeness_reports_fully_missing_core_dataset():
    state = _state(**{"bars:1d|SH|1d": "p"})
    gaps = completeness_gaps(state, ("SH",), datasets=("bars:1d", "adj_factor"))
    assert [gap.dataset for gap in gaps] == ["adj_factor"]
    assert gaps[0].code == "missing_dataset"


def test_builtin_source_covers_a_default_installation(tmp_path):
    """No extension registry entry is not a rejection: built-ins serve the key."""
    _seed_complete(tmp_path)
    report = check_readiness(
        required=("bars:1d", "security_list", "st_status", "limit_price", "adj_factor"),
        markets=("SH",),
        start=START,
        end=END,
        home=tmp_path,
        state=RegistryState(),
        source="tushare",
    )
    assert report.ready, report.as_dict()
    assert "builtin:tushare" in report.sources


def test_missing_local_data_is_reported_per_dataset(tmp_path):
    report = check_readiness(
        required=("bars:1d",),
        markets=("SH",),
        start=START,
        end=END,
        home=tmp_path,
        state=RegistryState(),
        source="tushare",
    )
    assert {gap.code for gap in report.gaps} == {"no_local_data"}
    assert report.ready is False


def test_directory_without_window_rows_is_not_coverage(tmp_path):
    """A non-empty directory cannot stand in for the requested window."""
    _write_calendar(tmp_path)
    _write_security_list(tmp_path, ("600000.SH",))
    _write_daily(tmp_path, ("600000.SH",))
    report = check_readiness(
        required=("bars:1d",),
        markets=("SH",),
        start=dt.date(2024, 6, 3),
        end=dt.date(2024, 6, 28),
        home=tmp_path,
        state=RegistryState(),
        source="tushare",
    )
    assert [gap.code for gap in report.gaps] == ["missing_window"]


def test_distant_or_other_market_rows_do_not_satisfy_the_scope(tmp_path):
    _write_daily(tmp_path, ("600000.SH",))
    _write_daily(tmp_path, ("000001.SZ",), days=1)
    gaps = local_coverage_gaps(
        "bars:1d",
        markets=("SZ",),
        start=START + dt.timedelta(days=60),
        end=END + dt.timedelta(days=60),
        home=tmp_path,
    )
    assert {gap.code for gap in gaps} == {"missing_window"}


def test_short_assets_are_reported_by_asset(tmp_path):
    _write_daily(tmp_path, ("600000.SH",))
    gaps = local_coverage_gaps(
        "bars:1d",
        assets=("600000.SH", "600036.SH"),
        markets=("SH",),
        start=START,
        end=END,
        home=tmp_path,
    )
    assert [(gap.code, gap.asset) for gap in gaps] == [("missing_asset", "600036.SH")]


def test_sh_only_store_rejects_a_sz_selection(tmp_path):
    _write_daily(tmp_path, ("600000.SH",))
    gaps = local_coverage_gaps("bars:1d", markets=("SH", "SZ"), start=START, end=END, home=tmp_path)
    assert [(gap.code, gap.market) for gap in gaps] == [("missing_market", "SZ")]


def test_merged_daily_aux_columns_are_legal_coverage(tmp_path):
    """ST / limit / adjustment may live only on the merged daily partition."""
    rows = [
        {
            "date": START,
            "asset": "600000.SH",
            "close": 10.0,
            "is_st": False,
            "st_status": "ok",
            "up_limit": 11.0,
            "down_limit": 9.0,
            "limit_status": "ok",
            "adjust": 1.2,
            "adj_status": "ok",
        }
    ]
    target = tmp_path / "data" / "bars" / "daily" / "partition_key_year=2024"
    target.mkdir(parents=True)
    pl.DataFrame(rows).write_parquet(target / "part-0.parquet")
    for dataset in ("st_status", "limit_price", "adj_factor"):
        assert (
            local_coverage_gaps(
                dataset,
                assets=("600000.SH",),
                markets=("SH",),
                start=START,
                end=END,
                home=tmp_path,
            )
            == []
        )


def test_unpublished_aux_rows_do_not_count_as_coverage(tmp_path):
    _write_daily(tmp_path, ("600000.SH",))
    rows = pl.DataFrame(
        {
            "date": [START],
            "asset": ["600000.SH"],
            "up_limit": [None],
            "down_limit": [None],
            "status": ["unpublished"],
        }
    )
    target = tmp_path / "data" / "aux" / "limit_price" / "partition_key_year=2024"
    target.mkdir(parents=True)
    rows.write_parquet(target / "part-0.parquet")
    gaps = local_coverage_gaps(
        "limit_price",
        assets=("600000.SH",),
        markets=("SH",),
        start=START,
        end=END,
        home=tmp_path,
    )
    assert [gap.code for gap in gaps] == ["missing_window"]


def test_builtin_source_missing_market_is_explicit(tmp_path):
    report = check_readiness(
        required=("bars:30m",),
        markets=("SH", "BJ"),
        start=START,
        end=END,
        home=tmp_path,
        state=RegistryState(),
        source="baostock",
    )
    market_gaps = [gap for gap in report.gaps if gap.code == "source_missing_market"]
    assert [gap.market for gap in market_gaps] == ["BJ"]


def test_unregistered_enabled_provider_is_rejected(tmp_path):
    _seed_complete(tmp_path)
    report = check_readiness(
        required=("bars:1d",),
        markets=("SH",),
        start=START,
        end=END,
        home=tmp_path,
        state=_state(**{"bars:1d|SH|1d": "ghost"}),
        source="tushare",
    )
    assert {gap.code for gap in report.gaps} == {"provider_missing"}


def test_stale_provider_is_rejected_before_the_run(tmp_path, monkeypatch):
    _seed_complete(tmp_path)
    state = RegistryState(providers={"ext": _record("ext", "bars:1d", ("SH",))})
    state.enabled["bars:1d|SH|1d"] = "ext"
    monkeypatch.setattr(
        "quantide.data.datasets.readiness.sample_gate", lambda: ("v2", "d", "c", None)
    )
    report = check_readiness(
        required=("bars:1d",),
        markets=("SH",),
        start=START,
        end=END,
        home=tmp_path,
        state=state,
        source="tushare",
    )
    assert [gap.code for gap in report.gaps] == ["provider_stale"]
    assert "STALE" in report.gaps[0].message
    assert "provider check" in report.gaps[0].remedy


def test_scoped_run_never_defaults_to_sh(tmp_path):
    report = check_readiness(
        required=("bars:1d",),
        start=START,
        end=END,
        home=tmp_path,
        state=RegistryState(),
        source="tushare",
        unresolved_reason="指数成分快照缺失",
    )
    assert report.checked_markets == ()
    assert report.gaps[0].code == "unresolved_universe"
    assert "指数成分快照缺失" in report.gaps[0].message


def test_require_ready_raises_listing_every_gap(tmp_path):
    report = check_readiness(
        required=("bars:1d",),
        markets=("SH",),
        start=START,
        end=END,
        home=tmp_path,
        state=RegistryState(),
        source="tushare",
    )
    with pytest.raises(DatasetNotReady, match="未就绪") as exc:
        require_ready(report)
    assert exc.value.cli_diagnostic_code == "INSUFFICIENT_DATA"
    assert "补齐" in str(exc.value)


def test_require_ready_passes_when_clean():
    from quantide.data.datasets.readiness import ReadinessReport

    require_ready(ReadinessReport(required=("bars:1d",)))


def test_require_strategy_ready_passes_a_strategy_without_a_declaration(tmp_path):
    """Pre-v0.5 strategies declare nothing, so the gate must not block them."""
    from quantide.data.datasets.readiness import require_strategy_ready

    report = require_strategy_ready(_Undeclared, home=tmp_path, state=_state())
    assert report.required == ()
    assert report.ready is True


def test_require_strategy_ready_fails_a_missing_dataset_with_a_remedy(tmp_path):
    from quantide.data.datasets.readiness import require_strategy_ready

    with pytest.raises(DatasetNotReady) as exc:
        require_strategy_ready(_Needs30m, markets=("SH",), start=START, end=END, home=tmp_path)
    assert "bars:30m" in str(exc.value)


def test_require_strategy_ready_reports_the_market_that_has_no_source(tmp_path):
    from quantide.data.datasets.readiness import require_strategy_ready

    _seed_complete(tmp_path, ("600000.SH", "000001.SZ"))
    _write_minute(tmp_path, ("600000.SH",))
    with pytest.raises(DatasetNotReady) as exc:
        require_strategy_ready(
            _Needs30m,
            assets=("600000.SH", "000001.SZ"),
            start=START,
            end=END,
            home=tmp_path,
            source="baostock",
        )
    assert "missing_asset" in str(exc.value)
    assert "000001.SZ" in str(exc.value)


def test_require_strategy_ready_passes_a_fully_covered_strategy(tmp_path):
    from quantide.data.datasets.readiness import require_strategy_ready

    _seed_complete(tmp_path)
    _write_minute(tmp_path, ("600000.SH",))
    report = require_strategy_ready(
        _Needs30m, markets=("SH",), start=START, end=END, home=tmp_path, source="baostock"
    )
    assert report.ready is True


def test_registered_current_provider_passes(tmp_path, monkeypatch):
    _seed_complete(tmp_path)
    config_home = tmp_path / "config"
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config_home))
    (config_home / "providers").mkdir(parents=True, exist_ok=True)
    (config_home / "providers" / "ext.py").write_text("VALUE = 1\n", encoding="utf-8")
    state = RegistryState(providers={"ext": _record("ext", "bars:1d", ("SH",))})
    state.enabled["bars:1d|SH|1d"] = "ext"
    monkeypatch.setattr(
        "quantide.data.datasets.readiness.sample_gate", lambda: ("v2", "d", "c", None)
    )
    monkeypatch.setattr(
        "quantide.data.datasets.readiness.stale_reason", lambda *args, **kwargs: None
    )
    report = check_readiness(
        required=("bars:1d",),
        markets=("SH",),
        start=START,
        end=END,
        home=tmp_path,
        state=state,
        source="tushare",
    )
    assert report.ready, report.as_dict()
    assert report.sources == ("provider:ext",)


def test_registered_provider_without_source_is_stale_not_ready(tmp_path, monkeypatch):
    """R-14: a missing provider source cannot be re-fingerprinted → STALE."""
    _seed_complete(tmp_path)
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(tmp_path / "config"))
    state = RegistryState(providers={"ext": _record("ext", "bars:1d", ("SH",))})
    state.enabled["bars:1d|SH|1d"] = "ext"
    monkeypatch.setattr(
        "quantide.data.datasets.readiness.sample_gate", lambda: ("v2", "d", "c", None)
    )
    report = check_readiness(
        required=("bars:1d",),
        markets=("SH",),
        start=START,
        end=END,
        home=tmp_path,
        state=state,
        source="tushare",
    )
    assert report.ready is False


def test_saved_registry_round_trips_for_readiness(tmp_path, monkeypatch):
    _seed_complete(tmp_path)
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(tmp_path / "config"))
    save_registry(_state(**{"bars:1d|SH|1d": "ghost"}))
    report = check_readiness(
        required=("bars:1d",),
        markets=("SH",),
        start=START,
        end=END,
        home=tmp_path,
        source="tushare",
    )
    assert [gap.code for gap in report.gaps] == ["provider_missing"]


def test_coverage_summary_reports_merged_daily_aux(tmp_path):
    _write_daily(tmp_path, ("600000.SH",))
    summary = coverage_summary(tmp_path)
    assert summary["bars:1d"] is True
    assert summary["st_status"] is False


def test_example_pool_has_thirty_shsz_names():
    assert len(EXAMPLE_POOL_30M) == 30
    assert len(set(EXAMPLE_POOL_30M)) == 30
    assert example_pool_markets() == {"SH", "SZ"}
    for asset in EXAMPLE_POOL_30M:
        assert asset.endswith((".SH", ".SZ"))


def test_minute30_modes_are_the_three_documented_choices():
    assert MINUTE30_MODES == ("example_pool", "all_shsz", "none")


def test_security_history_keeps_still_valid_rows_from_old_partitions(tmp_path):
    """R-17: a record valid before the window and still open must not be pruned."""
    root = tmp_path / "data" / "aux" / "security_history"
    # Partition named by valid_from (2020) which is before the 2024 window.
    partition = root / "partition_key_year=2020" / "partition_key_month=01"
    partition.mkdir(parents=True)
    pl.DataFrame(
        {
            "asset": ["600000.SH"],
            "valid_from": [dt.date(2020, 1, 1)],
            "valid_to": [None],
        },
        schema={"asset": pl.Utf8, "valid_from": pl.Date, "valid_to": pl.Date},
    ).write_parquet(partition / "part-0.parquet")

    gaps = local_coverage_gaps(
        "security_history",
        assets=("600000.SH",),
        start=START,
        end=END,
        home=tmp_path,
    )
    # The still-valid record covers 600000.SH, so there is no missing_asset gap.
    assert not any(gap.code == "missing_asset" for gap in gaps)


def test_a_corrupt_partition_is_a_gap_not_silence(tmp_path):
    """R-12: an unreadable partition is reported, never silently dropped."""
    partition = tmp_path / "data" / "bars" / "daily" / "partition_key_year=2024"
    partition.mkdir(parents=True)
    (partition / "part-0.parquet").write_bytes(b"not a parquet file")
    gaps = local_coverage_gaps("bars:1d", markets=("SH",), start=START, end=END, home=tmp_path)
    assert any(gap.code == "corrupt_partition" for gap in gaps)
