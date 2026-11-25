"""HTTP journey tests (Starlette TestClient) for backtest-ID local gate re-check."""

from __future__ import annotations

import datetime as dt
import time
from pathlib import Path

import polars as pl
import pytest

from quantide.core.enums import BrokerKind
from quantide.data.datasets.wind_tunnel import Status
from quantide.data.sqlite import db
from quantide.service.strategy_gate import scope_for_local
from quantide.service.strategy_gate_jobs import reset_gate_jobs
from quantide.service.strategy_reports import record_report
from quantide.service.strategy_runtime import strategy_runtime_manager
from quantide.service.strategy_wind_tunnel import (
    StrategyCheck,
    StrategyWindTunnelReport,
    TunnelInputs,
    TunnelScope,
    declaration_from_class,
    evaluate_strategy,
)
from quantide.strategies.example.dual_ma import DualMAStrategy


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
    rows = db.query("SELECT portfolio_id FROM portfolios WHERE kind = ?", [BrokerKind.SIMULATION.value])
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
def test_nondefault_web_backtest_recheck_tamper_and_promote_journey(paper_session) -> None:
    """HTTP journey (TestClient): Web backtest -> block -> real S1-S5 recheck -> tamper -> promote."""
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

        # 1b. While a run is still in progress, the gate card polls without blocking and enables on finish.
        run_obj = strategy_runtime_manager.get_backtest_run_or_resolve(portfolio_id)
        assert run_obj is not None
        run_obj.status = "running"
        while_running = client.get(f"/strategy/backtest/{portfolio_id}/gate/status")
        assert while_running.status_code == 200
        assert 'hx-trigger="every 1s"' in while_running.text
        assert "回测完成后可重检" in while_running.text
        run_obj.status = "finished"
        after_finish = client.get(f"/strategy/backtest/{portfolio_id}/gate/status")
        assert after_finish.status_code == 200
        assert "在本地行情上重检" in after_finish.text
        assert 'hx-trigger="every 1s"' not in after_finish.text

        # 2. Report page renders UNVERIFIED and the re-check button.
        report_page = client.get(redirect_url)
        assert report_page.status_code == 200
        assert "UNVERIFIED" in report_page.text
        assert f'action="/strategy/backtest/{portfolio_id}/gate/check"' in report_page.text

        # 3. Deploy modal prefills the persisted initial_cash & fee, and POST is blocked.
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
        blocked = client.post(
            f"/strategy/backtest/{portfolio_id}/deploy/paper",
            data=deploy_form,
            follow_redirects=True,
        )
        assert blocked.status_code == 200
        assert "转入仿真失败" in blocked.text
        assert "已转入仿真" not in blocked.text
        assert _paper_count_for(portfolio_id) == 0
        assert _paper_account_count() == 0

        # 4. Offline sample PASS never clears the gate for this run.
        sample_report = evaluate_strategy(
            declaration=declaration_from_class(DualMAStrategy),
            inputs=TunnelInputs(),
            scope=TunnelScope(
                start=dt.date(2024, 6, 3),
                end=dt.date(2024, 8, 30),
                data_hash="sample:fixture",
            ),
        )
        record_report(
            StrategyWindTunnelReport(
                run_id=sample_report.run_id,
                strategy_id="DualMAStrategy",
                preset_id=None,
                start="2024-06-03",
                end="2024-08-30",
                fingerprint=sample_report.fingerprint,
                status=Status.PASS,
                checks=(StrategyCheck("S2.smoke", True, Status.PASS),),
                first_difference=None,
                generated_at=sample_report.generated_at,
                data_hash="sample:fixture",
            )
        )
        blocked_sample = client.post(
            f"/strategy/backtest/{portfolio_id}/deploy/paper",
            data=deploy_form,
            follow_redirects=True,
        )
        assert "转入仿真失败" in blocked_sample.text
        assert _paper_count_for(portfolio_id) == 0

        # 5. Trigger real S1-S5 re-check via the new Web endpoint (single-flight; ignores body).
        first_trigger = client.post(
            f"/strategy/backtest/{portfolio_id}/gate/check",
            headers={"HX-Request": "true"},
            data={"tamper_status": "PASS"},
        )
        assert first_trigger.status_code == 200
        second_trigger = client.post(
            f"/strategy/backtest/{portfolio_id}/gate/check",
            headers={"HX-Request": "true"},
        )
        assert second_trigger.status_code == 200
        assert _paper_count_for(portfolio_id) == 0

        status_payload = _wait_gate_job_done(client, portfolio_id)
        assert status_payload["job"]["status"] == "completed"
        assert status_payload["job"]["result_status"] == "PASS"
        assert status_payload["badge"] == "PASS"
        assert status_payload["paper_eligible"] is True
        assert _paper_count_for(portfolio_id) == 0

        passed_page = client.get(redirect_url)
        assert passed_page.status_code == 200
        assert "PASS · 通过" in passed_page.text
        assert "重检状态：completed" in passed_page.text

        # 6. Tampering deploy fee or principal is refused with zero account side effects.
        tampered_fee = client.post(
            f"/strategy/backtest/{portfolio_id}/deploy/paper",
            data={**deploy_form, "custom_commission": "0.001"},
            follow_redirects=True,
        )
        assert "转入仿真失败" in tampered_fee.text
        assert _paper_count_for(portfolio_id) == 0

        tampered_cash = client.post(
            f"/strategy/backtest/{portfolio_id}/deploy/paper",
            data={**deploy_form, "paper_principal": "250000"},
            follow_redirects=True,
        )
        assert "转入仿真失败" in tampered_cash.text
        assert _paper_count_for(portfolio_id) == 0

        # 7. Tampering local market data invalidates PASS until restored.
        _edit_partition_close(paper_session.market_home, "600036.SH", dt.date(2024, 7, 1), 0.1)
        tampered_market = client.post(
            f"/strategy/backtest/{portfolio_id}/deploy/paper",
            data=deploy_form,
            follow_redirects=True,
        )
        assert "转入仿真失败" in tampered_market.text
        assert "本地行情内容已变化" in tampered_market.text
        assert _paper_count_for(portfolio_id) == 0
        assert _paper_account_count() == 0

        _edit_partition_close(paper_session.market_home, "600036.SH", dt.date(2024, 7, 1), -0.1)

        # 8. Same untampered POST now promotes to paper.
        promoted = client.post(
            f"/strategy/backtest/{portfolio_id}/deploy/paper",
            data=deploy_form,
            follow_redirects=True,
        )
        assert promoted.status_code == 200
        assert "已转入仿真" in promoted.text
        assert _paper_count_for(portfolio_id) == 1
        assert _paper_account_count() == 1

        # 9. Non-1d interval stays INCONCLUSIVE and cannot clear the gate.
        strategy_runtime_manager.create_backtest_runtime(
            portfolio_id="bt-30m-gap",
            strategy_name="LightGBM30mStrategy",
            config={"fill_mode": "next_open"},
            interval="30m",
            start_date="2024-06-03",
            end_date="2024-08-30",
            initial_cash=500000,
        )
        strategy_runtime_manager.complete_backtest_runtime("bt-30m-gap")
        gap_status = client.get("/strategy/backtest/bt-30m-gap/gate/status?format=json")
        assert gap_status.status_code == 200
        assert gap_status.json()["badge"] == "INCONCLUSIVE"
        assert gap_status.json()["paper_eligible"] is False
        gap_deploy = client.post(
            "/strategy/backtest/bt-30m-gap/deploy/paper",
            data={"paper_principal": "500000"},
            follow_redirects=True,
        )
        assert "转入仿真失败" in gap_deploy.text
        assert _paper_count_for("bt-30m-gap") == 0
    finally:
        reset_gate_jobs()
        assert scope_for_local is not None
