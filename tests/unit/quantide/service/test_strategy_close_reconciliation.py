import pytest

from quantide.service.strategy_close_reconciliation import canonical_bars, canonicalize_row


def test_canonicalize_corrects_open_fill_without_changing_trade_ledger():
    row = {
        "cash": 900.0,
        "nav": 1000.0,
        "market_value": 100.0,
        "positions": [{"asset": "000001.SZ", "shares": 10}],
        "trades": [{"asset": "000001.SZ", "shares": 10, "price": 10.2, "side": 1}],
    }
    corrected, details, cash_delta = canonicalize_row(
        row,
        {"000001.SZ": {"open": 10.0, "close": 11.0}},
        row["trades"],
        fill_field="open",
    )
    assert cash_delta == pytest.approx(2.0)
    assert corrected["cash"] == pytest.approx(902.0)
    assert corrected["market_value"] == pytest.approx(110.0)
    assert corrected["nav"] == pytest.approx(1012.0)
    assert corrected["trades"] == row["trades"]
    assert details[0]["canonical_price"] == 10.0


def test_canonical_bars_accepts_polars_like_frames():
    assert canonical_bars([{"asset": "600000.SH", "open": 10.0}]) == {
        "600000.SH": {"asset": "600000.SH", "open": 10.0}
    }
