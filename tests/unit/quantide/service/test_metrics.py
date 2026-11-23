import datetime
import json
import tempfile
from pathlib import Path

import pandas as pd
import polars as pl
import pytest

from quantide.core.enums import BidType, OrderSide
from quantide.data.models import Asset, Order, Position, Trade
from quantide.data.sqlite import db
from quantide.service.metrics import bills, metrics

BASELINE_PATH = (
    Path(__file__).resolve().parents[3]
    / "assets"
    / "baselines"
    / "dual_ma_2024.backtest.json"
)


def _load_dual_ma_baseline() -> dict:
    return json.loads(BASELINE_PATH.read_text())


@pytest.fixture(scope="function")
def setup_db():
    """Set up an isolated DB for each metrics test, then restore the
    session-level DB so subsequent tests aren't polluted."""
    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = Path(temp_dir) / "test_metrics.db"
        # Capture the current DB state so we can restore it after this test.
        original_path = db.db_path if hasattr(db, "db_path") else None
        original_initialized = getattr(db, "_initialized", False)
        db.init(db_path)
        yield db
        # Restore the previous DB state for subsequent tests in the suite.
        db.close()
        try:
            db._initialized = False
            if original_path is not None:
                db.init(original_path)
            elif original_initialized:
                # Re-initialize to whatever default path was used.
                db._initialized = True
        except Exception:
            # If restoration fails, mark as uninitialized so the next
            # test re-initializes from scratch.
            db._initialized = False


def test_bills(setup_db):
    portfolio_id = "test_p"
    tm = datetime.datetime(2024, 1, 1, 10, 0)
    dt = tm.date()

    # 1. 准备当前组合的数据
    db.insert_order(
        Order(
            portfolio_id,
            "000001.SZ",
            OrderSide.BUY,
            100,
            BidType.MARKET,
            tm=tm,
            qtoid="o1",
        )
    )
    db.insert_trades(
        Trade(
            portfolio_id,
            "t1",
            "o1",
            "f1",
            "000001.SZ",
            100,
            10.0,
            1000.0,
            tm,
            OrderSide.BUY,
            "c1",
        )
    )
    db.upsert_positions(
        Position(portfolio_id, dt, "000001.SZ", 100, 100, 10.0, 0.0, 1000.0)
    )
    db.upsert_asset(Asset(portfolio_id, dt, 1000000.0, 1000000.0, 0.0, 0.0, 1000000.0))

    # 2. 准备另一个组合的数据以验证过滤
    other_p = "other_p"
    db.insert_order(
        Order(
            other_p, "000002.SZ", OrderSide.BUY, 200, BidType.MARKET, tm=tm, qtoid="o2"
        )
    )
    db.insert_trades(
        Trade(
            other_p,
            "t2",
            "o2",
            "f2",
            "000002.SZ",
            200,
            20.0,
            4000.0,
            tm,
            OrderSide.BUY,
            "c2",
        )
    )

    # 3. 调用 bills
    res = bills(portfolio_id)

    # 4. 验证
    assert isinstance(res, dict)
    assert len(res["orders"]) == 1
    assert res["orders"]["portfolio_id"][0] == portfolio_id
    assert len(res["trades"]) == 1
    assert res["trades"]["portfolio_id"][0] == portfolio_id
    assert len(res["positions"]) == 1
    assert len(res["assets"]) == 1


def test_metrics_basic(setup_db):
    portfolio_id = "test_metrics_p"

    # 准备 5 天的资产数据以计算收益率
    for i in range(5):
        dt = datetime.date(2024, 1, i + 1)
        total = 1000000.0 * (1 + 0.01 * i)  # 每日增长
        db.upsert_asset(Asset(portfolio_id, dt, 1000000.0, 1000000.0, 0.0, 0.0, total))

    # 调用 metrics
    stats = metrics(portfolio_id)

    assert isinstance(stats, pd.DataFrame)
    assert list(stats.columns) == ["Value"]
    # 验证包含核心指标
    assert "Sharpe Ratio" in stats.index
    assert "Total Return" in stats.index
    assert "Average Return" in stats.index
    assert "Payoff Ratio" in stats.index
    assert "Daily Value at Risk" in stats.index
    assert stats.loc["CAGR", "Value"].endswith("%")


def test_metrics_with_benchmark(setup_db):
    portfolio_id = "test_bench_p"

    # 准备策略资产数据 (1月1日到1月5日)
    for i in range(5):
        dt = datetime.date(2024, 1, i + 1)
        total = 1000000.0 * (1 + 0.01 * i)
        db.upsert_asset(Asset(portfolio_id, dt, 1000000.0, 1000000.0, 0.0, 0.0, total))

    # 准备基准数据 (范围必须覆盖 1月2日到1月5日，因为收益率是从第二天开始的)
    bench_data = pl.DataFrame(
        {
            "dt": [
                datetime.date(2024, 1, 1),
                datetime.date(2024, 1, 2),
                datetime.date(2024, 1, 3),
                datetime.date(2024, 1, 4),
                datetime.date(2024, 1, 5),
            ],
            "returns": [0.001, 0.002, 0.001, 0.003, 0.002],
        }
    )

    stats = metrics(portfolio_id, baseline_returns=bench_data)

    assert isinstance(stats, pd.DataFrame)
    assert list(stats.columns) == ["Value"]
    assert "Excess Return (ann.)" in stats.index
    assert "Beta" in stats.index


