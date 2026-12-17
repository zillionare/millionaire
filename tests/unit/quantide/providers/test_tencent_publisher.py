"""腾讯内置演示数据源：全 A 股股票池、重要指数与轮询参数。"""

from __future__ import annotations

import polars as pl
import pytest

from quantide.data.models.stocks import stock_list
from quantide.providers.tencent_publisher import (
    DEFAULT_INTERVAL,
    DEMO_REFRESH_SECONDS,
    IMPORTANT_INDICES,
    TencentPublisher,
    _resolve_symbols,
)
from quantide.service.market_data_hub import market_data_hub


def _assets(count: int) -> list[str]:
    """生成 count 只不重复的 A 股代码。"""
    return [f"{600000 + index:06d}.SH" for index in range(count)]


@pytest.fixture
def full_stock_list(monkeypatch):
    """用超过 100 只的本地股票列表替换单例数据。"""
    assets = ["000001.SZ", *_assets(150)]
    monkeypatch.setattr(stock_list, "_data", pl.DataFrame({"asset": assets}))
    monkeypatch.setattr(market_data_hub, "subscribed_symbols", lambda: ["600519.SH"])
    return assets


def test_resolve_symbols_covers_every_a_share_without_truncation(full_stock_list):
    symbols = _resolve_symbols(None)

    assert len(symbols) > 100
    assert all(asset in symbols for asset in full_stock_list)
    # 原来的 000001.SZ 本来就是一只 A 股，只出现一次。
    assert symbols.count("000001.SZ") == 1


def test_important_indices_are_always_present_even_with_many_subscriptions(monkeypatch):
    assets = _assets(120)
    monkeypatch.setattr(stock_list, "_data", pl.DataFrame({"asset": assets}))
    subscribed = [f"{index:06d}.SZ" for index in range(300) if index > 0]
    monkeypatch.setattr(market_data_hub, "subscribed_symbols", lambda: subscribed)

    symbols = _resolve_symbols(None)

    assert set(IMPORTANT_INDICES) <= set(symbols)
    assert len(symbols) == len(set(symbols))
    assert len(symbols) >= len(assets) + len(IMPORTANT_INDICES)


def test_important_indices_exact_list():
    assert IMPORTANT_INDICES == (
        "000001.SH",
        "399001.SZ",
        "399006.SZ",
        "000300.SH",
        "000905.SH",
        "000852.SH",
        "000688.SH",
    )


def test_index_exchange_prefixes_match_tencent_quote_format():
    from quantide.data.fetchers.tencent import to_tencent_symbol

    assert to_tencent_symbol("000001.SH") == "sh000001"
    assert to_tencent_symbol("399001.SZ") == "sz399001"
    assert to_tencent_symbol("399006.SZ") == "sz399006"
    assert to_tencent_symbol("000300.SH") == "sh000300"
    assert to_tencent_symbol("000905.SH") == "sh000905"
    assert to_tencent_symbol("000852.SH") == "sh000852"
    assert to_tencent_symbol("000688.SH") == "sh000688"


def test_demo_publisher_enforces_its_own_30_second_refresh_floor():
    assert DEMO_REFRESH_SECONDS == 30.0
    assert DEFAULT_INTERVAL == DEMO_REFRESH_SECONDS
    publisher = TencentPublisher(
        ["600519.SH"], fetcher=object(), access_check=lambda: None  # type: ignore[arg-type]
    )
    assert publisher.interval == 30.0
    fast = TencentPublisher(
        ["600519.SH"], interval=0.1, fetcher=object(),  # type: ignore[arg-type]
        access_check=lambda: None,
    )
    assert fast.interval == 30.0
    slower = TencentPublisher(
        ["600519.SH"], interval=60, fetcher=object(),  # type: ignore[arg-type]
        access_check=lambda: None,
    )
    assert slower.interval == 60.0


def test_explicit_symbols_are_deduplicated_without_cap():
    explicit = [f"{index:06d}.SZ" for index in range(1, 251)]
    symbols = _resolve_symbols([*explicit, *explicit])
    assert symbols == explicit
