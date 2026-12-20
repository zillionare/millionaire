"""Offline sample market keeps the tradable stock universe only."""

from __future__ import annotations

import datetime as dt

import polars as pl

from quantide.service.strategy_market import (
    daily_with_aux,
    prepare_request_market,
    sample_root,
    write_stock_list,
)


def test_offline_market_excludes_index_fixture_rows(tmp_path):
    """Indices are provider-fixture rows, not tradable securities for strategies."""
    root = sample_root()
    daily = daily_with_aux(root)
    assert daily.height > 0
    assert set(daily["sec_type"].to_list()) == {"stock"}
    assert {"000001.SH", "000300.SH", "399001.SZ", "399006.SZ"}.isdisjoint(
        set(daily["asset"].to_list())
    )

    stock_path = tmp_path / "security_list.parquet"
    write_stock_list(root, stock_path)
    listed = pl.read_parquet(stock_path)
    assert set(listed["sec_type"].to_list()) == {"stock"}
    assert "000300.SH" not in set(listed["asset"].to_list())

    scratch = tmp_path / "market"
    scratch.mkdir()
    prepared, _minutes, _calendar_path, stock_path = prepare_request_market(
        root, scratch, dt.date(2025, 5, 22), dt.date(2025, 11, 14), "1d"
    )
    assets = set(prepared["asset"].to_list())
    assert assets and assets.isdisjoint({"000001.SH", "000300.SH", "399001.SZ", "399006.SZ"})
    assert assets <= set(pl.read_parquet(stock_path)["asset"].to_list())
