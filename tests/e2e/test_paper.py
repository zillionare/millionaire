"""L1 paper UI journeys backed by dev stubs."""

from __future__ import annotations

import pytest

from quantide.service.strategy_runtime import strategy_runtime_manager
from tests.e2e.pages import StrategyPage, SystemPage, TradePage


@pytest.mark.e2e
@pytest.mark.e2e_paper
def test_paper_journey_covers_accounts_trade_history_and_data_pages(paper_session):
    """AC-FR0390-01 AC-FR0400-01 AC-FR0310-01 AC-FR0320-01 AC-FR0330-01: paper 主路径可打开账户、委托成交与系统数据页."""
    trade_page = TradePage(paper_session.client).open_main()
    assert trade_page.status_code == 200
    trade_page.require("暂无交易账号", "创建仿真账号")

    accounts_page = SystemPage(paper_session.client).open_accounts()
    assert accounts_page.status_code == 200
    accounts_page.require("账户")

    order_history_page = TradePage(paper_session.client).open_history_orders()
    assert order_history_page.status_code == 200
    order_history_page.require("历史委托")

    trade_history_page = TradePage(paper_session.client).open_history_trades()
    assert trade_history_page.status_code == 200
    trade_history_page.require("历史成交")

    jobs_page = SystemPage(paper_session.client).open_jobs()
    assert jobs_page.status_code == 200
    jobs_page.require("同步")

    market_page = SystemPage(paper_session.client).open_market()
    assert market_page.status_code == 200
    market_page.require("行情数据")

    stocks_page = SystemPage(paper_session.client).open_stocks()
    assert stocks_page.status_code == 200
    stocks_page.require("股票")


@pytest.mark.e2e
@pytest.mark.e2e_paper
def test_paper_journey_promotes_backtest_and_blocks_live_mode_in_ce(paper_session):
    """回测报告可转入仿真；CE 仍阻止实盘部署和实盘页面。

    AC-5318：没有当前本地行情 PASS 时，转入仿真被拒；运行同一标的、参数和
    区间的本地重检并拿到 PASS 后，正常入口才放行。
    """
    import datetime as dt

    from quantide.service.strategy_gate import run_backtest_check

    portfolio_id = "shield-paper-promote"
    start, end = dt.date(2024, 1, 1), dt.date(2024, 12, 31)
    strategy_runtime_manager.create_backtest_runtime(
        portfolio_id=portfolio_id,
        strategy_name="DualMAStrategy",
        config={"invest": 100000, "fill_mode": "next_open"},
        interval="1d",
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        initial_cash=200000,
    )
    strategy_runtime_manager.complete_backtest_runtime(portfolio_id)

    strategy_page = StrategyPage(paper_session.client).open()
    strategy_page.require("回测报告列表")

    paper_modal = paper_session.client.get(
        f"/strategy/backtest/{portfolio_id}/deploy/paper/modal",
        follow_redirects=True,
    )
    assert paper_modal.status_code == 200
    assert "确认转入仿真" in paper_modal.text

    blocked = paper_session.client.post(
        f"/strategy/backtest/{portfolio_id}/deploy/paper",
        data={"paper_principal": "200000"},
        follow_redirects=True,
    )
    assert blocked.status_code == 200
    assert "已转入仿真" not in blocked.text
    assert "转入仿真失败" in blocked.text
    assert "PASS" in blocked.text

    report = run_backtest_check(portfolio_id)
    assert report.status.value == "PASS", report.first_difference

    paper_response = paper_session.client.post(
        f"/strategy/backtest/{portfolio_id}/deploy/paper",
        data={"paper_principal": "200000"},
        follow_redirects=True,
    )
    assert paper_response.status_code == 200
    assert "已转入仿真" in paper_response.text

    live_modal = paper_session.client.get(
        f"/strategy/backtest/{portfolio_id}/deploy/live/modal",
        follow_redirects=True,
    )
    assert live_modal.status_code == 503
    assert "CE edition 暂不支持实盘交易" in live_modal.text

    live_response = paper_session.client.post(
        f"/strategy/backtest/{portfolio_id}/deploy/live",
        data={"live_account_id": "gateway:default"},
        follow_redirects=True,
    )
    assert live_response.status_code == 503
    assert "CE edition 暂不支持实盘交易" in live_response.text

    assert TradePage(paper_session.client).open_live().status_code == 503
