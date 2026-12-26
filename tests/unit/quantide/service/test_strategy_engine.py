"""Real-engine S2–S5 evidence: windows, reduction, perturbation and oversell."""

from __future__ import annotations

import datetime as dt

import polars as pl
import pytest

from quantide.service.strategy_engine import (
    DEFAULT_WINDOWS,
    FUTURE_PRICE_FACTOR,
    BacktestEvidence,
    EngineBundle,
    EngineRequest,
    TunnelEnvironmentError,
    perturb_market,
    reduce_orders,
    reduce_signals,
    reduce_trades,
    replay_oversell,
    resolve_window,
    sample_root,
    truncation_cutoffs,
)


def _trades() -> tuple[dict[str, object], ...]:
    return (
        {"tm": "2024-01-02 10:00:00", "asset": "A", "side": "buy", "shares": 100, "price": 10},
        {"tm": "2024-01-03 10:00:00", "asset": "A", "side": "sell", "shares": 100, "price": 11},
    )


def test_sample_root_requires_every_file(tmp_path):
    with pytest.raises(TunnelEnvironmentError):
        sample_root(tmp_path)


def test_sample_root_is_the_committed_bundle():
    root = sample_root()
    assert (root / "bars_30m.parquet").exists()
    assert (root / "bars_1d.parquet").exists()


def test_reduce_trades_is_stable_and_rounded():
    frame = pl.DataFrame(
        {
            "tm": [dt.datetime(2024, 1, 3, 10), dt.datetime(2024, 1, 2, 10)],
            "asset": ["A", "A"],
            "side": [-1, 1],
            "shares": [100.0, 200.0],
            "price": [11.1234567891, 10.0],
            "fee": [0.1000000001, 0.2],
        }
    )
    rows = reduce_trades(frame)
    assert [row["side"] for row in rows] == ["buy", "sell"]
    assert rows[0]["price"] == 10.0
    assert rows[1]["price"] == 11.123457


def test_reduce_orders_keeps_unfilled_intents():
    frame = pl.DataFrame(
        {
            "tm": [dt.datetime(2024, 1, 2, 10)],
            "asset": ["A"],
            "side": [1],
            "shares": [100.0],
            "status": [57],
            "status_msg": ["limit price"],
        }
    )
    rows = reduce_orders(frame)
    assert rows[0]["status"] == 57
    assert rows[0]["status_msg"] == "limit price"


def test_reduce_signals_keeps_one_row_per_decision():
    decisions = [
        {"signal_date": "2024-01-02", "status": "ready", "targets": ["B", "A"]},
        {"signal_date": "2024-01-03", "status": "empty", "targets": [], "candidates": []},
        {"signal_date": "2024-01-04", "status": "ready", "candidates": [{"asset": "C"}]},
    ]
    rows = reduce_signals(decisions)
    assert [row["signal_date"] for row in rows] == ["2024-01-02", "2024-01-04"]
    assert rows[0]["targets"] == ("A", "B")
    assert rows[1]["ranking"] == ("C",)


def test_reduce_signals_ignores_non_decisions():
    assert reduce_signals(None) == ()
    assert reduce_signals({"status": "awaiting_data"}) == ()


def test_replay_flags_a_same_day_sell():
    trades = (
        {"tm": "2024-01-02 10:00:00", "asset": "A", "side": "buy", "shares": 100},
        {"tm": "2024-01-02 14:00:00", "asset": "A", "side": "sell", "shares": 100},
    )
    findings = replay_oversell(trades)
    assert len(findings) == 1
    assert findings[0]["sellable"] == 0.0
    assert findings[0]["kind"] == "oversell_at_fill"


def test_replay_accepts_a_next_day_sell():
    assert replay_oversell(_trades()) == ()


def test_replay_flags_selling_more_than_yesterday_lot():
    trades = (
        {"tm": "2024-01-02 10:00:00", "asset": "A", "side": "buy", "shares": 100},
        {"tm": "2024-01-03 10:00:00", "asset": "A", "side": "sell", "shares": 300},
    )
    findings = replay_oversell(trades)
    assert [item["requested"] for item in findings] == [300.0]
    assert findings[0]["sellable"] == 100.0


