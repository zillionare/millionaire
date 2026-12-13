"""Offline exchange-clock tests for the application pre-open contract."""

import asyncio
import datetime as dt
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pandas as pd
import polars as pl
import pytest

from quantide.core.errors import TradeError
from quantide.data.fetchers import tushare
from quantide.data.helper import hfq_adjustment, qfq_adjustment
from quantide.data.models import Position
from quantide.data.models.minute_bars import MinuteBars
from quantide.data.opening_factors import OpeningFactors, normalize_factors, opening_factors
from quantide.data.sqlite import db
from quantide.service import preopen as service
from quantide.service.bar_views import LiveBarView
from quantide.service.market_data_hub import MarketDataHub
from quantide.service.shadow_broker import ShadowBroker
from quantide.service.sim_broker import PaperBroker

S = "600519.SH"
D = dt.date(2024, 1, 3)
PREV = D - dt.timedelta(days=1)
OPEN = dt.datetime.combine(D, dt.time(9, 25))


def factors(day, value):
    return pl.DataFrame({"asset": [S], "date": [day], "adjust": [float(value)]})


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(opening_factors, "_root", tmp_path / "factors")
    monkeypatch.setattr(opening_factors, "_cache", {})
    return opening_factors


def test_service_uses_dated_adj_factor_and_never_rt_k(monkeypatch, cache):
    now = OPEN.replace(minute=19)
    monkeypatch.setattr(service, "market_now", lambda: now)
    monkeypatch.setattr(service, "get_data_source", lambda: "tushare")
    monkeypatch.setattr(service, "get_tushare_token", lambda: "test")
    monkeypatch.setattr(tushare, "get_tushare_token", lambda: "test")
    monkeypatch.setattr(
        service, "calendar", NS(is_trade_day=lambda d: d == D, day_shift=lambda *a: PREV)
    )
    monkeypatch.setattr(tushare._PACER, "wait", lambda: None)
    fake = Mock()
    monkeypatch.setattr(tushare.ts, "pro_api", lambda *, token: fake)
    fake.adj_factor.side_effect = [
        pd.DataFrame(),
        *[
            pd.DataFrame([dict(ts_code=S, trade_date=d.strftime("%Y%m%d"), adj_factor=v)])
            for d, v in ((PREV, 2.0), (D, 4.0))
        ],
    ]
    jobs = {}
    monkeypatch.setattr(
        service.scheduler, "add_job", lambda f, *a, **kw: jobs.update({kw["id"]: (f, kw)})
    )
    monkeypatch.setattr(service.scheduler, "remove_job", lambda key: jobs.pop(key))
    updater = service.PreopenService()
    updater.start()
    updater.start()
    assert len(jobs) == 2 and not fake.adj_factor.called
    now = now.replace(minute=20)
    callback, args = jobs["preopen_factors"]
    assert args["hour"] == 9 and "20-24" in args["minute"]
    assert not callback() and not cache.read(D)
    now = now.replace(minute=21)
    assert callback() and cache.read(D) == {S: 4}
    assert cache.read(PREV) == {S: 2}
    assert [c.kwargs["trade_date"] for c in fake.adj_factor.call_args_list] == [
        "20240103",
        "20240102",
        "20240103",
    ]
    fake.rt_k.assert_not_called()
    updater.stop()
    assert not jobs
    now += dt.timedelta(days=1)
    assert not callback() and not cache.read(now.date())


def test_baostock_does_not_certify_premarket_readiness(cache, monkeypatch):
    hub = MarketDataHub()
    hub.preopen = service.preopen
    monkeypatch.setattr(service, "get_data_source", lambda: "baostock")
    monkeypatch.setattr(service, "get_tushare_token", lambda: "unused")
    monkeypatch.setattr(
        service, "get_data_fetcher", lambda *a: pytest.fail("not a pre-open source")
    )
    with pytest.raises(ValueError, match="3000"):
        service.require_source(hub)
    assert not service.preopen.refresh()


def test_closed_session_and_stale_calendar_are_distinct(monkeypatch):
    calendar = NS(is_trade_day=lambda d: False, end=D)
    monkeypatch.setattr(service, "calendar", calendar)
    assert not service.possible_session(D)
    calendar.end = PREV
    assert service.possible_session(D)


def test_do_not_mix_a_single_cached_endpoint_with_unknown_history(cache, monkeypatch):
    from quantide.service.session_factors import apply_factors

    cache.publish(D, factors(D, 4))
    held = {S: Position("p", PREV, S, 100, 0, 10, 0, 1000)}
    monkeypatch.setattr(
        "quantide.service.session_factors.daily_bars.get_close_adjust_factor",
        lambda *a: factors(PREV, 1),
    )
    assert apply_factors(held, PREV, D) == {S}
    assert held[S].shares == 100


def test_partial_invalid_or_ambiguous_factor_rows_are_not_evidence(cache):
    rows = pl.DataFrame(
        dict(
            date=[D] * 7 + [PREV],
            asset=[S, "a", "b", "c", "d", "d", "", "e"],
            adjust=[1.1, 0.0, -1.0, float("inf"), 1.0, 2.0, 1.0, 3.0],
        )
    )
    assert normalize_factors(rows, D) == {S: 1.1}
    cache.publish(D, rows)
    with pytest.raises(ValueError, match="不一致"):
        cache.publish(D, factors(D, 9))
    other = OpeningFactors()
    other.connect(cache._root)
    assert other.read(D) == {S: 1.1} and not other.read(PREV)


