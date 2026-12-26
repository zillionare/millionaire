"""End-to-end checks for the explicit local development doubles.

Formerly this file drove the ``QUANTIDE_ENABLE_DEV_STUBS`` switch.  That switch
is retired from production; the same journey is now exercised with the explicit
``running_dev_doubles`` helper (gateway stub + fixture-backed Tushare), so the
valuable login / gateway / market / CE-gate assertions are preserved without a
hidden environment toggle.
"""

from __future__ import annotations

import threading

import pytest

from quantide.core.runtime.gateway_broker import GatewayBrokerAdapter
from quantide.core.runtime.gateway_client import GatewayClient
from quantide.data.fetchers.registry import get_data_fetcher
from quantide.service.strategy_gate import run_backtest_check
from quantide.service.strategy_runtime import strategy_runtime_manager
from quantide.web.middleware_feature import get_feature_status
from tests.e2e.support.dev_doubles import running_dev_doubles
from tests.e2e.support.system_settings_session import system_settings_e2e_session
from tests.e2e.support.user_strategy import register_user_dual_ma


@pytest.mark.e2e
def test_explicit_dev_doubles_back_gateway_and_tushare(monkeypatch) -> None:
    portfolio_id = "dev-doubles-demo-pf"
    try:
        with running_dev_doubles() as gateway:
            with system_settings_e2e_session() as session:
                response = session.client.get("/strategy/live", follow_redirects=False)
                assert response.status_code == 503
                assert "CE edition 暂不支持实盘交易" in response.text

                response = session.client.get("/papertrade", follow_redirects=False)
                assert response.status_code == 303
                assert response.headers["location"] == "/trade/paper/"

                response = session.client.get("/trade/live/", follow_redirects=False)
                assert response.status_code == 503

                strategy_runtime_manager.create_backtest_runtime(
                    portfolio_id=portfolio_id,
                    strategy_name=register_user_dual_ma(monkeypatch),
                    config={"invest": 100000, "fill_mode": "next_open"},
                    interval="1d",
                    start_date="2024-01-01",
                    end_date="2024-12-31",
                    initial_cash=200000,
                )
                strategy_runtime_manager.complete_backtest_runtime(portfolio_id)

                try:
                    strategy_page_response = session.client.get(
                        "/strategy/", follow_redirects=True
                    )
                    assert strategy_page_response.status_code == 200
                    assert "策略列表" in strategy_page_response.text
                    assert "回测报告列表" in strategy_page_response.text

                    paper_modal = session.client.get(
                        f"/strategy/backtest/{portfolio_id}/deploy/paper/modal"
                    )
                    assert paper_modal.status_code == 200
                    assert "确认转入仿真" in paper_modal.text
                    assert (
                        f'hx-post="/strategy/backtest/{portfolio_id}/deploy/paper"'
                        in paper_modal.text
                    )

                    # AC-5318: a user implementation needs its own wind tunnel PASS.
                    blocked = session.client.post(
                        f"/strategy/backtest/{portfolio_id}/deploy/paper",
                        data={"paper_principal": "200000"},
                        follow_redirects=True,
                    )
                    assert blocked.status_code == 200
                    assert "已转入仿真" not in blocked.text
                    assert "转入仿真失败" in blocked.text

                    report = run_backtest_check(portfolio_id)
                    assert report.status.value == "PASS", report.first_difference

                    paper_response = session.client.post(
                        f"/strategy/backtest/{portfolio_id}/deploy/paper",
                        data={"paper_principal": "200000"},
                        follow_redirects=True,
                    )
                    assert paper_response.status_code == 200
                    assert "已转入仿真" in paper_response.text

                    live_modal = session.client.get(
                        f"/strategy/backtest/{portfolio_id}/deploy/live/modal"
                    )
                    assert live_modal.status_code == 503
                    assert "CE edition 暂不支持实盘交易" in live_modal.text

                    live_response = session.client.post(
                        f"/strategy/backtest/{portfolio_id}/deploy/live",
                        data={"live_account_id": "gateway:default"},
                        follow_redirects=True,
                    )
                    assert live_response.status_code == 503
                    assert "CE edition 暂不支持实盘交易" in live_response.text
                finally:
                    _drop_runtime(portfolio_id)

                features = get_feature_status()
                assert features["backtest"]["available"] is True
                assert features["simulation"]["available"] is True
                assert features["live_trading"]["available"] is False

                adapter = GatewayBrokerAdapter(
                    GatewayClient(
                        gateway.base_url,
                        username="stub-user",
                        password="stub-password",
                        timeout=2,
                    )
                )
                asset = adapter.query_assets()
                assert asset is not None
                assert asset.total == pytest.approx(100000.0)

                stock_list = get_data_fetcher("tushare").fetch_stock_list()
                assert stock_list is not None
                assert len(stock_list) > 5000
    finally:
        _clear_runtimes()


def _stop_workers(workers: list[object]) -> None:
    for runtime in workers:
        stop_event = getattr(runtime, "stop_event", None)
        if stop_event is not None:
            stop_event.set()
    current = threading.current_thread()
    for runtime in workers:
        thread = getattr(runtime, "thread", None)
        if thread is not None and thread is not current:
            thread.join(timeout=5.0)


def _drop_runtime(portfolio_id: str) -> None:
    """Remove one demo runtime and any paper runtime it produced."""
    with strategy_runtime_manager._lock:
        matching = [
            runtime
            for runtime in strategy_runtime_manager._strategy_runtimes.values()
            if runtime.source_backtest_portfolio_id == portfolio_id
        ]
        paper_portfolio_ids = [
            runtime.portfolio_id for runtime in matching if runtime.mode == "paper"
        ]
    _stop_workers(matching)
    with strategy_runtime_manager._lock:
        for runtime in matching:
            strategy_runtime_manager._strategy_runtimes.pop(runtime.runtime_id, None)
        strategy_runtime_manager._backtest_history.pop(portfolio_id, None)
        strategy_runtime_manager._backtest_runtimes.pop(portfolio_id, None)
    for paper_portfolio_id in paper_portfolio_ids:
        try:
            from quantide.data.sqlite import db

            db.delete_portfolio_cascade(paper_portfolio_id)
        except Exception:
            pass


def _clear_runtimes() -> None:
    """Clear all runtime-manager state touched by this journey."""
    with strategy_runtime_manager._lock:
        workers = list(strategy_runtime_manager._strategy_runtimes.values())
    _stop_workers(workers)
    with strategy_runtime_manager._lock:
        strategy_runtime_manager._shutting_down = False
        strategy_runtime_manager._strategy_runtimes.clear()
        strategy_runtime_manager._account_runtimes.clear()
        strategy_runtime_manager._backtest_runtimes.clear()
        strategy_runtime_manager._backtest_history.clear()
        strategy_runtime_manager._runtime_specs.clear()
        strategy_runtime_manager._blocked_accounts.clear()
        strategy_runtime_manager._blocked_strategies.clear()
        strategy_runtime_manager._risk_events.clear()
        strategy_runtime_manager._runtime = None
        strategy_runtime_manager._registry = None
        strategy_runtime_manager._adapters = None
        strategy_runtime_manager._market_data = None
        strategy_runtime_manager._gateway_broker = None