def test_evidence_before_uses_the_order_time_of_each_fill():
    evidence = BacktestEvidence(
        orders=(
            {"tm": "2024-01-02 15:00:00", "asset": "A", "side": "buy", "shares": 100.0},
            {"tm": "2024-01-05 15:00:00", "asset": "A", "side": "sell", "shares": 100.0},
        ),
        trades=(
            {"tm": "2024-01-03 09:30:00", "asset": "A", "side": "buy", "shares": 100.0},
            {"tm": "2024-01-08 09:30:00", "asset": "A", "side": "sell", "shares": 100.0},
        ),
    )
    prefix = evidence.before(dt.date(2024, 1, 2))
    # The 2024-01-03 fill belongs to the 2024-01-02 order, so it stays.
    assert [row["side"] for row in prefix.trades] == ["buy"]
    assert [row["side"] for row in prefix.orders] == ["buy"]


def test_evidence_digest_changes_with_any_fact():
    base = BacktestEvidence(orders=(), trades=_trades(), signals=())
    other = BacktestEvidence(
        orders=(),
        trades=(*_trades()[:1], {**_trades()[1], "price": 12}),
        signals=(),
    )
    assert base.digest() != other.digest()


def test_perturbation_only_touches_bars_after_the_cutoff():
    daily = pl.DataFrame(
        {
            "date": [dt.date(2024, 1, 2), dt.date(2024, 1, 3), dt.date(2024, 1, 4)],
            "asset": ["A", "A", "A"],
            "open": [10.0, 10.0, 10.0],
            "high": [10.0, 10.0, 10.0],
            "low": [10.0, 10.0, 10.0],
            "close": [10.0, 10.0, 10.0],
            "volume": [1.0, 1.0, 1.0],
            "amount": [1.0, 1.0, 1.0],
            "up_limit": [11.0, 11.0, 11.0],
            "down_limit": [9.0, 9.0, 9.0],
            "adjust": [1.0, 1.0, 1.0],
        }
    )
    shocked, minutes = perturb_market(daily, None, dt.date(2024, 1, 3))
    assert minutes is None
    before = shocked.filter(pl.col("date") <= dt.date(2024, 1, 3))
    assert before.equals(daily.filter(pl.col("date") <= dt.date(2024, 1, 3)))
    after = shocked.filter(pl.col("date") > dt.date(2024, 1, 3))
    assert after["close"].to_list() == [10.0 * FUTURE_PRICE_FACTOR]


def test_perturbation_shocks_minute_bars_by_session():
    minutes = pl.DataFrame(
        {
            "date": [
                dt.datetime(2024, 1, 3, 10, 0),
                dt.datetime(2024, 1, 4, 10, 0),
            ],
            "asset": ["A", "A"],
            "open": [10.0, 10.0],
            "high": [10.0, 10.0],
            "low": [10.0, 10.0],
            "close": [10.0, 10.0],
            "volume": [1.0, 1.0],
            "amount": [1.0, 1.0],
        }
    ).with_columns(pl.col("date").cast(pl.Datetime("ms")))
    _, shocked = perturb_market(pl.DataFrame(), minutes, dt.date(2024, 1, 3))
    assert shocked is not None
    assert shocked["close"].to_list() == [10.0, 10.0 * FUTURE_PRICE_FACTOR]


def _intraday_daily() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "date": [dt.date(2024, 1, 3)],
            "asset": ["A"],
            "open": [10.0],
            "high": [10.0],
            "low": [10.0],
            "close": [10.0],
            "volume": [1.0],
            "amount": [1.0],
            "up_limit": [11.0],
            "down_limit": [9.0],
            "adjust": [1.0],
        }
    )


def test_the_last_slot_daily_bar_is_invisible_by_default():
    """R-10: at 15:00 the cutoff day's daily bar is shocked unless cheat_on_close."""
    daily = _intraday_daily()
    shocked, _ = perturb_market(daily, None, dt.datetime(2024, 1, 3, 15, 0))
    assert shocked["close"].to_list() == [10.0 * FUTURE_PRICE_FACTOR]


