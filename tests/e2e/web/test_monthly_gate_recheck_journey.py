"""A real 1M backtest -> local gate -> first Dev Stub paper deployment journey."""

from __future__ import annotations

import datetime as dt
import time
from pathlib import Path

import polars as pl
import pytest

from quantide.data.sqlite import db
from quantide.service.backtest_options import resolve_execution
from quantide.service.discovery import strategy_loader
from quantide.service.monthly_intents import MonthlyIntentStore
from quantide.service.strategy_gate_jobs import reset_gate_jobs
from quantide.service.strategy_reports import load_report
from quantide.service.strategy_runtime import strategy_runtime_manager
from tests.e2e.support.monthly_seed import MONTHLY_ASSET, seed_monthly_market
from tests.e2e.web.test_daily_gate_recheck_journey import (
    _paper_account_count,
    _paper_count_for,
    _wait_backtest_finished,
)

START = dt.date(2024, 5, 1)
END = dt.date(2024, 9, 27)


def _bind_isolated_monthly_intents(app_config_dir: Path):
    """Use the real file-backed ledger, rooted in this test's Dev Stub profile."""
    from quantide.service import monthly_intents
    from quantide.strategies.example import lightgbm_1m, monthly_ma

    previous = (
        monthly_intents.monthly_intent_store,
        monthly_ma.monthly_intent_store,
        lightgbm_1m.monthly_intent_store,
    )
    store = MonthlyIntentStore(app_config_dir / "monthly-intents.json")
    monthly_intents.monthly_intent_store = store
    monthly_ma.monthly_intent_store = store
    lightgbm_1m.monthly_intent_store = store
    return store, previous


def _restore_monthly_intents(previous) -> None:
    from quantide.service import monthly_intents
    from quantide.strategies.example import lightgbm_1m, monthly_ma

    (
        monthly_intents.monthly_intent_store,
        monthly_ma.monthly_intent_store,
        lightgbm_1m.monthly_intent_store,
    ) = previous