def bars():
    return pl.DataFrame(
        dict(
            date=[PREV, D],
            asset=[S, S],
            open=[10.0, 5.0],
            high=[10.0, 5.0],
            low=[10.0, 5.0],
            close=[10.0, 5.0],
            volume=[10.0, 20.0],
            amount=[10.0, 10.0],
            adjust=[2.0, 4.0],
            is_st=[False, False],
            up_limit=[11.0, 5.5],
            down_limit=[9.0, 4.5],
        )
    )


def test_band_prices_move_once_and_only_on_adjusted_views(cache, monkeypatch):
    raw = bars()
    assert qfq_adjustment(raw)["up_limit"].to_list() == [5.5, 5.5]
    assert hfq_adjustment(raw.lazy(), eager_mode=False).collect()["down_limit"].to_list() == [9, 9]
    cache.publish(D, factors(D, 4))
    from quantide.data.models.daily_bars import daily_bars

    monkeypatch.setattr(daily_bars, "get_bars_in_range", lambda *a, **k: raw.head(1))
    monkeypatch.setattr(
        "quantide.data.get_limit_price_store", lambda: NS(limits_map=lambda *a: {S: (4.5, 5.5)})
    )
    minute = raw.select(
        "asset", "date", "open", "high", "low", "close", "amount", "volume"
    ).with_columns(pl.col("date").cast(pl.Datetime("ms")))
    model = MinuteBars().connect(NS(get=lambda *a, **k: minute))
    adjusted = model.get_bars_in_range(PREV, D)
    for col, value in dict(close=5, volume=20, amount=10, down_limit=4.5, up_limit=5.5).items():
        assert adjusted[col].to_list() == [value, value]
    assert model.get_bars_in_range(PREV, D, adjust=None)["up_limit"].to_list() == [11, 5.5]


def test_live_minute_and_daily_use_confirmed_factor_even_if_prev_close_is_wrong(cache, monkeypatch):
    hub = MarketDataHub()
    hub._on_quotes({S: dict(price=5, prev_close=9, open=5, ts=OPEN)})
    hub._on_limits({S: dict(up=5.5, down=4.5)})
    assert hub.get_daily_bar(S)["prev_close"] == 9
    raw = bars().head(1)
    history = raw.with_columns(pl.col("date").cast(pl.Datetime("ms")))
    view = LiveBarView(
        bars=NS(get_bars=lambda **k: raw),
        market_data=hub,
        today_func=lambda: D,
        minute_aggregator=NS(),
    )
    view._minute_bars = NS(get_bars=lambda *a, **k: history)
    end = OPEN.replace(hour=10, minute=0)
    assert view._snapshot_for(S)["prev_close"] == 9
    assert view.get_minute_history(S, 2, end)["close"][0] == 9
    cache.publish(D, factors(D, 4))
    for _ in range(8):
        minute = view.get_minute_history(S, 2, end)
        assert (minute["close"][0], minute["up_limit"][0], minute["volume"][0]) == (5, 5.5, 20)
    daily = view.get_history(S, 2, end)
    assert daily["close"].to_list() == [5, 5] and daily["adjust"].to_list() == [2, 4]
    assert daily["down_limit"].to_list() == [4.5, 4.5]


@pytest.mark.parametrize("ratio,expected", [(2.0, 200), (1.0, 100), (10 / 9.5, 105)])
def test_pending_rollover_survives_restart_then_preserves_new_lots(
    cache, tmp_path, ratio, expected
):
    db.init(tmp_path / "account.db")
    hub = MarketDataHub()
    hub.preopen = service.preopen
    now = OPEN - dt.timedelta(days=1)
    clock = NS(now=lambda: now)
    cache.publish(PREV, factors(PREV, 2))
    broker = PaperBroker.create("p", market_data=hub, clock=clock, commission=0, min_commission=0)
    try:
        broker._positions[S] = Position("p", PREV, S, 100, 0, 10, 0, 1000)
        broker._cash -= 1000
        asyncio.run(broker.on_day_close({S: 10.0}))
        now = OPEN
        quote = {S: dict(price=5.0, open=5.0, prev_close=5.0, volume=50.0, ts=OPEN)}
        hub._on_quotes(quote)
        broker.on_quote(quote)
        assert not broker.factors_ready({S}) and broker.positions[0].dt == PREV
        assert broker.asset.market_value == 1000
        with pytest.raises(TradeError, match="盘前复权因子"):
            asyncio.run(broker.buy(S, 100, timeout=0.001))
        with pytest.raises(RuntimeError, match="持仓复权因子"):
            asyncio.run(broker.on_day_close())
        broker.close()
        broker = PaperBroker.load("p", market_data=hub, clock=clock)
        cache.publish(D, factors(D, 2 * ratio))
        assert broker.factors_ready({S}) and not broker.factor_gaps
        pos = broker.query_positions()[0]
        assert pos.shares == pos.avail == expected and pos.price * expected == pytest.approx(1000)
        assert broker.asset.market_value == expected * 5
        shadow = ShadowBroker(
            portfolio_id="shadow",
            principal=1000,
            config={},
            trade_date=D,
            positions=[dict(asset=S, shares=100, avail=0, price=10)],
        )
        assert not shadow.adjust_session(PREV)
        assert shadow._positions[S].shares == expected
        now = OPEN.replace(hour=10)
        asyncio.run(broker.buy(S, 100, timeout=0.001))
        broker.on_quote({S: dict(price=5.0, volume=51.0, ts=now)})
        broker.close()
        broker = PaperBroker.load("p", market_data=hub, clock=clock)
        assert broker.positions[0].shares == expected + 100
        assert broker.positions[0].avail == expected
        assert broker.positions[0].price * (expected + 100) == pytest.approx(1500)
    finally:
        broker.close()
        db.close()
