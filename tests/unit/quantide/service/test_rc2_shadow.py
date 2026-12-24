"""Daily T+1 replay and tracking regression cases use a local ledger only."""

import datetime as dt
from types import SimpleNamespace as NS

import polars as pl
import pytest

from quantide.service import shadow_broker, strategy_tasks
from quantide.service.discovery import strategy_loader
from quantide.service.strategy_tracking import TrackingStore

T = dt.date(2024, 1, 2)
NEXT = dt.date(2024, 1, 3)
S = "600519.SH"


def test_daily_waits_for_history_and_commits_open_once(tmp_path, monkeypatch):
    class Strategy:
        def __init__(self, broker, config):
            self.broker = broker

        async def init(self):
            pass

        async def on_bar(self, now):
            if now.date() == T:
                await self.broker.buy_amount(S, 10000)

    ready = {T}

    def bars(start, end, **kwargs):
        if start not in ready:
            return pl.DataFrame()
        return pl.DataFrame(
            [
                dict(
                    asset=S,
                    date=start,
                    open=20.0,
                    close=21.0,
                    volume=1000.0,
                    up_limit=22.0,
                    down_limit=18.0,
                )
            ]
        )

    store = TrackingStore(tmp_path / "shadow.db")
    store.ensure_run("r", "p", start_date=T)
    store.save_shadow_state("r", "p", cash=100000, positions=[])
    monkeypatch.setattr(strategy_tasks, "tracking_store", store)
    monkeypatch.setattr(strategy_loader, "load_from_cache", lambda: {"Demo": Strategy})
    # Replay and close reconciliation must see the same isolated price history.
    monkeypatch.setattr(shadow_broker.daily_bars, "get_bars_in_range", bars)
    monkeypatch.setattr(
        strategy_tasks.calendar, "day_shift", lambda day, n: day + dt.timedelta(days=n)
    )
    rt = NS(
        runtime_id="r",
        portfolio_id="p",
        status="running",
        interval="1d",
        strategy_name="Demo",
        config={"fill_mode": "next_open", "slippage": 0},
        principal=100000,
        broker=NS(positions={}, asset=NS(total=100000, cash=100000, market_value=0)),
    )
    mgr = strategy_tasks.StrategyTaskManager()
    monkeypatch.setattr(mgr, "_runtime", lambda _: rt)
    monkeypatch.setattr(mgr, "_trading_day", lambda: T)
    mgr.run_eod("r")
    assert len(store.list_next_open_intents(runtime_id="r:shadow")) == 1
    monkeypatch.setattr(mgr, "_trading_day", lambda: NEXT)
    mgr.run_morning("r")
    mgr.run_eod("r")
    assert len(store.list_next_open_intents(runtime_id="r:shadow")) == 1
    assert store.get_run("r")["last_tracking_date"] == T.isoformat()
    assert store.get_run("r")["gap_dates"] == [NEXT.isoformat()]
    ready.add(NEXT)
    with monkeypatch.context() as patch:
        original = TrackingStore.save_daily

        def fail_before_commit(self, **kwargs):
            if kwargs["source"] == "dry_run":
                raise RuntimeError("interrupted")
            original(self, **kwargs)

        patch.setattr(TrackingStore, "save_daily", fail_before_commit)
        with pytest.raises(RuntimeError, match="interrupted"):
            mgr.run_eod("r")
    assert store.get_shadow_state("r")["cash"] == 100000
    assert len(store.list_next_open_intents(runtime_id="r:shadow")) == 1
    monkeypatch.setattr(strategy_tasks, "tracking_store", TrackingStore(store.path))
    mgr.run_eod("r")
    mgr.run_eod("r")
    assert len(store.list_next_open_intents(runtime_id="r:shadow", status="processed")) == 1
    assert not store.get_run("r")["gap_dates"]
    row = store.latest_daily("r", "dry_run")
    assert row["date"] == NEXT.isoformat()
    assert len(row["trades"]) == 1 and row["trades"][0]["price"] == 20
    assert row["positions"][0]["avail"] == 0
    assert row["market_value"] == 21 * 400
    assert row["cash"] == store.get_shadow_state("r")["cash"] < 100000


@pytest.mark.parametrize("lagging", ["dry_run", "actual"])
def test_reconciliation_cannot_copy_a_stale_snapshot_into_today(tmp_path, monkeypatch, lagging):
    store = TrackingStore(tmp_path / "tracking.db")
    monkeypatch.setattr(strategy_tasks, "tracking_store", store)
    monkeypatch.setattr(strategy_tasks, "_close_bars", lambda *_: {S: {"open": 20, "close": 21}})
    runtime = NS(runtime_id="r", portfolio_id="p", config={"fill_mode": "next_open"})
    for source in ("actual", "dry_run"):
        store.save_daily(
            runtime_id="r",
            portfolio_id="p",
            day=T if source == lagging else NEXT,
            source=source,
            cash=0,
            nav=2000,
            market_value=2000,
            positions=[{"asset": S, "shares": 100}],
        )
    before = store.list_daily("r")
    strategy_tasks.StrategyTaskManager()._reconcile_close(runtime, NEXT)
    assert store.list_daily("r") == before


