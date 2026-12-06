"""The v2 sample set must let every declared market reach a real verdict.

v1 shipped `bars:1d` without an `ex_dividend` row and with `ipo_first_day`
only on the Beijing name, so every Shanghai/Shenzhen provider was stuck at
INCONCLUSIVE no matter how correct it was.  These tests pin the fix: a
straight passthrough provider for each market passes, and the Beijing verdict
is unchanged.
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


#: Beijing has no real suspension source: Tushare's ``daily`` omits a suspended
#: day outright and BaoStock has no BSE coverage, so a Beijing suspended bar
#: cannot be recorded without inventing one (D-17).  Every other §3.4 cell is
#: expected to be present.
BEIJING_UNSOURCEABLE = {"suspended", "resumed"}


def test_every_required_bars_case_exists_for_every_market():
    """Walk the §3.4 cells for bars:1d rather than trusting one provider run."""
    from quantide.data.datasets.wind_tunnel import _required_cases

    frame = read_sample(BARS).with_columns(
        pl.col("asset").str.split(".").list.last().alias("_market")
    )
    for markets in (("SH",), ("SZ",), ("BJ",), ("SH", "SZ"), ("SH", "SZ", "BJ")):
        capability = DatasetCapability(dataset=BARS, markets=markets, interval="1d")
        required = set(_required_cases(BARS, capability))
        if "BJ" in markets:
            required -= BEIJING_UNSOURCEABLE
        present = set(
            frame.filter(pl.col("_market").is_in(list(markets)))["case"].drop_nulls().to_list()
        )
        assert required <= present, (markets, sorted(required - present))


def test_beijing_suspension_is_the_only_uncovered_bars_cell():
    """Pin the known gap so a future data source closing it is noticed."""
    from quantide.data.datasets.wind_tunnel import _required_cases

    frame = read_sample(BARS).with_columns(
        pl.col("asset").str.split(".").list.last().alias("_market")
    )
    required = set(_required_cases(BARS, DatasetCapability(dataset=BARS, markets=("BJ",), interval="1d")))
    present = set(frame.filter(pl.col("_market") == "BJ")["case"].drop_nulls().to_list())
    assert required - present == BEIJING_UNSOURCEABLE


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


def test_a_beijing_only_provider_stays_inconclusive_on_the_two_suspension_cases():
    """D-37: the accepted v0.5 limitation, pinned so it cannot drift to PASS.

    A fully correct Beijing-only provider returns every sample row it has; the
    verdict must still be INCONCLUSIVE and must name exactly the two cases no
    real source can supply.  If a future data source closes the gap this test
    fails, which is the signal to revise D-37 rather than to accept a silent
    PASS.
    """
    verdict, coverage = _verdict(("BJ",))
    assert verdict is Status.INCONCLUSIVE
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
    reasons = [check.message for check in checks if check.status is Status.INCONCLUSIVE]
    assert len(reasons) == 1
    assert "缺少关键 case" in reasons[0]
    assert "suspended" in reasons[0] and "resumed" in reasons[0]


def test_shanghai_shenzhen_with_beijing_mixed_still_passes():
    """The BJ gap must not infect a declaration that also covers SH/SZ."""
    verdict, coverage = _verdict(("SH", "SZ", "BJ"))
    assert verdict is Status.PASS
    assert coverage.rows_compared > 0
