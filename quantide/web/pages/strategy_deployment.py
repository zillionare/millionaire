"""Strategy deployment."""

import asyncio
from typing import Any

from fasthtml.common import *
from fasthtml.common import Div, Span
from monsterui.all import *
from starlette.requests import Request

from quantide.config.features import (
    live_trading_unavailable_message,
    supports_live_trading,
)
from quantide.core.enums import BrokerKind, FrameType
from quantide.service.background import run_blocking, start_background
from quantide.service.discovery import strategy_loader
from quantide.service.runner import BacktestRunner
from quantide.service.strategy_runtime import strategy_runtime_manager


def _get_runtime(req: Request) -> Any:
    if req is None:
        return None
    app = getattr(req, "app", None)
    state = getattr(app, "state", None)
    return getattr(state, "runtime", None)


def _get_registry(req: Request) -> Any:
    runtime = _get_runtime(req)
    if runtime is None:
        return None
    return runtime.registry


def _get_market_data(req: Request) -> Any:
    runtime = _get_runtime(req)
    if runtime is None:
        return None
    return runtime.market_data


def _get_paper_deploy_availability(req: Request) -> tuple[bool, str]:
    """返回转入仿真的可用性。"""
    runtime = _get_runtime(req)
    if runtime is None:
        return False, "运行时未初始化，无法转仿真"
    if runtime.market_data is None:
        return False, "行情源未初始化，无法转仿真"
    from quantide.service.market_data_hub import MarketDataHub
    from quantide.service.preopen import require_source

    try:
        require_source(runtime.market_data)
    except ValueError as exc:
        return False, str(exc)
    if isinstance(runtime.market_data, MarketDataHub):
        if not runtime.market_data.is_running:
            return False, "行情订阅服务未启动，无法转仿真"
    return True, ""


def _paper_feed_notice(req: Request, deployed: Any) -> str:
    """Report feed readiness separately from strategy admission, including external feeds."""
    from quantide.core.market_time import market_today
    from quantide.service.market_data_hub import MarketDataHub
    from quantide.service.paper_support import exchange_naive

    hub = _get_market_data(req)
    if not isinstance(hub, MarketDataHub):
        return ""
    symbols = list(getattr(deployed, "symbols", []) or [])
    quotes = hub.snapshot(symbols)
    specs = getattr(_get_runtime(req), "adapters", None)
    if (
        not quotes
        and specs
        and not any(s.capability == "quote_publisher" for s in specs.list_specs())
    ):
        return "；未检测到实时行情源，请配置发布者或检查外部推送"
    if not symbols or set(symbols) - set(hub.subscribed_symbols()):
        return "；行情订阅尚未覆盖策略标的，请检查订阅"
    ready = {
        s
        for s, q in quotes.items()
        if (stamp := exchange_naive(q.ts)) and stamp.date() == market_today()
    }
    return "" if ready == set(symbols) else "；已订阅，等待当日行情（休市期间无新报价）"


def _get_live_deploy_availability(req: Request) -> tuple[bool, str]:
    """返回转入实盘的可用性。"""
    if not supports_live_trading():
        return False, live_trading_unavailable_message()
    registry = _get_registry(req)
    if registry is None:
        return False, "运行时未初始化，无法转实盘"
    if registry.get(BrokerKind.QMT, "gateway") is None:
        return False, "请先配置交易网关，才能转实盘"
    return True, ""


def _get_backtest_deploy_capabilities(req: Request) -> dict[str, Any]:
    """返回回测投放按钮的可用性上下文。"""
    paper_available, paper_unavailable_reason = _get_paper_deploy_availability(req)
    live_available, live_unavailable_reason = _get_live_deploy_availability(req)
    return {
        "paper_available": paper_available,
        "paper_unavailable_reason": paper_unavailable_reason,
        "live_available": live_available,
        "live_unavailable_reason": live_unavailable_reason,
    }


def _get_live_accounts(req: Request) -> list[dict[str, Any]]:
    live_available, _ = _get_live_deploy_availability(req)
    if not live_available:
        return []
    return [{"id": "gateway:default", "name": "gateway:default"}]


def _render_deploy_result(message: str, is_error: bool = False) -> Any:
    """渲染策略投放结果提示。"""
    color = "border-red-200 text-red-700" if is_error else "border-emerald-200 text-emerald-800"
    return Div(
        Span("!" if is_error else "✓", aria_hidden="true", cls="font-semibold"),
        Span(message, cls="min-w-0 break-all"),
        role="alert" if is_error else "status",
        id="deploy-result",
        cls=f"mt-3 flex items-start gap-2 rounded-md border bg-white px-3 py-2 text-sm {color}",
        hx_swap_oob="true",
    )


def _load_backtest_run_config(portfolio_id: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """从 BacktestRun 拿 config + 策略类 default_config (无 run 时回空).

    进程重启后 _backtest_history 为空, 必须回退 _resolve_backtest_run 从持久化
    specs 恢复, 否则 deploy modal 失去 config 表 + POST 传空 config 覆盖 run.config.
    """
    run = strategy_runtime_manager.get_backtest_run_or_resolve(portfolio_id)
    if run is None:
        return {}, None
    default_config: dict[str, Any] | None = None
    try:
        strategies = strategy_loader.load_from_cache()
        cls = strategies.get(run.strategy_name)
        if cls is not None and hasattr(cls, "default_config"):
            default_config = cls.default_config()
    except Exception:
        default_config = None
    return dict(run.config or {}), default_config


def _launch_backtest_job(
    cls: Any,
    config: dict[str, Any],
    start_date: Any,
    end_date: Any,
    interval: str,
    initial_cash: float,
    portfolio_id: str,
    save_logs: bool,
    *,
    benchmark: str = "",
) -> None:
    """Run the validated backtest and persist its terminal status."""
    runner = BacktestRunner()

    def _job() -> None:
        try:
            asyncio.run(
                runner.run(
                    strategy_cls=cls,
                    config=config,
                    start_date=start_date,
                    end_date=end_date,
                    frame_type=FrameType(interval),
                    initial_cash=initial_cash,
                    portfolio_id=portfolio_id,
                    save_logs=save_logs,
                    benchmark=benchmark,
                )
            )
            strategy_runtime_manager.complete_backtest_runtime(portfolio_id)
        except Exception as e:
            strategy_runtime_manager.complete_backtest_runtime(portfolio_id, error=str(e))
            raise

    start_background(run_blocking(_job, on_cancel=runner.stop))
