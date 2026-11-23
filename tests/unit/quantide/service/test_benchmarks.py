"""Tests for optional backtest benchmarks, local store resolution, and strategy metadata."""

from __future__ import annotations

import datetime as dt
import json
from types import SimpleNamespace

import pandas as pd
import polars as pl
import pytest

from quantide.data.models.entities import Asset
from quantide.data.sqlite import db
from quantide.service import benchmarks
from quantide.service.metrics import metrics
from quantide.strategies.example.dual_ma import DualMAStrategy
from quantide.strategies.example.ml_30m_smoke import LightGBM30mSmokeStrategy
from quantide.strategies.example.ml_momentum_reversal import MLMomentumReversalStrategy
from quantide.strategies.example.monthly_ma import MonthlyMAStrategy


def test_builtin_strategies_declare_id_version_and_chinese_display_name() -> None:
    expected = {
        DualMAStrategy: ("DualMAStrategy", "1.0.0", "双均线择时"),
        MonthlyMAStrategy: ("MonthlyMAStrategy", "1.0.0", "月线均线择时"),
        LightGBM30mSmokeStrategy: ("LightGBM30mSmokeStrategy", "1.1.0", "30 分钟短线择时"),
        MLMomentumReversalStrategy: ("MLMomentumReversalStrategy", "v1.0.0", "机器学习选股"),
    }
    for cls, (strategy_id, version, display_name) in expected.items():
        assert cls.STRATEGY_ID == strategy_id
        assert cls.VERSION == version
        assert cls.DISPLAY_NAME == display_name


def test_portfolio_without_benchmark_returns_empty_and_does_not_fabricate_hs300(monkeypatch) -> None:
    monkeypatch.setattr(
        "quantide.service.strategy_runtime.strategy_runtime_manager.get_backtest_run_or_resolve",
        lambda _pid: None,
    )
    monkeypatch.setattr(
        benchmarks.db,
        "get_portfolio",
        lambda _pid: SimpleNamespace(info=json.dumps({"config": {"fast": 5}})),
    )

    assert benchmarks.portfolio_benchmark("legacy-bt") == ""
    returns, notice = benchmarks.benchmark_returns_frame("", dt.date(2024, 1, 2), dt.date(2024, 1, 5))
    assert returns is None
    assert notice == ""


def test_index_benchmark_reads_from_index_bars_store(monkeypatch) -> None:
    index_df = pl.DataFrame(
        {
            "date": [dt.date(2024, 1, 2), dt.date(2024, 1, 3), dt.date(2024, 1, 4)],
            "sector_id": ["000905.SH"] * 3,
            "close": [5000.0, 5050.0, 5151.0],
        }
    )
    fake_store = SimpleNamespace(get=lambda codes, start, end: index_df if codes == ["000905.SH"] else pl.DataFrame())
    monkeypatch.setattr("quantide.data.get_index_bars_store", lambda: fake_store)

    resolved = benchmarks.load_benchmark_series("000905.SH", dt.date(2024, 1, 2), dt.date(2024, 1, 4))
    assert resolved.code == "000905.SH"
    assert resolved.kind == "index"
    assert "中证500" in resolved.label
    assert resolved.frame.height == 3

    returns, notice = benchmarks.benchmark_returns_frame("000905.SH", dt.date(2024, 1, 2), dt.date(2024, 1, 4))
    assert returns is not None
    assert returns["returns"].to_list() == pytest.approx([0.01, 0.02])
    assert notice == ""


def test_security_benchmark_falls_back_to_local_daily_bars_and_rejects_missing(monkeypatch) -> None:
    fake_index = SimpleNamespace(get=lambda *args, **kwargs: pl.DataFrame())
    monkeypatch.setattr("quantide.data.get_index_bars_store", lambda: fake_index)
    sec_df = pl.DataFrame(
        {
            "date": [dt.date(2024, 1, 2), dt.date(2024, 1, 3)],
            "asset": ["510300.SH", "510300.SH"],
            "close": [3.5, 3.64],
        }
    )
    monkeypatch.setattr(
        benchmarks.daily_bars,
        "get_bars_in_range",
        lambda start, end, assets=None, adjust=None, eager_mode=True: sec_df
        if assets == ["510300.SH"]
        else pl.DataFrame(),
    )

    assert benchmarks.validate_benchmark_selection("510300.SH", dt.date(2024, 1, 2), dt.date(2024, 1, 3)) == "510300.SH"
    with pytest.raises(ValueError, match="无本地行情数据"):
        benchmarks.validate_benchmark_selection("999999.SH", dt.date(2024, 1, 2), dt.date(2024, 1, 3))


def test_zero_variance_benchmark_marks_relative_metrics_na(tmp_path) -> None:
    db.init(str(tmp_path / "bench.db"))
    pid = "flat-bench"
    for index, total in enumerate((100.0, 102.0, 101.0, 104.0), start=1):
        db.upsert_asset(Asset(pid, dt.date(2024, 1, index), 100.0, 100.0, 0.0, 0.0, total))

    flat_bench = pl.DataFrame(
        {
            "dt": [dt.date(2024, 1, 2), dt.date(2024, 1, 3), dt.date(2024, 1, 4)],
            "returns": [0.0, 0.0, 0.0],
        }
    )
    stats = metrics(pid, baseline_returns=flat_bench, allow_partial=True)
    assert isinstance(stats, pd.DataFrame)
    assert stats.loc["Beta", "Value"] == "N/A"
    assert stats.loc["Alpha (ann.)", "Value"] == "N/A"
    assert stats.loc["Correlation", "Value"] == "N/A"