def test_the_last_slot_daily_bar_stays_invisible_even_with_cheat_on_close():
    """N-1: 30m has no 15:00 same-day exception; cutoff day's daily bar is always shocked."""
    daily = _intraday_daily()
    shocked, _ = perturb_market(daily, None, dt.datetime(2024, 1, 3, 15, 0), cheat_on_close=True)
    assert shocked["close"].to_list() == [10.0 * FUTURE_PRICE_FACTOR]


def test_a_mid_session_daily_bar_stays_invisible_even_under_cheat_on_close():
    """R-10: cheat_on_close only opens the *last* slot, not intraday slots."""
    daily = _intraday_daily()
    shocked, _ = perturb_market(daily, None, dt.datetime(2024, 1, 3, 13, 30), cheat_on_close=True)
    assert shocked["close"].to_list() == [10.0 * FUTURE_PRICE_FACTOR]


def _request(interval: str, start: dt.date, end: dt.date, root) -> EngineRequest:
    return EngineRequest(
        strategy_class="quantide.strategies.templates.rule_30m.Rule30mStrategy",
        config_json="{}",
        start=start.isoformat(),
        end=end.isoformat(),
        interval=interval,
        fixtures_root=str(root),
    )


def test_window_defaults_are_inside_the_sample_and_per_interval():
    root = sample_root()
    for interval in ("30m", "1d", "1M"):
        start, end = resolve_window(root, interval)
        assert start <= end
    assert DEFAULT_WINDOWS["30m"] == 8


def test_truncation_cutoffs_are_interior_sessions():
    root = sample_root()
    start, end = resolve_window(root, "30m")
    request = _request("30m", start, end, root)
    cutoffs = truncation_cutoffs(request)
    assert cutoffs
    assert all(start < cutoff <= end for cutoff in cutoffs)


def test_explicit_window_wins_over_the_default():
    root = sample_root()
    start = dt.date(2024, 1, 3)
    end = dt.date(2024, 1, 5)
    assert resolve_window(root, "30m", start="2024-01-03", end="2024-01-05") == (start, end)


def test_restrict_to_covered_assets_drops_names_with_holes():
    from quantide.service.strategy_engine import restrict_to_covered_assets

    frame = pl.DataFrame(
        {
            "date": [dt.date(2024, 1, 2), dt.date(2024, 1, 2), dt.date(2024, 1, 3)],
            "asset": ["A", "B", "A"],
            "close": [1.0, 1.0, 1.0],
        }
    )
    sessions = [dt.date(2024, 1, 2), dt.date(2024, 1, 3)]
    kept = restrict_to_covered_assets(frame, sessions, as_date=True)
    assert kept["asset"].unique().to_list() == ["A"]


def test_offline_market_restores_the_shared_singletons(tmp_path):
    from quantide.data.models.calendar import calendar
    from quantide.data.models.daily_bars import daily_bars
    from quantide.data.models.stocks import stock_list
    from quantide.service.strategy_market import (
        offline_market,
        prepare_request_market,
        sample_root,
    )

    before = (calendar._path, calendar.day_frames, stock_list.data, daily_bars._initialized)
    start, end = dt.date(2024, 1, 2), dt.date(2024, 1, 10)
    daily, minutes, calendar_path, stock_path = prepare_request_market(
        sample_root(), tmp_path, start, end, "30m"
    )
    with offline_market(daily, minutes, calendar_path, stock_path, tmp_path):
        assert calendar._path == calendar_path
    assert (calendar._path, calendar.day_frames, stock_list.data, daily_bars._initialized) == before


