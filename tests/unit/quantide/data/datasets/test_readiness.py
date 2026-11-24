"""Consumer-side readiness: declarations, market routing and completeness."""

from __future__ import annotations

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
    declared_datasets,
    markets_for_assets,
    require_ready,
    routing_gaps,
)
from quantide.data.datasets.registry import RegistryState


class _Needs30m:
    REQUIRED_DATASETS = ("bars:1d", "bars:30m")


def _state(**enabled: str) -> RegistryState:
    return RegistryState(enabled=dict(enabled))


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


def test_readiness_combines_routing_and_local_coverage(tmp_path):
    state = _state(**{"bars:1d|SH|1d": "p"})
    report = check_readiness(
        required=("bars:1d",), markets=("SH",), home=tmp_path, state=state
    )
    codes = {gap.code for gap in report.gaps}
    assert codes == {"no_local_data"}
    assert report.ready is False


def test_require_ready_raises_listing_every_gap(tmp_path):
    state = RegistryState()
    report = check_readiness(required=("bars:1d",), markets=("SH",), home=tmp_path, state=state)
    with pytest.raises(DatasetNotReady, match="未就绪"):
        require_ready(report)


def test_require_ready_passes_when_clean():
    from quantide.data.datasets.readiness import ReadinessReport

    require_ready(ReadinessReport(required=("bars:1d",)))


def test_local_coverage_detects_existing_daily_files(tmp_path):
    partition = tmp_path / "data" / "bars" / "daily" / "partition_key_year=2024"
    partition.mkdir(parents=True)
    (partition / "part-0.parquet").write_bytes(b"x")
    report = check_readiness(
        required=("bars:1d",),
        markets=("SH",),
        home=tmp_path,
        state=_state(**{"bars:1d|SH|1d": "p"}),
    )
    assert report.ready


def test_example_pool_has_thirty_shsz_names():
    assert len(EXAMPLE_POOL_30M) == 30
    assert len(set(EXAMPLE_POOL_30M)) == 30
    assert example_pool_markets() == {"SH", "SZ"}
    for asset in EXAMPLE_POOL_30M:
        assert asset.endswith((".SH", ".SZ"))


def test_minute30_modes_are_the_three_documented_choices():
    assert MINUTE30_MODES == ("example_pool", "all_shsz", "none")


class _Undeclared:
    pass


def test_require_strategy_ready_passes_a_strategy_without_a_declaration(tmp_path):
    """Pre-v0.5 strategies declare nothing, so the gate must not block them."""
    from quantide.data.datasets.readiness import require_strategy_ready

    report = require_strategy_ready(_Undeclared, home=tmp_path, state=_state())
    assert report.required == ()
    assert report.ready is True


def test_require_strategy_ready_fails_a_missing_dataset_with_a_remedy(tmp_path):
    from quantide.data.datasets.readiness import require_strategy_ready

    with pytest.raises(DatasetNotReady) as exc:
        require_strategy_ready(
            _Needs30m, markets=("SH",), home=tmp_path, state=_state()
        )
    assert "bars:30m" in str(exc.value)


def test_require_strategy_ready_reports_the_market_that_has_no_provider(tmp_path):
    from quantide.data.datasets.readiness import require_strategy_ready

    state = _state(**{"bars:1d|SH|1d": "p", "bars:30m|SH|30m": "p"})
    with pytest.raises(DatasetNotReady):
        require_strategy_ready(_Needs30m, markets=("SH", "SZ"), home=tmp_path, state=state)


def test_require_strategy_ready_passes_a_fully_covered_strategy(tmp_path):
    from quantide.data.datasets.readiness import require_strategy_ready

    (tmp_path / "data" / "bars" / "daily").mkdir(parents=True)
    (tmp_path / "data" / "bars" / "daily" / "part-0.parquet").write_bytes(b"x")
    (tmp_path / "data" / "bars" / "minute30").mkdir(parents=True)
    (tmp_path / "data" / "bars" / "minute30" / "part-0.parquet").write_bytes(b"x")
    state = _state(**{"bars:1d|SH|1d": "p", "bars:30m|SH|30m": "p"})
    report = require_strategy_ready(_Needs30m, markets=("SH",), home=tmp_path, state=state)
    assert report.ready is True
