"""Replay five controlled scenarios with production strategies in a fresh subprocess."""

import asyncio
import datetime as dt
from pathlib import Path

from daily_actual import POOL

from quantide.core.enums import FrameType
from quantide.data import init_data
from quantide.data.sqlite import db
from quantide.service.backtest_broker import BacktestBroker
from quantide.service.runner import BacktestRunner
from quantide.strategies.example.lightgbm_1m import LightGBM1MStrategy
from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy
from quantide.strategies.example.monthly_ma import MonthlyMAStrategy
from quantide.strategies.templates.rule_30m import Rule30mStrategy
from quantide.strategies.templates.rule_rotation import RuleRotationStrategy

SCENARIOS = {
    "monthly_ma": (
        MonthlyMAStrategy,
        "04-29",
        "12-30",
        FrameType.MONTH,
        dict(signal_asset="000001.SZ", invest_amount=100000),
    ),
    "rule_rotation": (
        RuleRotationStrategy,
        "11-11",
        "12-30",
        FrameType.DAY,
        dict(pool=["600519.SH", "000001.SZ", "600036.SH"], lookback=20, top_k=2, invest=100000),
    ),
    "rule_30m": (
        Rule30mStrategy,
        "11-11",
        "12-30",
        FrameType.MIN30,
        dict(symbols=["000001.SZ"], fast=4, slow=12, volume_ratio=1.2, invest=100000),
    ),
    "lightgbm_1m": (
        LightGBM1MStrategy,
        "01-02",
        "12-30",
        FrameType.MONTH,
        dict(
            pool=POOL,
            top_k=5,
            train_months=12,
            retrain_months=12,
            min_history_months=2,
            invest_amount=190000,
        ),
    ),
    "lightgbm_30m": (
        LightGBM30mStrategy,
        "11-11",
        "11-22",
        FrameType.MIN30,
        dict(
            pool=POOL,
            top_k=3,
            train_window_bars=480,
            retrain_bars=40,
            embargo_bars=1,
            min_history_bars=60,
            invest_amount=100000,
        ),
    ),
}


def run(scenario: str, data_home: Path, scratch: Path) -> dict:
    from scenario_observe import attach

    cls, start, end, interval, options = SCENARIOS[scenario]
    portfolio = "cert-" + scenario
    start_day, end_day = [dt.date.fromisoformat("2024-" + s) for s in (start, end)]
    db_path = str(scratch / "cert.sqlite")
    init_data(str(data_home), init_db=True, db_path=db_path, fetch_missing=False)
    ml = scenario.startswith("lightgbm_")
    config = {
        **cls.default_config(),
        **options,
        "fill_mode": "next_open",
        "commission": 0.0001 if ml else 0.0005,
        "min_commission": 5,
        "stamp_duty": 0.0005 if ml else 0,
        "transfer_fee": 0.00001 if ml else 0,
        "slippage": 0.001 if ml else 0,
    }
    decisions, terminal_ids, final = {}, set(), {}

    def trade_ids():
        trades = db.trades_all(portfolio_id=portfolio)
        return set(trades["tid"].to_list()) if trades.height else set()

    class Broker(BacktestBroker):
        async def stop_backtest(self):
            before = trade_ids()
            await super().stop_backtest()
            terminal_ids.update(trade_ids() - before)
            final.update(
                cash=self.cash, market_value=self.market_value(), equity=self.total_asset()
            )

    class Runner(BacktestRunner):
        @staticmethod
        def _build_strategy(cls, broker, config, plan):
            strategy = BacktestRunner._build_strategy(cls, broker, config, plan)
            attach(scenario, strategy, decisions)
            return strategy

    report = asyncio.run(
        Runner(broker_class=Broker).run(
            cls, config, start_day, end_day, interval, 1_000_000.0, portfolio, db_path
        )
    )
    ledger = {}
    for r in db.query_assets(portfolio_id=portfolio).iter_rows(named=True):
        date = str(r["dt"])[:10]
        if date >= start_day.isoformat():
            ledger[date] = dict(
                cash=r["cash"], market_value=r["market_value"], equity=r["total"], positions={}
            )
    for r in db.query_positions(portfolio_id=portfolio).iter_rows(named=True):
        date = str(r["dt"])[:10]
        if date in ledger and r["shares"] > 0:
            ledger[date]["positions"][r["asset"]] = {"shares": r["shares"], "avail": r["avail"]}
    fills, closing = [], []
    for r in db.trades_all(portfolio_id=portfolio).iter_rows(named=True):
        (closing if r["tid"] in terminal_ids else fills).append(
            {
                **{k: r[k] for k in ("asset", "shares", "price", "amount", "fee")},
                "tm": str(r["tm"]),
                "side": {1: "buy", -1: "sell"}[int(r["side"])],
            }
        )
    return dict(
        decisions=decisions,
        ledger=ledger,
        ledger_post_final=True,
        fills=fills,
        liquidation=closing,
        final=final,
        metrics={"Value." + k: v for k, v in report["metrics"]["Value"].items()},
    )
