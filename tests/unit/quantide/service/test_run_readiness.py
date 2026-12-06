"""Shared backtest readiness entry: effective scope from preset/config.

Both the Web form and the CLI resolve the *same* merged config before checking
datasets.  These tests pin the scope resolution (explicit pool, index PIT,
whole-market store) and the preset-first CLI gate.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import polars as pl
import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.data.datasets.readiness import DatasetNotReady
from quantide.data.datasets.registry import RegistryState
from quantide.service import run_readiness
from quantide.service.factor_presets import save_preset
from quantide.service.run_readiness import (
    check_run_readiness,
    require_run_ready,
    resolve_run_scope,
)

START = dt.date(2024, 1, 2)
END = dt.date(2024, 1, 31)


class _Pooled:
    REQUIRED_DATASETS = ("bars:1d",)
    BAR_INTERVAL = "1d"
    PARAMS = {"pool": ["600000.SH", "000001.SZ"]}


class _Indexed:
    REQUIRED_DATASETS = ("bars:1d",)
    BAR_INTERVAL = "1d"
    PARAMS = {"universe_mode": "index_pit", "index_pool_codes": ["000300.SH"]}


class _WholeMarket:
    REQUIRED_DATASETS = ("bars:1d",)
    BAR_INTERVAL = "1d"
    PARAMS = {"universe_mode": "market_cap_trim"}


class _Undeclared:
    pass


def _write_daily(root: Path, assets: tuple[str, ...]) -> None:
    days = (END - START).days + 1
    dates = [
        day
        for offset in range(days)
        if (day := START + dt.timedelta(days=offset)).weekday() < 5
    ]
    frame = pl.DataFrame(
        [
            {
                "date": day,
                "asset": asset,
                "close": 10.0,
            }
            for day in dates
            for asset in assets
        ]
    )
    target = root / "data" / "bars" / "daily" / "partition_key_year=2024"
    target.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(target / "part-0.parquet")


def _write_security_list(root: Path, assets: tuple[str, ...]) -> None:
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"asset": list(assets)}).write_parquet(data / "stock_list.parquet")


def _write_index_weight(root: Path, assets: tuple[str, ...]) -> None:
    frame = pl.DataFrame(
        {
            "date": [dt.datetime(2023, 12, 29)] * len(assets),
            "index_code": ["000300.SH"] * len(assets),
            "con_code": list(assets),
            "weight": [1.0] * len(assets),
        }
    )
    target = root / "data" / "index_weight" / "partition_key_year=2023"
    target.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(target / "part-0.parquet")


@pytest.fixture
def config_home(tmp_path: Path):
    previous = set_app_config_dir_override(tmp_path / "config")
    yield tmp_path / "config"
    set_app_config_dir_override(previous)


def test_explicit_pool_defines_markets(tmp_path):
    scope = resolve_run_scope({}, start=START, end=END, home=tmp_path, strategy_class=_Pooled)
    assert set(scope.assets) == {"600000.SH", "000001.SZ"}
    assert scope.markets == ("SH", "SZ")
    assert scope.universe == "explicit"


def test_index_pit_uses_the_existing_constituent_store(tmp_path):
    _write_index_weight(tmp_path, ("600000.SH", "000036.SH"))
    scope = resolve_run_scope({}, start=START, end=END, home=tmp_path, strategy_class=_Indexed)
    assert scope.markets == ("SH",)
    assert set(scope.assets) == {"600000.SH", "000036.SH"}


def test_missing_index_snapshot_is_unresolved_not_sh(tmp_path):
    scope = resolve_run_scope({}, start=START, end=END, home=tmp_path, strategy_class=_Indexed)
    assert scope.markets == ()
    assert "无法核实" in scope.reason


def test_whole_market_universe_uses_local_window_markets(tmp_path):
    _write_daily(tmp_path, ("600000.SH", "000001.SZ"))
    scope = resolve_run_scope({}, start=START, end=END, home=tmp_path, strategy_class=_WholeMarket)
    assert scope.markets == ("SH", "SZ")
    assert scope.assets == ()


def test_empty_local_store_is_unresolved_not_sh(tmp_path):
    scope = resolve_run_scope({}, start=START, end=END, home=tmp_path, strategy_class=_WholeMarket)
    assert scope.markets == ()
    assert "都没有市场数据" in scope.reason


def test_whole_market_scope_does_not_shrink_to_the_market_with_bars(tmp_path):
    """The security master defines "all A-shares"; SH-only bars cannot pass."""
    _write_security_list(tmp_path, ("600000.SH", "000001.SZ"))
    _write_daily(tmp_path, ("600000.SH",))
    scope = resolve_run_scope({}, start=START, end=END, home=tmp_path, strategy_class=_WholeMarket)
    assert scope.markets == ("SH", "SZ")
    report = check_run_readiness(
        _WholeMarket,
        config={},
        start=START,
        end=END,
        home=tmp_path,
        state=RegistryState(),
        source="tushare",
    )
    assert [(gap.code, gap.market) for gap in report.gaps] == [("missing_market", "SZ")]


def test_check_run_readiness_reports_unresolved_universe(tmp_path):
    report = check_run_readiness(
        _WholeMarket,
        config={},
        start=START,
        end=END,
        home=tmp_path,
        state=RegistryState(),
        source="tushare",
    )
    assert report.gaps[0].code == "unresolved_universe"
    assert report.checked_markets == ()


def test_require_run_ready_rejects_sh_only_store_for_sz(tmp_path):
    _write_daily(tmp_path, ("600000.SH",))
    config = {"pool": ["000001.SZ"]}
    with pytest.raises(DatasetNotReady) as exc:
        require_run_ready(
            _Pooled,
            config=config,
            start=START,
            end=END,
            home=tmp_path,
            state=RegistryState(),
            source="tushare",
        )
    assert "missing_asset" in str(exc.value)
    assert "000001.SZ" in str(exc.value)


def test_require_run_ready_passes_covered_scope(tmp_path):
    _write_daily(tmp_path, ("600000.SH",))
    report = require_run_ready(
        _Pooled,
        config={"pool": ["600000.SH"]},
        start=START,
        end=END,
        home=tmp_path,
        state=RegistryState(),
        source="tushare",
    )
    assert report.ready is True
    assert report.checked_markets == ("SH",)


def test_undeclared_strategy_is_not_gated(tmp_path):
    report = check_run_readiness(
        _Undeclared, config={}, start=START, end=END, home=tmp_path, state=RegistryState()
    )
    assert report.ready is True
    assert report.required == ()


def test_cli_merges_preset_before_checking(tmp_path, config_home, monkeypatch):
    """The CLI must validate the preset's pool, not the strategy defaults."""
    _write_daily(tmp_path, ("600000.SH",))
    save_preset(
        "sz_only",
        "SZ only",
        ["ma20_slope"],
        strategy_params={"pool": ["000001.SZ"]},
    )
    monkeypatch.setattr("quantide.config.settings.get_data_home", lambda: str(tmp_path))
    from quantide.service import research_backtest, research_cli

    called: list[str] = []

    def fake_run(strategy_id: str, **kwargs):
        called.append(strategy_id)
        return {"portfolio_id": "x"}

    monkeypatch.setattr(research_backtest, "run_single_backtest", fake_run)
    with pytest.raises(DatasetNotReady) as exc:
        research_cli.backtest_run_payload(
            "LightGBM1DStrategy",
            start=START,
            end=END,
            preset_id="sz_only",
            params={"pool": ["000001.SZ"]},
        )
    assert "000001.SZ" in str(exc.value)
    assert called == []


def test_cli_reports_missing_preset_before_running(tmp_path, config_home, monkeypatch):
    from quantide.service import research_backtest, research_cli

    called: list[str] = []

    def fake_run(strategy_id: str, **kwargs):
        called.append(strategy_id)
        return {"portfolio_id": "x"}

    monkeypatch.setattr(research_backtest, "run_single_backtest", fake_run)
    with pytest.raises(KeyError):
        research_cli.backtest_run_payload(
            "LightGBM1DStrategy", start=START, end=END, preset_id="missing_preset"
        )
    assert called == []


def test_scope_reports_unrecognised_market_suffix(tmp_path):
    scope = run_readiness.resolve_run_scope(
        {"pool": ["600000.XX"]}, start=START, end=END, home=tmp_path, strategy_class=_Pooled
    )
    assert scope.markets == ()
    assert "无法识别市场" in scope.reason
