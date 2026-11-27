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
    shocked, _ = perturb_market(
        daily, None, dt.datetime(2024, 1, 3, 15, 0), cheat_on_close=True
    )
    assert shocked["close"].to_list() == [10.0 * FUTURE_PRICE_FACTOR]


def test_a_mid_session_daily_bar_stays_invisible_even_under_cheat_on_close():
    """R-10: cheat_on_close only opens the *last* slot, not intraday slots."""
    daily = _intraday_daily()
    shocked, _ = perturb_market(
        daily, None, dt.datetime(2024, 1, 3, 13, 30), cheat_on_close=True
    )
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
    shocked, _ = perturb_market(
        daily, None, dt.datetime(2024, 1, 3, 15, 0), cheat_on_close=True
    )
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