@pytest.mark.parametrize("fail_setup", [False, True])
def test_offline_market_restores_connected_stores(tmp_path, monkeypatch, fail_setup):
    import quantide.data as data
    from quantide.data.models.daily_bars import daily_bars
    from quantide.data.models.daily_basic import daily_basic
    from quantide.data.models.stocks import stock_list
    from quantide.service import strategy_market as market
    from quantide.service.monthly_intents import monthly_intent_store

    start, end = dt.date(2024, 1, 2), dt.date(2024, 1, 10)
    outer = tmp_path / "outer"
    inner = tmp_path / "inner"
    outer.mkdir()
    inner.mkdir()
    parent = market.prepare_request_market(sample_root(), outer, start, end, "30m")
    child = market.prepare_request_market(sample_root(), inner, start, end, "1d")
    with market.offline_market(*parent, outer):
        from quantide.service import monthly_intents

        ledger = monthly_intents.monthly_intent_store
        assert ledger is not monthly_intent_store
        minutes = data.get_minute_bars_store()
        weights = data.get_index_weight_store()
        dates = daily_bars._dates
        stock_path, basic_path = stock_list.path, daily_basic.path
        if fail_setup:

            def fail(*args):
                raise ValueError("invalid index weights")

            monkeypatch.setattr(market, "_isolate_index_weight", fail)
            with pytest.raises(ValueError, match="invalid index weights"):
                with market.offline_market(*child, inner):
                    pytest.fail("setup must fail")
        else:
            with market.offline_market(*child, inner):
                assert daily_bars.store._store_path == inner / "daily" / "part-0.parquet"
                assert data._minute_bars_store is None
        assert daily_bars.store._store_path == outer / "daily" / "part-0.parquet"
        assert daily_bars._dates is dates
        assert (stock_list.path, daily_basic.path) == (stock_path, basic_path)
        assert data.get_minute_bars_store() is minutes
        assert data.get_index_weight_store() is weights
        assert monthly_intents.monthly_intent_store is ledger
    assert monthly_intents.monthly_intent_store is monthly_intent_store


def test_offline_market_isolates_the_index_weight_store(tmp_path):
    """R-11: the replay reads a scratch copy of the index-weight store, then restores."""
    import quantide.data as data_package
    from quantide.service.strategy_market import (
        offline_market,
        prepare_request_market,
        sample_root,
    )

    before = data_package._index_weight_store
    start, end = dt.date(2024, 1, 2), dt.date(2024, 1, 10)
    daily, minutes, calendar_path, stock_path = prepare_request_market(
        sample_root(), tmp_path, start, end, "30m"
    )
    with offline_market(daily, minutes, calendar_path, stock_path, tmp_path):
        isolated = data_package._index_weight_store
        # A private store is installed, never the production singleton.
        assert isolated is not None
        assert isolated is not before
        assert str(tmp_path) in str(getattr(isolated, "_path", tmp_path))
    assert data_package._index_weight_store is before


def test_monthly_intent_evidence_survives_cutoff_before_next_open_fill(monkeypatch, tmp_path):
    from quantide.service import strategy_engine

    cutoff = dt.date(2024, 8, 30)
    baseline = BacktestEvidence(
        orders=({"tm": "2024-09-02 09:30:00", "asset": "A", "side": "buy"},),
        trades=({"tm": "2024-09-02 09:30:00", "asset": "A", "side": "buy"},),
        signals=(
            {
                "signal_date": cutoff.isoformat(),
                "status": "monthly_intent",
                "intent_status": "completed",
                "targets": ("A",),
                "ranking": (),
                "direction": "buy",
                "execute_date": "2024-09-02",
            },
        ),
    )
    future_peek = BacktestEvidence(
        orders=({"tm": "2024-09-02 09:30:00", "asset": "A", "side": "sell"},),
        trades=({"tm": "2024-09-02 09:30:00", "asset": "A", "side": "sell"},),
        signals=(
            {
                "signal_date": cutoff.isoformat(),
                "status": "monthly_intent",
                "intent_status": "pending",
                "targets": ("A",),
                "ranking": (),
                "direction": "sell",
                "execute_date": "2024-09-02",
            },
        ),
    )
    request = EngineRequest(
        strategy_class="monthly.MonthlyStrategy",
        config_json="{}",
        start="2024-01-02",
        end="2024-12-31",
        interval="1M",
        fixtures_root=str(tmp_path),
    )

    def _execute(candidate):
        return future_peek if candidate.cutoff else baseline

    monkeypatch.setattr(strategy_engine, "execute", _execute)
    bundle = EngineBundle(request, request.start_date, request.end_date, (cutoff,))

    outcome = bundle.future(cutoff)

    assert outcome["changed"] is True
    difference = outcome["first_difference"]
    assert difference["kind"] == "signal"
    assert difference["expected"]["direction"] == "buy"
    assert difference["actual"]["direction"] == "sell"