def test_tracking_keeps_latest_and_disabled(tmp_path):
    store = TrackingStore(tmp_path / "track.db")
    store.ensure_run("r", "p", dry_run_enabled=False)
    store.ensure_run("r", "p")
    assert not store.get_run("r")["dry_run_enabled"]
    with store.transaction() as tx:
        for offset in range(260):
            for source in ("actual", "dry_run"):
                tx.save_daily(
                    runtime_id="r",
                    portfolio_id="p",
                    day=T + dt.timedelta(days=offset),
                    source=source,
                    nav=offset,
                    cash=offset,
                    market_value=0,
                    positions=[],
                )
    assert [row["nav"] for row in store.list_daily("r")[-2:]] == [259, 259]
    assert store.latest_daily("r", "actual")["nav"] == 259


def test_factor_ratio_applied_once_and_missing_is_visible(tmp_path, monkeypatch):
    from quantide.data.models import Position
    from quantide.service import session_factors as factors

    positions = {s: Position("p", T, s, 100, 0, 10, 0, 1000) for s in (S, "000001.SZ")}
    frame = pl.DataFrame({"date": [T, NEXT], "asset": [S, S], "adjust": [1.0, 2.0]})
    monkeypatch.setattr(factors.daily_bars, "get_close_adjust_factor", lambda *args: frame)
    missing = factors.roll_paper_positions(positions, NEXT)
    assert missing == {"000001.SZ"}
    assert factors.roll_paper_positions(positions, NEXT) == missing
    assert positions["000001.SZ"].dt == T
    assert positions["000001.SZ"].avail == 100
    assert (positions[S].avail, positions[S].shares, positions[S].price) == (200, 200, 5)
    assert positions["000001.SZ"].shares == 100
    store = TrackingStore(tmp_path / "gaps.db")
    factors.record_factor_gap(store, "p", NEXT, missing)
    assert "000001.SZ" in factors.factor_notice(store, "p")
    assert not factors.factor_notice(store, "unrelated")


def test_readonly_historical_oversell_screen(tmp_path):
    import sqlite3

    from scripts.audit_paper_positions import review

    path = tmp_path / "backup.db"
    conn = sqlite3.connect(path)
    conn.executescript("""CREATE TABLE portfolios (portfolio_id TEXT, kind TEXT);
        CREATE TABLE trades (portfolio_id TEXT,asset TEXT, tm TEXT, side INTEGER, shares REAL);
        INSERT INTO portfolios VALUES ('p','sim'),('backtest','bt');
        INSERT INTO trades VALUES ('p','A','1',1,100), ('p','A','2',-1,100),
        ('p','A','3',-1,100),('backtest','A','3',-1,500);""")
    conn.close()
    before = path.read_bytes()
    assert review(path) == [("p", "A", "3", -100)]
    assert before == path.read_bytes()


def test_tick_rounding_and_limit_clamp_on_both_sides():
    from quantide.core.enums import OrderSide

    broker = shadow_broker.ShadowBroker(
        portfolio_id="p",
        principal=10000,
        config={"fill_mode": "next_open", "slippage": 0.001},
        trade_date=T,
    )
    broker._open_cache[S] = 10.01
    broker._price_cache[S] = 10.5
    broker._limit_cache[S] = (9, 11)
    assert broker._fill_price(S, OrderSide.BUY) == 10.03
    assert broker._fill_price(S, OrderSide.BUY, 10.02) == 10.02
    assert broker._fill_price(S, OrderSide.SELL) == 9.99
    assert broker._fill_price(S, OrderSide.SELL, 10.0) == 10.0


def test_monthly_is_not_attached_to_daily_shadow(tmp_path, monkeypatch):
    store = TrackingStore(tmp_path / "track.db")
    monkeypatch.setattr(strategy_tasks, "tracking_store", store)
    tasks = strategy_tasks.StrategyTaskManager()
    tasks.attach(NS(runtime_id="r", portfolio_id="p", interval="1M", mode="paper"))
    assert not tasks._attached and store.get_run("r") is None


def test_retrying_a_waiting_slot_keeps_earlier_fills(tmp_path):
    from quantide.service.strategy_runtime import StrategyRuntimeManager
    from quantide.service.strategy_session import StrategySession

    store = TrackingStore(tmp_path / "retry.db")
    store.ensure_run("r", "p", start_date=T, bar_interval="30m")
    trades = [{"tid": "a", "tm": "2024-01-02 09:50:00"}]
    broker = NS(asset=NS(total=1000), query_trades=lambda: trades)
    runtime = NS(runtime_id="r", portfolio_id="p", broker=broker)
    session = StrategySession(
        StrategyRuntimeManager(store), runtime, NS(), [], broker, "30m", "next_open", (NS, NS)
    )
    slot = dt.datetime.combine(T, dt.time(10))
    session._record_actual_bar(slot, write_once=False)
    trades.append({"tid": "b", "tm": "2024-01-02 10:00:00"})
    session._record_actual_bar(slot, write_once=False)
    session._record_actual_bar(slot, write_once=False)
    session._record_actual_bar(slot + dt.timedelta(minutes=30))
    first, second = store.list_bars("r", source="actual")
    assert first["trades"] == trades and second["trades"] == []
