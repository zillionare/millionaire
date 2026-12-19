"""The v3 sample set must let every declared market reach a real verdict.

v1 shipped `bars:1d` without an `ex_dividend` row and with `ipo_first_day`
only on the Beijing name, so every Shanghai/Shenzhen provider was stuck at
INCONCLUSIVE.  v3 also drops the un-sourceable suspension cases and adds
large-cap stock and major index rows, so every declared market reaches PASS.
"""

from __future__ import annotations

import polars as pl
import pytest

from quantide.data.datasets.ports import DatasetCapability, DatasetRequest
from quantide.data.datasets.samples import load_manifest, read_sample
from quantide.data.datasets.wind_tunnel import Status, compose_verdict, evaluate_provider

BARS = "bars:1d"


def _market_read(frame: pl.DataFrame):
    """A deliberately trivial provider: return the sample rows for the market."""

    def read(request: DatasetRequest) -> pl.DataFrame:
        markets = list(request.markets)
        return frame.filter(pl.col("asset").str.split(".").list.last().is_in(markets))

    return read


def _verdict(markets: tuple[str, ...]) -> tuple[Status, object]:
    frame = read_sample(BARS)
    capability = DatasetCapability(dataset=BARS, markets=markets, interval="1d")
    checks, coverage, first = evaluate_provider(
        provider_id="probe",
        capability=capability,
        request=DatasetRequest(dataset=BARS, markets=markets, interval="1d"),
        read=_market_read(frame),
        samples=load_manifest(),
        sample_frames={BARS: frame},
    )
    return compose_verdict(checks), coverage


@pytest.mark.parametrize("markets", [("SH",), ("SZ",), ("SH", "SZ")])
def test_a_correct_shanghai_shenzhen_provider_now_passes(markets):
    """The v1 defect: these markets could never leave INCONCLUSIVE."""
    verdict, coverage = _verdict(markets)
    assert verdict is Status.PASS
    assert coverage.rows_compared > 0


def test_the_recent_layer_carries_both_missing_cases_for_shanghai_and_shenzhen():
    frame = read_sample(BARS)
    recent = frame.filter(pl.col("layer") == "recent")
    for market in ("SH", "SZ"):
        rows = recent.filter(pl.col("asset").str.ends_with(f".{market}"))
        cases = set(rows["case"].drop_nulls().to_list())
        assert {"ex_dividend", "ipo_first_day"} <= cases, market


def test_every_required_bars_case_exists_for_every_market():
    """Walk the required bars:1d cells for every declared market."""
    from quantide.data.datasets.wind_tunnel import _required_cases

    frame = read_sample(BARS)
    stocks = frame.filter(pl.col("sec_type") == "stock").with_columns(
        pl.col("asset").str.split(".").list.last().alias("_market")
    )
    for markets in (("SH",), ("SZ",), ("BJ",), ("SH", "SZ"), ("SH", "SZ", "BJ")):
        capability = DatasetCapability(dataset=BARS, markets=markets, interval="1d")
        required = set(_required_cases(BARS, capability))
        present = set(
            stocks.filter(pl.col("_market").is_in(list(markets)))["case"]
            .drop_nulls()
            .to_list()
        )
        assert required <= present, (markets, sorted(required - present))


def test_suspension_cases_are_no_longer_required():
    """External endpoints omit suspended days, so they are not mandatory cells."""
    from quantide.data.datasets.wind_tunnel import REQUIRED_CASES

    for dataset in ("bars:1d", "bars:30m"):
        cases = {case for case, _ in REQUIRED_CASES[dataset]}
        assert "suspended" not in cases and "resumed" not in cases


def test_the_beijing_verdict_is_unchanged():
    """Beijing keeps its own cases; only the un-sourceable pair is absent.

    On v1 Beijing was the *only* market that could pass, because it was the only
    one with `ipo_first_day`.  It must not lose that while Shanghai and Shenzhen
    gain their rows.
    """
    frame = read_sample(BARS).filter(pl.col("asset").str.ends_with(".BJ"))
    cases = set(frame["case"].drop_nulls().to_list())
    assert {"limit_30pct", "ipo_first_day"} <= cases


def test_beijing_still_supplies_its_own_limit_and_ipo_cases():
    frame = read_sample(BARS).filter(pl.col("asset").str.ends_with(".BJ"))
    cases = set(frame["case"].drop_nulls().to_list())
    assert {"limit_30pct", "ipo_first_day"} <= cases
    # Beijing must not be credited with Shanghai/Shenzhen-only limit cases.
    assert "limit_20pct" not in cases


def test_a_beijing_only_provider_now_passes():
    """With suspension cases retired, Beijing reaches a real PASS verdict."""
    verdict, coverage = _verdict(("BJ",))
    assert verdict is Status.PASS
    assert coverage.rows_compared > 0

    frame = read_sample(BARS)
    capability = DatasetCapability(dataset=BARS, markets=("BJ",), interval="1d")
    checks, _, _ = evaluate_provider(
        provider_id="probe",
        capability=capability,
        request=DatasetRequest(dataset=BARS, markets=("BJ",), interval="1d"),
        read=_market_read(frame),
        samples=load_manifest(),
        sample_frames={BARS: frame},
    )
    assert compose_verdict(checks) is Status.PASS


def test_index_rows_are_excluded_unless_the_capability_declares_index():
    """Default sec_types=("stock",) leaves index bars to index declarations."""
    from quantide.data.datasets.wind_tunnel import sample_scope_for

    frame = read_sample(BARS)
    stock_cap = DatasetCapability(dataset=BARS, markets=("SH",), interval="1d")
    index_cap = DatasetCapability(
        dataset=BARS, markets=("SH",), sec_types=("stock", "index"), interval="1d"
    )
    stock_scope = sample_scope_for(
        stock_cap, DatasetRequest(dataset=BARS, markets=("SH",), interval="1d"), {BARS: frame}
    )
    index_scope = sample_scope_for(
        index_cap, DatasetRequest(dataset=BARS, markets=("SH",), interval="1d"), {BARS: frame}
    )
    assert "sec_type" not in stock_scope.columns
    assert not set(stock_scope["asset"]).intersection({"000001.SH", "000300.SH"})
    assert {"000001.SH", "000300.SH"} <= set(index_scope["asset"].to_list())
    assert "sec_type" not in index_scope.columns


def test_shanghai_shenzhen_with_beijing_mixed_still_passes():
    """The BJ gap must not infect a declaration that also covers SH/SZ."""
    verdict, coverage = _verdict(("SH", "SZ", "BJ"))
    assert verdict is Status.PASS
    assert coverage.rows_compared > 0