def test_n1_30m_wind_tunnel_shocks_same_day_daily_bar_at_1500(tmp_path):
    """N-1: At 15:00 cutoff under 30m, same-day daily bar is always invisible and shocked."""
    from quantide.service.strategy_engine import EngineRequest, market_for

    daily = _intraday_daily()
    shocked, _ = perturb_market(daily, None, dt.datetime(2024, 1, 3, 15, 0), cheat_on_close=True)
    assert shocked["close"].to_list() == [10.0 * FUTURE_PRICE_FACTOR]

    request = EngineRequest(
        strategy_class="quantide.strategies.templates.rule_30m.Rule30mStrategy",
        config_json='{"fill_mode": "cheat_on_close"}',
        start="2024-01-02",
        end="2024-01-03",
        interval="30m",
        fixtures_root=str(sample_root()),
    )
    with pytest.raises(
        ValueError, match="30 分钟策略暂不支持收盘价成交（cheat_on_close），计划 v0.6"
    ):
        market_for(request, tmp_path)


@pytest.mark.parametrize(
    "bad_path",
    [
        "NoModuleDot",
        "quantide.does.not.exist.FakeStrategy",
        "builtins.dict",
    ],
)
def test_resolve_strategy_class_rejects_invalid_nonempty_paths(bad_path: str) -> None:
    """R-10: non-empty unimportable or non-strategy paths must fail loudly, not return None."""
    from quantide.service.strategy_engine import _resolve_strategy_class

    with pytest.raises(TunnelEnvironmentError):
        _resolve_strategy_class(bad_path)
    assert _resolve_strategy_class("") is None
    assert _resolve_strategy_class("   ") is None


def test_market_for_rejects_bad_strategy_class_path(tmp_path) -> None:
    """R-10: market_for must refuse a non-empty broken strategy_class instead of ignoring class settings."""
    from quantide.service.strategy_engine import EngineRequest, market_for

    request = EngineRequest(
        strategy_class="quantide.does.not.exist.FakeStrategy",
        config_json="{}",
        start="2024-01-02",
        end="2024-01-03",
        interval="1d",
        fixtures_root=str(sample_root()),
    )
    with pytest.raises(TunnelEnvironmentError):
        market_for(request, tmp_path)


from quantide.core.errors import TradeError  # noqa: E402
from quantide.core.strategy import BaseStrategy  # noqa: E402


class _LifecycleParityStrategy(BaseStrategy):
    """Auto-universe strategy used to compare normal BacktestRunner vs local wind-tunnel replay."""

    BAR_INTERVAL = "1d"
    STRATEGY_ID = "LifecycleParityStrategy"
    VERSION = "1.0.0"
    DISPLAY_NAME = "停牌与次新股一致性测试"
    fill_mode = "cheat_on_close"
    WARMUP_SESSIONS = 0
    PARAMS: dict[str, object] = {
        "fill_mode": "cheat_on_close",
        "invest": 50_000,
    }

    @staticmethod
    def default_config() -> dict[str, object]:
        return dict(_LifecycleParityStrategy.PARAMS)

    async def on_bar(self, tm: dt.datetime) -> None:
        from quantide.data.models.calendar import calendar
        from quantide.data.models.daily_bars import daily_bars

        prev_day = calendar.day_shift(tm.date(), -1)
        prev = daily_bars.get_bars_in_range(prev_day, prev_day)
        if prev.is_empty():
            return
        assets = sorted(prev["asset"].unique().to_list())
        for asset in assets:
            pos = self.broker.positions.get(asset)
            held = float(getattr(pos, "shares", 0) or 0) if pos is not None else 0.0
            avail = float(getattr(pos, "avail", 0) or 0) if pos is not None else 0.0
            if asset == "600000.SH" and avail > 0 and tm.date() >= dt.date(2024, 1, 12):
                try:
                    await self.broker.sell(asset, avail, price=0, order_time=tm)
                except TradeError:
                    pass
                continue
            if held <= 0:
                try:
                    await self.broker.buy(asset, 500, price=0, order_time=tm)
                except TradeError:
                    pass


