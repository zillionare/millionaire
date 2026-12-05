"""Fixture-only external factor used by the upgrade acceptance test."""

from quantide.factors.plugins import FactorPlugin

FACTOR_PLUGIN = FactorPlugin(
    factor_id="review_close_open",
    display_name="Review close/open",
    compute=lambda panel: panel["close"] / panel["open"],
    required_columns=("open", "close"),
    formula="close / open",
    principle="fixture-only factor",
    example="close/open",
)
