"""Built-in Tushare/BaoStock mappings replayed from recorded vendor fixtures.

The fixtures under ``tests/assets/datasets`` are raw vendor responses recorded
once; these tests drive the production mapping functions offline.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import polars as pl
import pytest

from quantide.data.datasets import builtin_fetch
from quantide.data.datasets.builtin import (
    BAOSTOCK_CAPABILITIES,
    TUSHARE_CAPABILITIES,
    bao_stock_code,
    map_baostock_minute,
    map_tushare_adjust,
    map_tushare_calendar,
    map_tushare_daily,
    map_tushare_limit,
    map_tushare_security_list,
    map_tushare_st,
)
from quantide.data.datasets.builtin_fetch import classify_vendor_error
from quantide.data.datasets.errors import (
    InvalidCredentialError,
    NoPermissionError,
    RateLimitedError,
)
from quantide.data.datasets.schema import ALL_DATASETS
from quantide.data.datasets.validation import validate_frame

FIXTURES = Path(__file__).resolve().parents[5] / "tests" / "assets" / "datasets"


def _fixture(name: str) -> pl.DataFrame:
    return pl.read_parquet(FIXTURES / f"{name}.parquet")


def test_fixtures_are_present():
    for name in (
        "tushare_daily",
        "tushare_adj_factor",
        "tushare_stk_limit",
        "tushare_trade_cal",
        "tushare_stock_basic",
        "tushare_stock_st",
        "baostock_30m",
    ):
        assert (FIXTURES / f"{name}.parquet").exists()


def test_tushare_capabilities_cover_six_core_datasets():
    datasets = {capability.dataset for capability in TUSHARE_CAPABILITIES}
    assert datasets == {
        "calendar",
        "security_list",
        "bars:1d",
        "st_status",
        "limit_price",
        "adj_factor",
    }
    assert all("BJ" in capability.markets for capability in TUSHARE_CAPABILITIES)


def test_baostock_declares_only_30m_and_no_limit():
    datasets = {capability.dataset for capability in BAOSTOCK_CAPABILITIES}
    assert datasets == {"bars:30m"}
    assert "limit_price" not in datasets
    assert all(set(capability.markets) == {"SH", "SZ"} for capability in BAOSTOCK_CAPABILITIES)


def test_tushare_daily_mapping_passes_contract():
    frame = map_tushare_daily(_fixture("tushare_daily"))
    assert validate_frame("bars:1d", frame) == []
    assert frame.height == 7
    row = frame.filter(pl.col("date") == dt.date(2024, 1, 10)).row(0, named=True)
    # Tushare vol is already in lots and amount in thousand CNY.
    assert row["volume"] == pytest.approx(17350.67)
    assert row["amount"] == pytest.approx(2856120.718)
    assert row["close"] == pytest.approx(1641.5)


def test_tushare_daily_is_sorted_and_unique():
    frame = map_tushare_daily(_fixture("tushare_daily"))
    assert frame["date"].to_list() == sorted(frame["date"].to_list())
    assert frame.select(["date", "asset"]).is_duplicated().sum() == 0


def test_tushare_limit_mapping_passes_contract():
    frame = map_tushare_limit(_fixture("tushare_stk_limit"))
    assert validate_frame("limit_price", frame) == []
    row = frame.row(0, named=True)
    assert row["status"] == "ok"
    assert row["up_limit"] > row["down_limit"] > 0
    assert row["source"] == "tushare.stk_limit"


def test_tushare_limit_missing_value_is_null_not_zero():
    raw = _fixture("tushare_stk_limit").with_columns(
        pl.lit(None, dtype=pl.Float64).alias("up_limit")
    )
    frame = map_tushare_limit(raw)
    assert frame["up_limit"].null_count() == frame.height
    assert set(frame["status"].to_list()) == {"unpublished"}


def test_tushare_adjust_mapping_passes_contract():
    frame = map_tushare_adjust(_fixture("tushare_adj_factor"))
    assert validate_frame("adj_factor", frame) == []
    assert (frame["adjust"] > 0).all()
    assert set(frame["factor_type"].to_list()) == {"cumulative"}


def test_tushare_adjust_missing_value_is_null_not_one():
    raw = _fixture("tushare_adj_factor").with_columns(
        pl.lit(None, dtype=pl.Float64).alias("adj_factor")
    )
    frame = map_tushare_adjust(raw)
    assert frame["adjust"].null_count() == frame.height
    assert set(frame["status"].to_list()) == {"unpublished"}


def test_tushare_st_mapping_marks_listed_rows():
    frame = map_tushare_st(_fixture("tushare_stock_st"))
    assert validate_frame("st_status", frame) == []
    assert frame["is_st"].all()
    assert frame.height > 0


def test_tushare_calendar_mapping_passes_contract():
    frame = map_tushare_calendar(_fixture("tushare_trade_cal"))
    assert validate_frame("calendar", frame) == []
    assert frame["is_open"].any()
    # No fabricated close_time: Tushare's calendar has no early-close metadata.
    assert frame["close_time"].null_count() == frame.height


def test_tushare_security_list_mapping_passes_contract():
    raw = _fixture("tushare_stock_basic").with_columns(pl.lit("L").alias("list_status"))
    frame = map_tushare_security_list(raw)
    assert validate_frame("security_list", frame) == []
    assert frame.height > 1000
    assert set(frame["exchange"].unique().to_list()) <= {"SH", "SZ", "BJ"}


def test_baostock_30m_mapping_converts_units_and_timezone():
    frame = map_baostock_minute(_fixture("baostock_30m"), asset="600519.SH")
    assert validate_frame("bars:30m", frame) == []
    first = frame.sort("date").row(0, named=True)
    assert first["date"].tzinfo is not None
    assert first["date"].hour == 10 and first["date"].minute == 0
    # Raw volume 992000 shares -> 9920 lots; amount 1689937852 CNY -> kCNY.
    assert first["volume"] == pytest.approx(9920.0)
    assert first["amount"] == pytest.approx(1689937.852)


def test_baostock_slots_skip_lunch_break():
    frame = map_baostock_minute(_fixture("baostock_30m"), asset="600519.SH")
    times = {(item.hour, item.minute) for item in frame["date"].to_list()}
    assert (12, 0) not in times
    assert (11, 30) in times and (13, 30) in times


def test_bao_stock_code_conversion():
    assert bao_stock_code("600519.SH") == "sh.600519"
    assert bao_stock_code("000001.SZ") == "sz.000001"


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("抱歉，您没有接口(daily)访问权限", NoPermissionError),
        ("您的token不对，请确认后重试", InvalidCredentialError),
        ("抱歉，您每分钟最多访问该接口200次", RateLimitedError),
    ],
)
def test_vendor_errors_are_classified(message, expected):
    assert isinstance(classify_vendor_error(Exception(message)), expected)


def test_tushare_full_market_reads_use_bounded_trade_day_requests(monkeypatch):
    """Empty asset scope uses market-by-day calls instead of a giant history read."""
    import pandas as pd

    from quantide.data.datasets.ports import DatasetRequest

    calls: list[tuple[str, dict[str, str]]] = []

    class _FakePro:
        def __getattr__(self, method):
            def call(**kwargs):
                calls.append((method, kwargs))
                return pd.DataFrame(
                    {
                        "ts_code": ["600519.SH"],
                        "trade_date": [kwargs.get("trade_date")],
                        "adj_factor": [1.0],
                        "up_limit": [11.0],
                        "down_limit": [9.0],
                        "open": [10.0],
                        "high": [10.0],
                        "low": [10.0],
                        "close": [10.0],
                        "vol": [100.0],
                        "amount": [1000.0],
                    }
                )

            return call

    monkeypatch.setattr(builtin_fetch, "_pro", lambda: _FakePro())
    request = DatasetRequest(
        dataset="bars:1d",
        markets=("SH",),
        start="2024-01-01",
        end="2024-01-03",
    )

    for dataset, function_name in (
        ("bars:1d", "fetch_tushare_bars"),
        ("adj_factor", "fetch_tushare_adjust"),
        ("limit_price", "fetch_tushare_limit"),
    ):
        calls.clear()
        current_request = DatasetRequest(
            dataset=dataset,
            markets=request.markets,
            start=request.start,
            end=request.end,
        )
        frame = getattr(builtin_fetch, function_name)(current_request)
        assert frame.height == 3
        assert [item[1] for item in calls] == [
            {"trade_date": "20240101"},
            {"trade_date": "20240102"},
            {"trade_date": "20240103"},
        ]


def test_every_capability_dataset_is_canonical():
    for capability in TUSHARE_CAPABILITIES + BAOSTOCK_CAPABILITIES:
        assert capability.dataset in ALL_DATASETS


def _sample_as_raw_tushare_daily(markets: tuple[str, ...]) -> pl.DataFrame:
    """Re-shape bundled ``bars:1d`` sample rows back into raw Tushare ``daily``.

    The point is to drive the *production* ``tushare_read`` path — fetch, map,
    contract check — rather than the mapper alone, so the recorded-frame test
    below is the offline stand-in for a live Tushare run.
    """
    from quantide.data.datasets.samples import read_sample

    sample = read_sample("bars:1d")
    scoped = sample.filter(pl.col("asset").str.split(".").list.last().is_in(list(markets)))
    return scoped.select(
        pl.col("asset").alias("ts_code"),
        pl.col("date").cast(pl.Utf8).str.replace_all("-", "").alias("trade_date"),
        pl.col("open"),
        pl.col("high"),
        pl.col("low"),
        pl.col("close"),
        pl.col("open").alias("pre_close"),
        (pl.col("close") - pl.col("open")).alias("change"),
        pl.lit(0.0).alias("pct_chg"),
        pl.col("volume").alias("vol"),
        pl.col("amount").alias("amount"),
    )


def _sample_as_raw_tushare_aux(dataset: str, fields: dict[str, str]) -> pl.DataFrame:
    from quantide.data.datasets.samples import read_sample

    sample = read_sample("bars:1d")
    source = read_sample(dataset).join(
        sample.select(["date", "asset"]).unique(), on=["date", "asset"], how="semi"
    )
    expressions = [
        pl.col("asset").alias("ts_code"),
        pl.col("date").cast(pl.Utf8).str.replace_all("-", "").alias("trade_date"),
    ]
    expressions.extend(pl.col(source_name).alias(target) for source_name, target in fields.items())
    return source.select(expressions)


@pytest.mark.parametrize("markets", [("SH",), ("SZ",), ("SH", "SZ"), ("SH", "SZ", "BJ")])
def test_builtin_tushare_bars_passes_the_full_wind_tunnel(markets, monkeypatch):
    """AC-5225 (Shanghai/Shenzhen part): real read path, full L1/L2/L3 -> PASS.

    ``fetch_tushare_*`` are replaced with the bundled sample reshaped into
    Tushare's raw column names; everything after the HTTP calls is production
    code.  Beijing alone is expected INCONCLUSIVE under D-37 and is pinned in
    ``test_sample_case_coverage.py`` instead.
    """
    from quantide.data.datasets import builtin, builtin_fetch
    from quantide.data.datasets.ports import DatasetCapability, DatasetRequest
    from quantide.data.datasets.samples import load_manifest, read_sample
    from quantide.data.datasets.wind_tunnel import Status, compose_verdict, evaluate_provider

    raw = _sample_as_raw_tushare_daily(markets)
    monkeypatch.setattr(builtin_fetch, "fetch_tushare_bars", lambda request: raw)
    monkeypatch.setattr(
        builtin_fetch,
        "fetch_tushare_adjust",
        lambda request: _sample_as_raw_tushare_aux("adj_factor", {"adjust": "adj_factor"}),
    )
    monkeypatch.setattr(
        builtin_fetch,
        "fetch_tushare_limit",
        lambda request: _sample_as_raw_tushare_aux(
            "limit_price", {"up_limit": "up_limit", "down_limit": "down_limit"}
        ),
    )
    monkeypatch.setattr(
        builtin_fetch,
        "fetch_tushare_st",
        lambda request: _sample_as_raw_tushare_aux("st_status", {"is_st": "is_st"}).filter(
            pl.col("is_st")
        ),
    )
    sample = read_sample("bars:1d")
    capability = DatasetCapability(dataset="bars:1d", markets=markets, interval="1d")
    assets = tuple(sorted(sample["asset"].unique().to_list()))
    checks, coverage, first = evaluate_provider(
        provider_id="tushare",
        capability=capability,
        request=DatasetRequest(dataset="bars:1d", markets=markets, assets=assets, interval="1d"),
        read=builtin.TUSHARE_PROVIDER.read_bars_1d,
        samples=load_manifest(),
        sample_frames={"bars:1d": sample},
    )
    assert first is None
    assert compose_verdict(checks) is Status.PASS
    assert {check.check_id for check in checks} == {"L1.contract", "L2.sample", "L3.invariants"}
    assert all(check.status is Status.PASS for check in checks)
    assert coverage.rows_compared > 0