def _seed_e2e_lifecycle_store(root):
    """Build a self-contained local store with multi-day suspension and mid-window new listing."""
    sessions = [
        dt.date(2024, 1, day) for day in (2, 3, 4, 5, 8, 9, 10, 11, 12, 15, 16, 17, 18, 19, 22)
    ]
    window_start = sessions[5]  # 2024-01-09
    end = sessions[-1]  # 2024-01-22
    ipo_day = sessions[8]  # 2024-01-12 (inside window)
    halt_days = {sessions[7], sessions[8], sessions[9], sessions[10]}  # 4-day suspension

    data = root / "data"
    for sub in ("bars/daily", "limit_price", "bars/index", "index_weight", "bars/minute30"):
        (data / sub).mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"date": sessions}).with_columns(
        pl.col("date").cast(pl.Date), pl.lit(1, dtype=pl.Int64).alias("is_open")
    ).write_parquet(data / "calendar.parquet")
    pl.DataFrame(
        {
            "asset": ["000001.SZ", "600000.SH", "301551.SZ"],
            "name": ["平安银行", "浦发银行", "无线传媒"],
            "pinyin": ["PAYH", "PFYH", "WXCM"],
            "list_date": [dt.date(1991, 4, 3), dt.date(1999, 11, 10), ipo_day],
            "delist_date": [None, None, None],
        }
    ).with_columns(
        pl.col("list_date").cast(pl.Date), pl.col("delist_date").cast(pl.Date)
    ).write_parquet(data / "stock_list.parquet")

    rows = []
    limit_rows = []
    adj_rows = []
    basic_rows = []
    for idx, day in enumerate(sessions):
        for asset, base in (("000001.SZ", 10.0), ("600000.SH", 8.0)):
            is_halt = asset == "600000.SH" and day in halt_days
            price = round(base + idx * 0.1, 2)
            vol = 0.0 if is_halt else 1_000_000.0
            amt = 0.0 if is_halt else price * vol
            rows.append(
                {
                    "date": day,
                    "asset": asset,
                    "open": price,
                    "high": round(price * 1.02, 2),
                    "low": round(price * 0.98, 2),
                    "close": price,
                    "volume": vol,
                    "amount": amt,
                    "adjust": 1.0,
                    "is_st": False,
                    "up_limit": round(price * 1.1, 2),
                    "down_limit": round(price * 0.9, 2),
                }
            )
            limit_rows.append(
                {
                    "date": day,
                    "asset": asset,
                    "up_limit": round(price * 1.1, 2),
                    "down_limit": round(price * 0.9, 2),
                }
            )
            adj_rows.append({"date": day, "asset": asset, "adj_factor": 1.0})
            basic_rows.append({"date": day, "asset": asset, "total_mv": 1e10, "circ_mv": 1e10})
        if day >= ipo_day:
            price = round(20.0 + idx * 0.2, 2)
            rows.append(
                {
                    "date": day,
                    "asset": "301551.SZ",
                    "open": price,
                    "high": round(price * 1.02, 2),
                    "low": round(price * 0.98, 2),
                    "close": price,
                    "volume": 500_000.0,
                    "amount": price * 500_000.0,
                    "adjust": 1.0,
                    "is_st": False,
                    "up_limit": round(price * 1.2, 2),
                    "down_limit": round(price * 0.8, 2),
                }
            )
            limit_rows.append(
                {
                    "date": day,
                    "asset": "301551.SZ",
                    "up_limit": round(price * 1.2, 2),
                    "down_limit": round(price * 0.8, 2),
                }
            )
            adj_rows.append({"date": day, "asset": "301551.SZ", "adj_factor": 1.0})
            basic_rows.append({"date": day, "asset": "301551.SZ", "total_mv": 5e9, "circ_mv": 5e9})

    part_dir = data / "bars/daily/partition_key_year=2024/partition_key_month=01"
    part_dir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Date)).sort(
        ["asset", "date"]
    ).write_parquet(part_dir / "part-0.parquet")
    lim_dir = data / "limit_price/partition_key_year=2024/partition_key_month=01"
    lim_dir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(limit_rows).with_columns(pl.col("date").cast(pl.Date)).write_parquet(
        lim_dir / "part-0.parquet"
    )
    pl.DataFrame(adj_rows).with_columns(pl.col("date").cast(pl.Date)).write_parquet(
        data / "adj_factor.parquet"
    )
    pl.DataFrame(basic_rows).with_columns(pl.col("date").cast(pl.Date)).write_parquet(
        data / "daily_basic.parquet"
    )
    return window_start, end


