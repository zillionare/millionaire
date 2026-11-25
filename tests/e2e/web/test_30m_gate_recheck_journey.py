"""A real local 30m backtest -> gate recheck -> first paper deployment journey."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import polars as pl
import pytest

from quantide.cli import main as cli_main
from quantide.data.sqlite import db
from quantide.service.backtest_options import resolve_execution
from quantide.service.discovery import strategy_loader
from quantide.service.strategy_gate_jobs import reset_gate_jobs
from quantide.service.strategy_reports import load_report
from quantide.service.strategy_runtime import strategy_runtime_manager
from tests.e2e.support.minute_seed import minute_bars_from_daily, seed_minute30
from tests.e2e.web.test_daily_gate_recheck_journey import (
    _paper_account_count,
    _paper_count_for,
    _wait_backtest_finished,
    _wait_gate_job_done,
)

START = dt.date(2024, 1, 2)
END = dt.date(2024, 1, 10)
SESSIONS = tuple(dt.date(2024, 1, day) for day in (2, 3, 4, 5, 8, 9, 10))
ASSET = "000001.SZ"
MINUTE_PART = Path(
    "data/bars/minute30/partition_key_year=2024/partition_key_month=01/part-0.parquet"
)


def _install_rule_30m_template(session, capsys) -> str:
    """Install a generated rule through the public CLI into the isolated profile."""
    strategy_dir = session.app_config_dir / "strategies"
    result = cli_main(
        [
            "strategy",
            "init",
            "journey_rule_30m",
            "--template",
            "rule_30m",
            "--dir",
            str(strategy_dir),
            "--json",
        ]
    )
    assert result == 0
    assert (strategy_dir / "journey_rule_30m.py").is_file()
    capsys.readouterr()

    strategy_loader.set_scan_directory(str(strategy_dir))
    strategies = strategy_loader.scan_and_cache()
    name = "JourneyRule30m"
    assert name in strategies
    return name


def _seed_30m_market(market_home: Path) -> None:
    daily = pl.read_parquet(Path(__file__).parents[2] / "assets" / "2024_bars.parquet")
    bars = minute_bars_from_daily(daily, assets=[ASSET], sessions=SESSIONS)
    seed_minute30(market_home, bars)


def _submit_30m_backtest(client, strategy_name: str) -> tuple[str, str]:
    detail = client.get(f"/strategy/{strategy_name}")
    assert detail.status_code == 200
    submit = client.post(
        f"/strategy/{strategy_name}/backtest/run",
        data={
            "start_date": START.isoformat(),
            "end_date": END.isoformat(),
            "interval": "30m",
            "initial_cash": "1000000",
            "param_symbols": ASSET,
            "param_fast": "4",
            "param_slow": "12",
            "param_volume_ratio": "1.2",
            "param_invest": "100000",
            "param_fill_mode": "next_open",
            "param_slippage": "0.001",
        },
        follow_redirects=False,
    )
    assert submit.status_code == 200
    redirect_url = submit.headers.get("HX-Redirect", "")
    assert redirect_url.startswith("/strategy/backtest/")
    portfolio_id = redirect_url.rsplit("/", 1)[-1]
    _wait_backtest_finished(portfolio_id)
    assert db.trades_all(portfolio_id).height > 0
    assert strategy_runtime_manager.get_backtest_run_or_resolve(portfolio_id).interval == "30m"
    persisted = db.query(
        "SELECT portfolio_id FROM portfolios WHERE portfolio_id = ?", [portfolio_id]
    )
    assert persisted is not None and len(list(persisted)) == 1
    return portfolio_id, redirect_url


def _edit_minute_close(market_home: Path, delta: float) -> None:
    path = market_home / MINUTE_PART
    frame = pl.read_parquet(path)
    edited = frame.with_columns(
        pl.when(
            (pl.col("asset") == ASSET)
            & (pl.col("date") == dt.datetime(2024, 1, 5, 14, 0))
        )
        .then(pl.col("close") + delta)
        .otherwise(pl.col("close"))
        .alias("close")
    )
    assert edited["close"].sum() != frame["close"].sum()
    edited.write_parquet(path)


@pytest.mark.e2e
@pytest.mark.e2e_paper
def test_real_30m_backtest_recheck_and_first_paper_deployment(paper_session, capsys) -> None:
    """Use the generated rule, real DB backtest, async HTTP recheck and deploy POST."""
    reset_gate_jobs()
    client = paper_session.client
    paper_accounts_before = _paper_account_count()
    assert paper_accounts_before == 0
    try:
        strategy_name = _install_rule_30m_template(paper_session, capsys)
        _seed_30m_market(paper_session.market_home)

        portfolio_id, report_url = _submit_30m_backtest(client, strategy_name)
        assert _paper_count_for(portfolio_id) == 0
        assert _paper_account_count() == paper_accounts_before

        # A genuine finished DB backtest is not deployable before its own recheck.
        unverified = client.get(f"/strategy/backtest/{portfolio_id}/gate/status?format=json")
        assert unverified.status_code == 200
        assert unverified.json()["badge"] == "UNVERIFIED"
        blocked_before_check = client.post(
            f"/strategy/backtest/{portfolio_id}/deploy/paper",
            data={"paper_principal": "1000000"},
            follow_redirects=True,
        )
        assert "转入仿真失败" in blocked_before_check.text
        assert _paper_count_for(portfolio_id) == 0
        assert _paper_account_count() == paper_accounts_before

        # Exercise the Web single-flight endpoint and let the real local replay
        # persist S1-S5 for the DB-created backtest's exact saved config.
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
        gate = _wait_gate_job_done(client, portfolio_id)
        assert gate["job"]["status"] == "completed"
        assert gate["job"]["result_status"] == "PASS"
        assert gate["badge"] == "PASS"
        assert gate["paper_eligible"] is True
        report = load_report(
            strategy_name,
            preset_id=None,
            start=START.isoformat(),
            end=END.isoformat(),
        )
        assert report is not None
        assert str(report.get("data_hash") or "").startswith("local-30m:")
        checks = {item["check_id"]: item for item in report["checks"]}
        assert {item["status"] for item in checks.values()} == {"PASS"}
        assert checks["S2.smoke"]["details"]["trades"] > 0
        assert checks["S3.future"]["details"]["cutoffs"] > 0
        assert _paper_count_for(portfolio_id) == 0
        assert _paper_account_count() == paper_accounts_before

        report_page = client.get(report_url)
        assert report_page.status_code == 200
        assert "PASS · 通过" in report_page.text

        # Changed execution config must be refused before the first deployment.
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
        assert _paper_account_count() == paper_accounts_before
        assert strategy_runtime_manager.get_active_backtest_deployment(
            portfolio_id, "paper"
        ) is None

        # A changed closed slot invalidates that PASS; restore the isolated file
        # only after proving the first deployment still has no side effects.
        minute_path = paper_session.market_home / MINUTE_PART
        original_minute = pl.read_parquet(minute_path)
        _edit_minute_close(paper_session.market_home, 0.05)
        market_tamper = client.post(
            f"/strategy/backtest/{portfolio_id}/deploy/paper",
            data={"paper_principal": "1000000"},
            follow_redirects=True,
        )
        assert "转入仿真失败" in market_tamper.text
        assert "本地行情内容已变化" in market_tamper.text
        assert _paper_count_for(portfolio_id) == 0
        assert _paper_account_count() == paper_accounts_before
        assert strategy_runtime_manager.get_active_backtest_deployment(
            portfolio_id, "paper"
        ) is None
        original_minute.write_parquet(minute_path)

        # The untouched, current PASS now allows the first real Dev Stub paper
        # account; no prior deployment can satisfy the idempotency shortcut.
        assert strategy_runtime_manager.get_active_backtest_deployment(
            portfolio_id, "paper"
        ) is None
        promoted = client.post(
            f"/strategy/backtest/{portfolio_id}/deploy/paper",
            data={"paper_principal": "1000000"},
            follow_redirects=True,
        )
        assert promoted.status_code == 200
        assert "已转入仿真" in promoted.text
        assert _paper_count_for(portfolio_id) == 1
        assert _paper_account_count() == paper_accounts_before + 1

        runtime = strategy_runtime_manager.get_active_backtest_deployment(
            portfolio_id, "paper"
        )
        assert runtime is not None
        assert runtime.interval == "30m"
        assert runtime.config["fill_mode"] == "next_open"
        plan = resolve_execution(runtime.config, strategy_loader.load_from_cache()[strategy_name])
        assert plan.mode == "next_open"
        assert plan.variant == "next_open"
        assert plan.queued is True
        assert plan.explicit is True
    finally:
        reset_gate_jobs()