def test_metrics_insufficient_benchmark(setup_db):
    portfolio_id = "test_fail_p"

    # 策略日期 1-5
    for i in range(5):
        db.upsert_asset(
            Asset(
                portfolio_id,
                datetime.date(2024, 1, i + 1),
                100.0,
                100.0,
                0.0,
                0.0,
                100.0,
            )
        )

    # 基准日期不足 (缺 1月5日)
    bench_data = pl.DataFrame(
        {
            "dt": [
                datetime.date(2024, 1, 1),
                datetime.date(2024, 1, 2),
                datetime.date(2024, 1, 3),
                datetime.date(2024, 1, 4),
            ],
            "returns": [0.01, 0.01, 0.01, 0.01],
        }
    )

    with pytest.raises(ValueError, match="is insufficient"):
        metrics(portfolio_id, baseline_returns=bench_data)


def test_metrics_empty_data(setup_db):
    # 数据不足（少于 2 天无法计算收益率）
    db.upsert_asset(
        Asset("empty", datetime.date(2024, 1, 1), 100.0, 100.0, 0.0, 0.0, 100.0)
    )
    assert metrics("empty") is None


def test_metrics_include_trade_quality_distribution_stats(setup_db):
    portfolio_id = "test_distribution_metrics_p"
    totals = [100.0, 110.0, 99.0, 108.9]

    for index, total in enumerate(totals, start=1):
        db.upsert_asset(
            Asset(
                portfolio_id,
                datetime.date(2024, 1, index),
                100.0,
                100.0,
                0.0,
                0.0,
                total,
            )
        )

    stats = metrics(portfolio_id)

    assert stats.loc["Average Return", "Value"] == "3.33%"
    assert stats.loc["Average Win", "Value"] == "10.00%"
    assert stats.loc["Average Loss", "Value"] == "-10.00%"
    assert stats.loc["Best Day", "Value"] == "10.00%"
    assert stats.loc["Worst Day", "Value"] == "-10.00%"
    assert stats.loc["Profit Factor", "Value"] == "2.00"
    assert stats.loc["Payoff Ratio", "Value"] == "1.00"
    assert stats.loc["Tail Ratio", "Value"] == "1.25"
    assert stats.loc["Daily Value at Risk", "Value"] == "-8.00%"


def test_metrics_match_dual_ma_demo_baseline(setup_db):
    baseline = _load_dual_ma_baseline()
    portfolio_id = "dual_ma_demo_metrics_p"

    for row in baseline["equity_curve"]:
        db.upsert_asset(
            Asset(
                portfolio_id,
                datetime.date.fromisoformat(row["dt"]),
                baseline["strategy"]["initial_cash"],
                row["cash"],
                0.0,
                row["market_value"],
                row["total"],
            )
        )

    stats = metrics(portfolio_id)

    assert stats.loc["Start Date", "Value"] == baseline["metrics"]["raw"]["start_date"]
    assert stats.loc["End Date", "Value"] == baseline["metrics"]["raw"]["end_date"]
    assert stats.loc["Total Trading Days", "Value"] == baseline["metrics"]["raw"]["trading_days"]
    assert stats.loc["Total Return", "Value"] == baseline["metrics"]["formatted"]["Total Return"]
    assert stats.loc["CAGR", "Value"] == baseline["metrics"]["formatted"]["CAGR"]
    assert stats.loc["Volatility (ann.)", "Value"] == baseline["metrics"]["formatted"]["Volatility (ann.)"]
    assert stats.loc["Sharpe Ratio", "Value"] == baseline["metrics"]["formatted"]["Sharpe Ratio"]
    assert stats.loc["Max Drawdown", "Value"] == baseline["metrics"]["formatted"]["Max Drawdown"]
    assert stats.loc["Win Rate (Daily)", "Value"] == "24.74%"


def test_metrics_flat_equity_curve_reports_zero_volatility(setup_db):
    portfolio_id = "flat_equity_metrics_p"

    for index in range(3):
        db.upsert_asset(
            Asset(
                portfolio_id,
                datetime.date(2024, 1, index + 1),
                100.0,
                100.0,
                0.0,
                0.0,
                100.0,
            )
        )

    stats = metrics(portfolio_id)

    assert stats.loc["Volatility (ann.)", "Value"] == "0.00%"
    assert stats.loc["Sharpe Ratio", "Value"] == "N/A"
    assert stats.loc["Max Drawdown", "Value"] == "0.00%"
    assert stats.loc["Win Rate (Daily)", "Value"] == "0.00%"


def test_benchmark_statistics_use_the_aligned_window_on_both_sides() -> None:
    """A late-starting benchmark must not be compared with full-sample CAGR."""
    from quantide.service.metrics import _benchmark_statistics

    index = pd.date_range("2024-01-01", periods=60, freq="D")
    returns = pd.Series([0.004] * 30 + [0.001] * 30, index=index)
    late_benchmark = pd.Series([0.002] * 30, index=index[30:])

    full: dict[str, object] = {}
    _benchmark_statistics(full, returns, late_benchmark)

    trimmed: dict[str, object] = {}
    _benchmark_statistics(trimmed, returns.iloc[30:], late_benchmark)

    assert full == trimmed
    assert full["Excess Return (ann.)"] != "N/A"


def test_benchmark_statistics_with_full_coverage_match_the_legacy_values() -> None:
    """A benchmark covering the whole sample keeps the original numbers."""
    from quantide.service.metrics import _benchmark_statistics

    index = pd.date_range("2024-01-01", periods=40, freq="D")
    returns = pd.Series([0.003] * 40, index=index)
    benchmark = pd.Series([0.001] * 40, index=index)

    stats: dict[str, object] = {}
    _benchmark_statistics(stats, returns, benchmark)

    years = len(returns) / 252
    cagr = ((1 + 0.003) ** len(returns)) ** (1 / years) - 1
    benchmark_cagr = ((1 + 0.001) ** len(returns)) ** (1 / years) - 1
    assert stats["Excess Return (ann.)"] == f"{cagr - benchmark_cagr:.2%}"