@pytest.fixture
def isolated_market_stores():
    import quantide.data as data_package
    from quantide.service.strategy_market import _preserve_market_stores

    with _preserve_market_stores():
        bars, limits = data_package._index_bars_store, data_package._limit_price_store
        try:
            yield
        finally:
            data_package._index_bars_store = bars
            data_package._limit_price_store = limits


@pytest.mark.usefixtures("isolated_market_stores")
def test_offline_market_reads_only_materialized_index_weight_slice(tmp_path):
    """R-11 & N-12: offline_market reads materialized slice, never private global store or swallows errors."""
    from quantide.data import get_index_weight_store, init_data
    from quantide.data.sqlite import db
    from quantide.service.local_market_snapshot import read_local_store_market, write_local_market
    from quantide.service.strategy_market import offline_market, prepare_local_market

    store_home = tmp_path / "global_store"
    mat_dir = tmp_path / "materialized"
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    sessions = [dt.date(2024, 1, day) for day in (2, 3, 4, 5, 8)]
    (store_home / "data" / "bars" / "daily").mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"date": sessions}).with_columns(
        pl.col("date").cast(pl.Date), pl.lit(1, dtype=pl.Int64).alias("is_open")
    ).write_parquet(store_home / "data" / "calendar.parquet")
    pl.DataFrame(
        {
            "date": sessions,
            "asset": ["000001.SZ"] * len(sessions),
            "open": [10.0] * len(sessions),
            "high": [10.2] * len(sessions),
            "low": [9.8] * len(sessions),
            "close": [10.0] * len(sessions),
            "volume": [1000.0] * len(sessions),
            "amount": [10000.0] * len(sessions),
            "adjust": [1.0] * len(sessions),
            "is_st": [False] * len(sessions),
            "up_limit": [11.0] * len(sessions),
            "down_limit": [9.0] * len(sessions),
        }
    ).with_columns(pl.col("date").cast(pl.Date)).write_parquet(
        store_home / "data" / "bars" / "daily" / "part-0.parquet"
    )
    pl.DataFrame(
        {
            "asset": ["000001.SZ", "888888.SZ"],
            "name": ["平安", "全局干扰"],
            "list_date": [dt.date(1991, 4, 3), dt.date(1991, 4, 3)],
            "delist_date": [None, None],
        }
    ).with_columns(
        pl.col("list_date").cast(pl.Date), pl.col("delist_date").cast(pl.Date)
    ).write_parquet(store_home / "data" / "stock_list.parquet")

    # Seed signed snapshot BEFORE adding extra un-signed global rows.
    from quantide.data.models.calendar import Calendar
    from quantide.data.stores.index_weight import IndexWeightStore

    cal = Calendar()
    cal.load(store_home / "data" / "calendar.parquet", fetch_missing=False)
    iw = IndexWeightStore(store_home / "data" / "index_weight", cal)
    iw.append_data(
        pl.DataFrame(
            {
                "date": [sessions[0]],
                "index_code": ["000300.SH"],
                "con_code": ["000001.SZ"],
                "weight": [100.0],
            }
        ).with_columns(pl.col("date").cast(pl.Date))
    )
    frames = read_local_store_market(
        store_home, assets=["000001.SZ"], start=sessions[0], end=sessions[-1], warmup_sessions=0
    )
    write_local_market(frames, mat_dir)

    # Now mutate the global store on disk and install it globally via official init_data.
    iw.append_data(
        pl.DataFrame(
            {
                "date": [sessions[0], dt.date(2024, 12, 31)],
                "index_code": ["000300.SH", "000300.SH"],
                "con_code": ["888888.SZ", "999999.SZ"],
                "weight": [50.0, 50.0],
            }
        ).with_columns(pl.col("date").cast(pl.Date))
    )
    prev_db = db.db_path if db.is_ready else None
    try:
        init_data(store_home, init_db=True, db_path=tmp_path / "app.db", fetch_missing=False)
        market = prepare_local_market(mat_dir, scratch, sessions[0], sessions[-1], "1d")
        with offline_market(*market, scratch):
            isolated = get_index_weight_store()
            cons = isolated.constituents("000300.SH", as_of=dt.date(2024, 12, 31))
            assert cons["con_code"].to_list() == ["000001.SZ"]
    finally:
        if prev_db:
            db.init(prev_db)
        else:
            db._initialized = False
            db.db_path = ""

    # Corrupted scratch index_weight.parquet must fail loudly, not be swallowed.
    (scratch / "index_weight.parquet").write_bytes(b"corrupt")
    with pytest.raises(pl.exceptions.ComputeError):
        with offline_market(*market, scratch):
            pass


