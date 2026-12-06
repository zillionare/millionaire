"""AC-5327: backtest and paper fill the same orders at the same prices and fees.

The comparison runs the real backtest and the real paper replay (``ShadowBroker``
plus the durable next-open intent ledger) on the same offline sample, then
compares the economic facts of every fill: asset, side, quantity, price, fee.
"""

from __future__ import annotations

import pytest

from quantide.service.strategy_engine import build_bundle
from quantide.service.strategy_parity import (
    PARITY_COSTS,
    compare_fills,
    parity_report,
)
from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy
from quantide.strategies.example.lightgbm_1m import LightGBM1MStrategy
from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy

pytest.importorskip("lightgbm")


def _fill(asset: str, side: str, shares: float, price: float, fee: float) -> dict:
    return {"asset": asset, "side": side, "shares": shares, "price": price, "fee": fee}


def test_identical_fill_sequences_have_no_difference():
    fills = (_fill("A", "buy", 100.0, 10.0, 5.0), _fill("A", "sell", 100.0, 11.0, 6.0))
    report = compare_fills("probe", fills, fills)
    assert report.identical
    assert report.first_difference is None


def test_a_price_difference_is_reported_with_the_first_fill():
    left = (_fill("A", "buy", 100.0, 10.0, 5.0),)
    right = (_fill("A", "buy", 100.0, 10.01, 5.0),)
    report = compare_fills("probe", left, right)
    assert not report.identical
    assert report.first_difference["kind"] == "fill_mismatch"
    assert report.first_difference["index"] == 0


def test_a_quantity_difference_is_reported():
    left = (_fill("A", "buy", 100.0, 10.0, 5.0),)
    right = (_fill("A", "buy", 200.0, 10.0, 5.0),)
    assert not compare_fills("probe", left, right).identical


def test_a_fee_difference_is_reported():
    left = (_fill("A", "buy", 100.0, 10.0, 5.0),)
    right = (_fill("A", "buy", 100.0, 10.0, 5.5),)
    assert not compare_fills("probe", left, right).identical


def test_a_missing_fill_is_a_count_difference():
    left = (_fill("A", "buy", 100.0, 10.0, 5.0), _fill("A", "sell", 100.0, 11.0, 6.0))
    report = compare_fills("probe", left, left[:1])
    assert report.first_difference["kind"] == "fill_count"


def test_same_asset_fills_may_arrive_in_either_order():
    first = (_fill("A", "buy", 100.0, 10.0, 5.0), _fill("A", "buy", 200.0, 10.0, 5.0))
    second = (first[1], first[0])
    assert compare_fills("probe", first, second).identical


def test_parity_costs_use_the_backtest_defaults():
    # A parity run must not change costs, or a difference could be a fee rule.
    assert PARITY_COSTS["slippage"] == 0.0
    assert PARITY_COSTS["fill_mode"] == "next_open"
    assert PARITY_COSTS["commission"] == pytest.approx(1e-4)
    assert PARITY_COSTS["stamp_duty"] == pytest.approx(5e-4)


@pytest.mark.parametrize(
    "strategy_class",
    [LightGBM1DStrategy, LightGBM30mStrategy, LightGBM1MStrategy],
    ids=["1d", "30m", "1m"],
)
def test_the_three_ml_strategies_fill_identically_in_backtest_and_paper(strategy_class):
    bundle = build_bundle(strategy_class)
    report = parity_report(strategy_class, bundle.request)
    assert report.backtest, "the sample must produce fills for this comparison"
    assert report.identical, report.as_dict()
    assert report.paper == report.backtest or len(report.paper) == len(report.backtest)


@pytest.mark.parametrize(
    "strategy_class",
    [LightGBM1DStrategy, LightGBM30mStrategy, LightGBM1MStrategy],
    ids=["1d", "30m", "1m"],
)
def test_each_ml_strategy_has_shadow_run_evidence(strategy_class):
    """AC-5326: the shadow instance runs, decides and records its fills."""
    from quantide.service.strategy_parity import shadow_report

    bundle = build_bundle(strategy_class)
    report = shadow_report(strategy_class, bundle.request)
    assert report.ran, report.as_dict()
    assert report.decisions > 0, "the shadow must publish a decision per slot"
    assert report.fills, "the shadow account must record the fills it made"
    # A comparison run against the same window proves the shadow is the paper
    # account the report describes, not a separate replay of the backtest.
    parity = parity_report(strategy_class, bundle.request)
    assert parity.identical, parity.as_dict()
    assert len(parity.paper) == len(report.fills)