def _wait_gate_job(client, portfolio_id: str, timeout: float = 120.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = client.get(f"/strategy/backtest/{portfolio_id}/gate/status?format=json")
        assert response.status_code == 200
        payload = response.json()
        job = payload.get("job")
        if job and job.get("status") in {"completed", "failed"}:
            return payload
        time.sleep(0.1)
    raise AssertionError(f"1M gate check for {portfolio_id} did not finish within {timeout}s")


def _seed(paper_session) -> None:
    seed_monthly_market(paper_session.market_home)


def _submit_monthly_backtest(client) -> tuple[str, str]:
    detail = client.get("/strategy/MonthlyMAStrategy")
    assert detail.status_code == 200
    response = client.post(
        "/strategy/MonthlyMAStrategy/backtest/run",
        data={
            "start_date": START.isoformat(),
            "end_date": END.isoformat(),
            "interval": "1M",
            "initial_cash": "1000000",
            "param_signal_asset": MONTHLY_ASSET,
            "param_invest_amount": "100000",
            "param_short_window": "3",
            "param_long_window": "12",
            "param_fill_mode": "next_open",
            "param_slippage": "0.001",
        },
        follow_redirects=False,
    )
    assert response.status_code == 200
    report_url = response.headers.get("HX-Redirect", "")
    assert report_url.startswith("/strategy/backtest/")
    portfolio_id = report_url.rsplit("/", 1)[-1]
    _wait_backtest_finished(portfolio_id)
    run = strategy_runtime_manager.get_backtest_run_or_resolve(portfolio_id)
    assert run is not None and run.status == "finished" and run.interval == "1M"
    trades = db.trades_all(portfolio_id)
    assert trades.height > 0
    persisted = db.query(
        "SELECT portfolio_id FROM portfolios WHERE portfolio_id = ?", [portfolio_id]
    )
    assert persisted is not None and len(list(persisted)) == 1
    return portfolio_id, report_url


def _tamper_monthly_market(market_home: Path) -> tuple[Path, object]:
    path = (
        market_home
        / "data/bars/daily/partition_key_year=2024/partition_key_month=08/part-0.parquet"
    )
    frame = pl.read_parquet(path)
    changed = frame.with_columns(
        pl.when((pl.col("asset") == MONTHLY_ASSET) & (pl.col("date") == dt.date(2024, 8, 30)))
        .then(pl.col("close") + 0.05)
        .otherwise(pl.col("close"))
        .alias("close")
    )
    assert changed["close"].sum() != frame["close"].sum()
    changed.write_parquet(path)
    return path, frame


def _assert_monthly_intent_ledger(store: MonthlyIntentStore, portfolio_id: str, market_home: Path) -> None:
    """Each real backtest intent decides on the true month-end and fills next month."""
    calendar = pl.read_parquet(market_home / "data/calendar.parquet").filter(
        pl.col("is_open") == 1
    )
    days = sorted(
        value for value in calendar["date"].to_list() if isinstance(value, dt.date)
    )
    by_month: dict[tuple[int, int], list[dt.date]] = {}
    for day in days:
        by_month.setdefault((day.year, day.month), []).append(day)
    ledger = store.ledger()
    assert ledger["pending"] == {}
    assert ledger["completed"], "the real 1M backtest must have written intents"
    intents = list(ledger["completed"].values())
    assert {item["asset"] for item in intents} == {MONTHLY_ASSET}
    assert {item["strategy"] for item in intents} == {"MonthlyMAStrategy"}
    trades = db.trades_all(portfolio_id)
    executed = sorted(
        (raw if isinstance(raw, dt.datetime) else dt.datetime.fromisoformat(str(raw))).date()
        for raw in trades["tm"].to_list()
    )
    expected: list[dt.date] = []
    for intent in intents:
        signal_date = dt.date.fromisoformat(str(intent["signal_date"]))
        execute_date = dt.date.fromisoformat(str(intent["execute_date"]))
        month_days = by_month[(signal_date.year, signal_date.month)]
        assert signal_date == month_days[-1], intent
        following = [day for day in days if day > signal_date]
        assert following, intent
        assert execute_date == following[0], intent
        assert execute_date > signal_date, intent
        expected.append(execute_date)
    assert sorted(expected) == executed, (expected, executed)


def _assert_monthly_open_fills(portfolio_id: str, market_home: Path) -> None:
    trades = db.trades_all(portfolio_id)
    calendar = pl.read_parquet(market_home / "data/calendar.parquet").filter(
        pl.col("is_open") == 1
    )
    days = [value for value in calendar["date"].to_list() if isinstance(value, dt.date)]
    first_open = {}
    for day in days:
        first_open.setdefault((day.year, day.month), day)
    assert trades.height > 0
    for raw in trades["tm"].to_list():
        moment = raw if isinstance(raw, dt.datetime) else dt.datetime.fromisoformat(str(raw))
        assert moment.time() == dt.time(9, 30)
        assert moment.date() == first_open[(moment.year, moment.month)]


@pytest.mark.e2e
@pytest.mark.e2e_paper
def test_real_monthly_backtest_recheck_and_first_paper_deployment(paper_session) -> None:
    """Prove a real DB 1M run, monthly-intent S1-S5 report, and first paper deploy."""
    reset_gate_jobs()
    client = paper_session.client
    before_accounts = _paper_account_count()
    assert before_accounts == 0
    store, previous_stores = _bind_isolated_monthly_intents(paper_session.app_config_dir)
    assert store.path.is_relative_to(paper_session.app_config_dir)
    paper_runtime = None
    try:
        _seed(paper_session)
        assert client.get("/strategy/").status_code == 200
        assert "MonthlyMAStrategy" in strategy_loader.load_from_cache()
        portfolio_id, report_url = _submit_monthly_backtest(client)

        # A real finished backtest and its fill-bearing DB record cannot deploy
        # before this exact local monthly identity has a persisted S1-S5 report.
        initial = client.get(f"/strategy/backtest/{portfolio_id}/gate/status?format=json")
        assert initial.status_code == 200
        assert initial.json()["badge"] == "UNVERIFIED", repr(initial.json())
        blocked = client.post(
            f"/strategy/backtest/{portfolio_id}/deploy/paper",
            data={"paper_principal": "1000000"},
            follow_redirects=True,
        )
        assert "转入仿真失败" in blocked.text
        assert _paper_count_for(portfolio_id) == 0
        assert _paper_account_count() == before_accounts

        first = client.post(
            f"/strategy/backtest/{portfolio_id}/gate/check",
            headers={"HX-Request": "true"},
        )
        assert first.status_code == 200
        second = client.post(
            f"/strategy/backtest/{portfolio_id}/gate/check",
            headers={"HX-Request": "true"},
        )
        assert second.status_code == 200
        gate = _wait_gate_job(client, portfolio_id)
        assert gate["job"]["status"] == "completed"
        assert gate["job"]["result_status"] == "PASS"
        assert gate["badge"] == "PASS"
        assert gate["paper_eligible"] is True
        assert _paper_count_for(portfolio_id) == 0
        assert _paper_account_count() == before_accounts

        report = load_report(
            "MonthlyMAStrategy",
            preset_id=None,
            start=START.isoformat(),
            end=END.isoformat(),
        )
        assert report is not None
        assert str(report.get("data_hash") or "").startswith("local-monthly:")
        checks = {item["check_id"]: item for item in report["checks"]}
        assert {item["status"] for item in checks.values()} == {"PASS"}
        assert checks["S2.smoke"]["details"]["trades"] > 0
        assert checks["S3.future"]["details"]["cutoffs"] > 0

        report_page = client.get(report_url)
        assert report_page.status_code == 200
        assert "PASS · 通过" in report_page.text

        # Change the persisted execution config before the first deploy.
        config_tamper = client.post(
            f"/strategy/backtest/{portfolio_id}/deploy/paper",
            data={
                "paper_principal": "1000000",
                "custom_commission": "0.002",
            },
            follow_redirects=True,
        )
        assert "转入仿真失败" in config_tamper.text
        assert "配置" in config_tamper.text
        assert _paper_count_for(portfolio_id) == 0
        assert _paper_account_count() == before_accounts
        assert strategy_runtime_manager.get_active_backtest_deployment(
            portfolio_id, "paper"
        ) is None

        # A changed closed-month input is stale too; it cannot pass by hitting
        # an existing deployment's idempotency shortcut.
        month_partition, original_month = _tamper_monthly_market(paper_session.market_home)
        market_tamper = client.post(
            f"/strategy/backtest/{portfolio_id}/deploy/paper",
            data={"paper_principal": "1000000"},
            follow_redirects=True,
        )
        assert "转入仿真失败" in market_tamper.text
        assert "本地行情内容已变化" in market_tamper.text
        assert _paper_count_for(portfolio_id) == 0
        assert _paper_account_count() == before_accounts
        assert strategy_runtime_manager.get_active_backtest_deployment(
            portfolio_id, "paper"
        ) is None
        original_month.write_parquet(month_partition)

        # Only the restored, current PASS can create the first isolated paper
        # account. No earlier call created a runtime/account.
        assert strategy_runtime_manager.get_active_backtest_deployment(
            portfolio_id, "paper"
        ) is None
        deployed = client.post(
            f"/strategy/backtest/{portfolio_id}/deploy/paper",
            data={"paper_principal": "1000000"},
            follow_redirects=True,
        )
        assert deployed.status_code == 200
        assert "已转入仿真" in deployed.text
        assert _paper_count_for(portfolio_id) == 1
        assert _paper_account_count() == before_accounts + 1

        paper_runtime = strategy_runtime_manager.get_active_backtest_deployment(
            portfolio_id, "paper"
        )
        assert paper_runtime is not None
        assert paper_runtime.interval == "1M"
        assert paper_runtime.symbols == [MONTHLY_ASSET]
        assert paper_runtime.config["fill_mode"] == "next_open"
        execution = resolve_execution(
            paper_runtime.config, strategy_loader.load_from_cache()["MonthlyMAStrategy"]
        )
        assert execution.mode == "next_open"
        assert execution.variant == "next_open"
        assert execution.queued is True
        assert execution.explicit is True

        _assert_monthly_open_fills(portfolio_id, paper_session.market_home)
        _assert_monthly_intent_ledger(store, portfolio_id, paper_session.market_home)
    finally:
        if paper_runtime is not None:
            strategy_runtime_manager.stop_strategy_runtime(paper_runtime.runtime_id)
            if paper_runtime.thread is not None:
                paper_runtime.thread.join(timeout=10)
        _restore_monthly_intents(previous_stores)
        reset_gate_jobs()
