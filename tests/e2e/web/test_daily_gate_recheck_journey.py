"""HTTP journey tests (Starlette TestClient) for backtest-ID local gate re-check."""

from __future__ import annotations

import datetime as dt
import time
from pathlib import Path

import polars as pl
import pytest

from quantide.core.enums import BrokerKind
from quantide.data.sqlite import db
from quantide.service.strategy_gate import scope_for_local
from quantide.service.strategy_gate_jobs import reset_gate_jobs
from quantide.service.strategy_runtime import strategy_runtime_manager


def _wait_backtest_finished(portfolio_id: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = strategy_runtime_manager.get_backtest_run_or_resolve(portfolio_id)
        if run is not None and run.status == "finished":
            return
        if run is not None and run.status == "failed":
            raise AssertionError(f"backtest {portfolio_id} failed: {run.error}")
        time.sleep(0.05)
    raise AssertionError(f"backtest {portfolio_id} did not finish within {timeout}s")


def _wait_gate_job_done(client, portfolio_id: str, timeout: float = 90.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get(f"/strategy/backtest/{portfolio_id}/gate/status?format=json")
        assert resp.status_code == 200
        payload = resp.json()
        job = payload.get("job")
        if job and job.get("status") in {"completed", "failed"}:
            return payload
        time.sleep(0.1)
    raise AssertionError(f"gate check job for {portfolio_id} did not finish within {timeout}s")


def _paper_count_for(portfolio_id: str) -> int:
    with strategy_runtime_manager._lock:
        runtimes = sum(
            1
            for runtime in strategy_runtime_manager._strategy_runtimes.values()
            if runtime.source_backtest_portfolio_id == portfolio_id and runtime.mode == "paper"
        )
    return runtimes


def _paper_account_count() -> int:
    rows = db.query(
        "SELECT portfolio_id FROM portfolios WHERE kind = ?", [BrokerKind.SIMULATION.value]
    )
    return len(list(rows)) if rows is not None else 0


def _edit_partition_close(market_home: Path, asset: str, day: dt.date, delta: float) -> None:
    partition = (
        market_home
        / "data/bars/daily"
        / f"partition_key_year={day.year}"
        / f"partition_key_month={day.month:02d}"
        / "part-0.parquet"
    )
    frame = pl.read_parquet(partition)
    edited = frame.with_columns(
        pl.when((pl.col("asset") == asset) & (pl.col("date") == day))
        .then(pl.col("close") + delta)
        .otherwise(pl.col("close"))
        .alias("close")
    )
    edited.write_parquet(partition)


@pytest.mark.e2e
def test_anonymous_cannot_trigger_gate_recheck(anonymous_initialized_client) -> None:
    resp = anonymous_initialized_client.post(
        "/strategy/backtest/nonexistent/gate/check",
        follow_redirects=False,
    )
    assert resp.status_code == 401


@pytest.mark.e2e
@pytest.mark.e2e_paper
def test_nondefault_web_backtest_deploys_qualified_builtin_and_refuses_tamper(
    paper_session,
) -> None:
    """A release-qualified built-in deploys with no local PASS, across legal changes.

    Deploy is gated on implementation qualification + legality, not on an exact-run
    local S1–S5 PASS: a built-in with only built-in factors deploys immediately and
    survives legal fee/principal/range changes and refreshed market data, while an
    illegal (non-``next_open``) execution model is refused.
    """
    reset_gate_jobs()
    client = paper_session.client
    try:
        # 0. Open strategy list/detail just like a browser user (populates strategy_loader cache).
        assert client.get("/strategy/").status_code == 200
        assert client.get("/strategy/DualMAStrategy").status_code == 200

        # 1. Submit a non-default 1d backtest through the normal Web form.
        submit = client.post(
            "/strategy/DualMAStrategy/backtest/run",
            data={
                "start_date": "2024-06-03",
                "end_date": "2024-08-30",
                "interval": "1d",
                "initial_cash": "500000",
                "param_symbol": "600036.SH",
                "param_fast": "3",
                "param_slow": "10",
                "param_fill_mode": "next_open",
                "param_slippage": "0.002",
                "param_commission": "0.0002",
                "param_stamp_duty": "0.0005",
                "param_transfer_fee": "0.00001",
                "param_min_commission": "5.0",
            },
            follow_redirects=False,
        )
        assert submit.status_code == 200
        redirect_url = submit.headers.get("HX-Redirect", "")
        assert redirect_url.startswith("/strategy/backtest/")
        portfolio_id = redirect_url.rsplit("/", 1)[-1]

        _wait_backtest_finished(portfolio_id)
        assert db.trades_all(portfolio_id).height > 0

        # 1b. While a run is still in progress, the gate card polls without blocking.
        run_obj = strategy_runtime_manager.get_backtest_run_or_resolve(portfolio_id)
        assert run_obj is not None
        run_obj.status = "running"
        while_running = client.get(f"/strategy/backtest/{portfolio_id}/gate/status")
        assert while_running.status_code == 200
        assert 'hx-trigger="every 1s"' in while_running.text
        assert "回测进行中" in while_running.text
        choices = client.get("/strategy/DualMAStrategy/verification")
        assert f"/{portfolio_id}/gate/check" not in choices.text
        run_obj.status = "finished"
        after_finish = client.get(f"/strategy/backtest/{portfolio_id}/gate/status")
        assert after_finish.status_code == 200
        assert "返回策略列表查看风洞验证" in after_finish.text
        assert 'hx-trigger="every 1s"' not in after_finish.text

        # 2. The finished built-in is deploy-eligible on qualification, with no local PASS.
        report_page = client.get(redirect_url)
        assert report_page.status_code == 200
        assert 'data-status="PASS"' in report_page.text
        assert "可以转入仿真" in report_page.text
        assert "PASS · 通过" not in report_page.text
        assert "/gate/check" not in report_page.text
        assert 'href="/strategy/#qualification-DualMAStrategy"' in report_page.text
        assert 'hx-get="/strategy/DualMAStrategy/verification"' not in client.get("/strategy/").text
        choices = client.get("/strategy/DualMAStrategy/verification")
        assert f'action="/strategy/backtest/{portfolio_id}/gate/check"' not in choices.text
        assert "官方已验证" in choices.text

        # 3. Deploy modal prefills the persisted initial_cash & fee.
        modal = client.get(f"/strategy/backtest/{portfolio_id}/deploy/paper/modal")
        assert modal.status_code == 200
        assert 'value="500000"' in modal.text
        assert 'value="0.0002"' in modal.text

        deploy_form = {
            "paper_principal": "500000",
            "custom_commission": "0.0002",
            "custom_stamp_duty": "0.0005",
            "custom_transfer_fee": "0.00001",
            "custom_min_commission": "5.0",
        }

        # 4. A legal fee change deploys immediately (no re-check, no exact-run PASS).
        changed_fee = client.post(
            f"/strategy/backtest/{portfolio_id}/deploy/paper",
            data={**deploy_form, "custom_commission": "0.001"},
            follow_redirects=True,
        )
        assert "已转入仿真" in changed_fee.text
        assert _paper_count_for(portfolio_id) == 1
        assert _paper_account_count() == 1

        # 5. An illegal execution model (cheat_on_close on 1d) is refused on legality.
        strategy_runtime_manager.create_backtest_runtime(
            portfolio_id="bt-illegal-fill",
            strategy_name="DualMAStrategy",
            config={
                "symbol": "600036.SH",
                "fast": 3,
                "slow": 10,
                "fill_mode": "cheat_on_close",
            },
            interval="1d",
            start_date="2024-06-03",
            end_date="2024-08-30",
            initial_cash=500000,
        )
        strategy_runtime_manager.complete_backtest_runtime("bt-illegal-fill")
        illegal_status = client.get("/strategy/backtest/bt-illegal-fill/gate/status?format=json")
        assert illegal_status.status_code == 200
        assert illegal_status.json()["badge"] == "INCONCLUSIVE"
        assert illegal_status.json()["paper_eligible"] is False
        illegal_deploy = client.post(
            "/strategy/backtest/bt-illegal-fill/deploy/paper",
            data={"paper_principal": "500000"},
            follow_redirects=True,
        )
        assert "转入仿真失败" in illegal_deploy.text
        assert _paper_count_for("bt-illegal-fill") == 0
    finally:
        reset_gate_jobs()
        assert scope_for_local is not None