@pytest.mark.usefixtures("isolated_market_stores")
def test_e2e_local_replay_matches_normal_backtest_with_suspension_and_new_listing(tmp_path):
    """R-08 E2E: normal BacktestRunner and wind-tunnel local replay produce identical orders/fills."""
    import asyncio

    from quantide.core.enums import FrameType
    from quantide.data import init_data
    from quantide.data.sqlite import db
    from quantide.service.local_market_snapshot import read_local_store_market
    from quantide.service.runner import BacktestRunner
    from quantide.service.strategy_engine import build_local_bundle, run_backtest

    store_home = tmp_path / "store"
    window_start, end = _seed_e2e_lifecycle_store(store_home)
    prev_db = db.db_path if db.is_ready else None

    pid = "bt-r08-e2e"
    cfg = _LifecycleParityStrategy.default_config()
    try:
        init_data(store_home, init_db=True, db_path=tmp_path / "normal.db", fetch_missing=False)
        asyncio.run(
            BacktestRunner().run(
                _LifecycleParityStrategy,
                cfg,
                window_start,
                end,
                frame_type=FrameType.DAY,
                initial_cash=1_000_000,
                portfolio_id=pid,
            )
        )
        normal_orders = reduce_orders(db.orders_all(pid))
        normal_trades = reduce_trades(db.trades_all(pid))
    finally:
        if prev_db:
            db.init(prev_db)
        else:
            db._initialized = False
            db.db_path = ""

    frames = read_local_store_market(
        store_home, assets=None, start=window_start, end=end, warmup_sessions=0
    )
    assert set(frames.snapshot.assets) == {"000001.SZ", "301551.SZ", "600000.SH"}

    bundle = build_local_bundle(
        _LifecycleParityStrategy, frames, tmp_path / "materialized", config=cfg
    )
    evidence = run_backtest(bundle.request)

    assert evidence.error == ""
    assert evidence.orders == normal_orders
    assert evidence.trades == normal_trades
    traded_assets = {row["asset"] for row in evidence.trades}
    assert {"000001.SZ", "600000.SH", "301551.SZ"} <= traded_assets
    # Suspended days must produce JUNK/rejected sell attempts, never silent fills.
    assert any(
        o["asset"] == "600000.SH" and o["status"] != 0 and o["side"] == "sell"
        for o in evidence.orders
    )

    # Editing suspended-day bar alters snapshot digest.
    part = (
        store_home / "data/bars/daily/partition_key_year=2024/partition_key_month=01/part-0.parquet"
    )
    pl.read_parquet(part).with_columns(
        pl.when((pl.col("asset") == "600000.SH") & (pl.col("date") == dt.date(2024, 1, 12)))
        .then(pl.col("close") + 0.25)
        .otherwise(pl.col("close"))
        .alias("close")
    ).write_parquet(part)
    mutated = read_local_store_market(
        store_home, assets=None, start=window_start, end=end, warmup_sessions=0
    )
    assert mutated.snapshot.digest != frames.snapshot.digest
