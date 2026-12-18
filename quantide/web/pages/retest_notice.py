"""Read-only upgrade notices tied to a specific historical backtest."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fasthtml.common import A, Button, Div, P
from loguru import logger

from quantide.service.strategy_runtime import strategy_runtime_manager


def _reason(portfolio_id: str) -> str:
    from quantide.service.backtest_identity import retest_reason

    try:
        return retest_reason(portfolio_id)
    except Exception as exc:
        logger.warning("无法比较回测版本 {}: {}", portfolio_id, exc)
        return "无法核对回测版本，请检查策略和因子是否可用。"


def report_retest_notice(portfolio_id: str) -> Any:
    """Keep the original report readable; only an explicit action opens a fresh run."""
    from quantide.web.pages.strategy_backtest_views import rerun_url

    reason = _reason(portfolio_id)
    if not reason:
        return None
    run = strategy_runtime_manager.get_backtest_run_or_resolve(portfolio_id)
    return Div(
        P(reason, cls="text-sm"),
        Button(
            "重新回测",
            type="button",
            hx_get=rerun_url(run.strategy_name, portfolio_id),
            hx_target="#modal-container",
            cls="q-btn q-btn--sm q-btn--ghost",
        )
        if run and run.status == "finished"
        else None,
        cls="flex flex-wrap items-center gap-2 mb-3",
    )


def paper_retest_notices(account_id: str) -> Any:
    """Use the deployed run, never the newest report for a strategy with the same name."""
    notices = []
    for name, source in strategy_runtime_manager.paper_backtest_sources(account_id):
        reason = _reason(source)
        if reason:
            notices.append(
                Div(
                    P(f"{name} 的原回测：{reason} 不改变当前仿真状态。", cls="text-sm"),
                    A(
                        "查看原回测",
                        href=f"/strategy/backtest/{quote(source, safe='')}",
                        cls="q-btn q-btn--sm q-btn--ghost",
                    ),
                    cls="flex flex-wrap items-center gap-2 mb-3",
                )
            )
    return Div(*notices) if notices else None
