"""Observe the real RC1 daily strategy without substituting features, predictions or orders."""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path

from quantide.core.enums import FrameType
from quantide.data import init_data
from quantide.data.sqlite import db
from quantide.service.backtest_broker import BacktestBroker
from quantide.service.runner import BacktestRunner
from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

POOL = """600000.SH 600009.SH 600016.SH 600028.SH 600030.SH 600036.SH 600048.SH
600050.SH 600104.SH 600276.SH 600309.SH 600519.SH 600585.SH 600690.SH
600887.SH 601012.SH 601088.SH 601166.SH 601318.SH 601398.SH 000001.SZ
000002.SZ 000063.SZ 000333.SZ 000338.SZ 000651.SZ 000725.SZ 000858.SZ
002415.SZ 002594.SZ""".split()
CONFIG = dict(
    symbols=POOL,
    top_k=5,
    universe_mode="random_sample",
    universe_size=30,
    universe_seed=42,
    universe_rebalance_days=20,
    train_window=20,
    future_return_horizon=3,
    retrain_days=5,
    label_kind="raw_return",
    fill_mode="next_open",
    commission=0.0001,
    min_commission=5,
    stamp_duty=0.0005,
    transfer_fee=0.00001,
    slippage=0.001,
)


def run(data_home: Path, scratch: Path) -> dict:
    portfolio = "cert-lightgbm-1d"
    db_path = str(scratch / "cert.sqlite")
    init_data(str(data_home), init_db=True, db_path=db_path, fetch_missing=False)
    decisions, ledger, final, terminal_ids = {}, {}, {}, set()

    def balance(broker):
        return {
            "cash": broker.cash,
            "market_value": broker.market_value(),
            "equity": broker.total_asset(),
        }

    def trade_ids():
        trades = db.trades_all(portfolio_id=portfolio)
        return set(trades["tid"].to_list()) if trades.height else set()

    class ObserverBroker(BacktestBroker):
        async def stop_backtest(self):
            before = trade_ids()
            await super().stop_backtest()
            terminal_ids.update(trade_ids() - before)
            final.update(balance(self))

    class ObserverRunner(BacktestRunner):
        @staticmethod
        def _build_strategy(cls, broker, config, plan):
            strategy = BacktestRunner._build_strategy(cls, broker, config, plan)
            original_bar, original_close = strategy.on_bar, strategy.on_day_close

            async def on_bar(tm):
                await original_bar(tm)
                record = strategy._decision or {}
                date = record.get("signal_date")
                if date == tm.date().isoformat() and record.get("status") == "ready":
                    decisions[date] = {
                        "ranking": [v["asset"] for v in record["full_ranking"]],
                        "targets": list(record["targets"]),
                        "cutoff": record["data_cutoff"],
                        "provenance": dict(record["provenance"]),
                    }

            async def on_close(tm):
                await original_close(tm)
                # Broker.settle already ran; stop_backtest has not run yet, also on the last date.
                ledger[tm.date().isoformat()] = {
                    **balance(broker),
                    "positions": {
                        a: {"shares": p.shares, "avail": p.avail}
                        for a, p in broker.positions.items()
                        if p.shares
                    },
                }

            strategy.on_bar, strategy.on_day_close = on_bar, on_close
            return strategy

    report = asyncio.run(
        ObserverRunner(broker_class=ObserverBroker).run(
            LightGBM1DStrategy,
            {**LightGBM1DStrategy.default_config(), **CONFIG},
            dt.date(2024, 1, 2),
            dt.date(2024, 12, 30),
            FrameType.DAY,
            1_000_000.0,
            portfolio,
            db_path,
        )
    )
    fills, liquidation = [], []
    for r in db.trades_all(portfolio_id=portfolio).iter_rows(named=True):
        side = {1: "buy", -1: "sell"}[int(r["side"])]
        record = {k: r[k] for k in ("asset", "shares", "price", "amount", "fee")}
        (liquidation if r["tid"] in terminal_ids else fills).append(
            {**record, "tm": str(r["tm"]), "side": side}
        )
    return dict(
        decisions=decisions,
        fills=fills,
        liquidation=liquidation,
        ledger=ledger,
        final=final,
        metrics={"Value." + k: v for k, v in report["metrics"]["Value"].items()},
    )
