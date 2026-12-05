"""系统设置 - 数据源模块

只保留当前数据源配置表单与 Flash 提示。数据覆盖概览在「数据维护 → 行情数据」，
同步操作与执行记录统一收口在「系统设置 → 定时任务」。
"""

from __future__ import annotations

import datetime
from typing import Any

from fasthtml.common import *
from fasthtml.common import (
    Div,
    Option,
    P,
)

# Use FastHTML's plain Label/Input for form elements to avoid MonsterUI's uk-label/uk-input styling
from fasthtml.common import Label as _Label
from fasthtml.common import Select as _Select
from loguru import logger
from monsterui.all import *
from monsterui.all import (
    H2,
    H3,
    Button,
    Form,
    Input,
    UkIcon,
)
from starlette.requests import Request

from quantide.config.settings import get_settings
from quantide.data.models.app_state import AppState
from quantide.data.sqlite import db
from quantide.service.init_wizard import init_wizard
from quantide.web.application import fast_app
from quantide.web.components.baostock_usage import (
    baostock_usage_notice,
    minute30_background_notice,
)
from quantide.web.layouts.main import MainLayout
from quantide.web.pages.provider_panel import enable_from_form, provider_listing, provider_panel
from quantide.web.pages.system._flash import flash_banner, flash_banners
from quantide.web.theme import PRIMARY_COLOR, AppTheme

# 定义子路由应用
system_datasource_app, rt = fast_app(hdrs=AppTheme.headers())


# ========== 数据获取 ==========


def _load_datasource_config() -> dict[str, Any]:
    """从数据库加载数据源配置"""
    try:
        row = db["app_state"].get(1)
        if row:
            state = AppState.from_dict(dict(row))
            return {
                "data_source": state.data_source,
                "tushare_token": state.tushare_token,
                "epoch": state.epoch,
                "history_years": state.history_years,
            }
    except Exception as e:
        logger.warning(f"加载数据源配置失败: {e}")

    settings = get_settings()
    return {
        "data_source": settings.data_source,
        "tushare_token": settings.tushare_token if hasattr(settings, "tushare_token") else "",
        "epoch": settings.epoch,
        "history_years": 3,
    }


# ========== UI 组件 ==========


def _build_flash(message: str, tone: str) -> Div:
    return flash_banner(message, tone)


def _build_config_card(config: dict[str, Any]) -> Div:
    """构建配置信息卡片"""
    masked_token = ""
    if config.get("tushare_token"):
        token = config["tushare_token"]
        if len(token) > 4:
            masked_token = token[:2] + "•" * (len(token) - 4) + token[-2:]
        else:
            masked_token = "•" * len(token)

    epoch_str = ""
    if config.get("epoch"):
        epoch_str = (
            config["epoch"].strftime("%Y-%m-%d")
            if hasattr(config["epoch"], "strftime")
            else str(config["epoch"])
        )

    return Div(
        Div(
            H3("当前数据源", cls="text-lg font-semibold text-gray-900 mb-3"),
            cls="border-b pb-2 mb-4",
        ),
        Form(
            Div(
                _Label("数据源", cls="block text-sm font-medium text-gray-700 mb-1"),
                _Select(
                    Option(
                        "Tushare Pro",
                        value="tushare",
                        selected=str(config.get("data_source", "tushare")) == "tushare",
                    ),
                    Option(
                        "BaoStock 免积分历史日线（无需 Token）",
                        value="baostock",
                        selected=str(config.get("data_source")) == "baostock",
                    ),
                    name="data_source",
                    cls="select select-bordered w-full",
                ),
                cls="mb-3",
            ),
            Div(
                _Label(
                    "Tushare Token（选择 BaoStock 时可留空）",
                    cls="block text-sm font-medium text-gray-700 mb-1",
                ),
                Input(
                    type="password",
                    name="tushare_token",
                    value=config.get("tushare_token", ""),
                    placeholder=masked_token or "BaoStock 无需 Token",
                    cls="input input-bordered w-full",
                ),
                P(
                    "BaoStock 不提供市值字段；市值过滤会显式降级为近 20 日成交额均值截断。",
                    cls="mt-1 text-xs text-gray-500",
                ),
                baostock_usage_notice(notice_id="baostock-usage-notice"),
                minute30_background_notice(notice_id="datasource-minute30-notice"),
                cls="mb-3",
            ),
            Div(
                _Label("数据起始日", cls="block text-sm font-medium text-gray-700 mb-1"),
                Input(
                    type="date",
                    name="epoch",
                    value=epoch_str,
                    cls="input input-bordered w-full",
                ),
                Input(
                    type="hidden",
                    name="history_years",
                    value=str(config.get("history_years", 3)),
                ),
                cls="mb-4",
            ),
            Div(
                Button(
                    "保存配置",
                    type="submit",
                    formaction="/system/datasource/save",
                    formmethod="post",
                    cls="btn btn-primary",
                ),
                cls="flex justify-start",
            ),
        ),
        cls="p-6 bg-white rounded-lg shadow",
    )


def _render_page(
    req: Request,
    config: dict[str, Any],
    *,
    success_message: str | None = None,
    error_message: str | None = None,
    listing: dict[str, Any] | None = None,
) -> Any:
    layout = MainLayout(title="数据源")
    layout.set_sidebar_active("/system/datasource")

    flashes = flash_banners(success_message=success_message, error_message=error_message)
    # R-18: discovery spawns a child process; the async handlers compute the
    # listing off the event loop and pass it in here.
    if listing is None:
        listing = provider_listing()

    page_content = Div(
        Div(
            Div(
                UkIcon("database", size=32, cls="mr-3", style=f"color: {PRIMARY_COLOR};"),
                H2("数据源", cls="text-2xl font-bold"),
                cls="flex items-center",
            ),
            P(
                (
                    "数据覆盖状态见「数据维护 → 行情数据」，"
                    "同步操作与执行记录见「系统设置 → 定时任务」。"
                ),
                cls="mt-2 text-sm text-gray-500",
            ),
            cls="mb-6",
        ),
        *flashes,
        Div(_build_config_card(config), cls="mb-6"),
        Div(provider_panel(listing), cls="mb-6", data_provider_section="1"),
        cls="p-8",
    )

    layout.set_main_block(page_content)
    return layout.render(req)


@rt("/")
async def index(req: Request) -> Any:
    """数据源页面"""
    from quantide.service.background import run_blocking

    config = await run_blocking(_load_datasource_config)
    listing = await run_blocking(provider_listing)
    return _render_page(req, config, listing=listing)


@rt("/provider/enable", methods=["POST"])
async def enable_provider(req: Request) -> Any:
    """Enable a checked provider for one dataset/market; shares the CLI service."""
    from quantide.service.background import run_blocking

    form = await req.form()
    provider_id = str(form.get("provider_id", "")).strip()
    dataset = str(form.get("dataset", "")).strip()
    market = str(form.get("market", "")).strip()
    interval = str(form.get("interval", "") or "").strip() or None
    if not provider_id or not dataset or not market:
        config = await run_blocking(_load_datasource_config)
        listing = await run_blocking(provider_listing)
        return _render_page(
            req, config, error_message="启用 Provider 缺少必要参数", listing=listing
        )
    message = await run_blocking(enable_from_form, provider_id, dataset, market, interval)
    config = await run_blocking(_load_datasource_config)
    listing = await run_blocking(provider_listing)
    failed = message.startswith("启用失败")
    return _render_page(
        req,
        config,
        success_message=None if failed else message,
        error_message=message if failed else None,
        listing=listing,
    )


@rt("/save", methods=["POST"])
async def save_config(req: Request) -> Any:
    """保存数据源配置"""
    from quantide.service.background import run_blocking

    form = await req.form()
    data_source = str(form.get("data_source", "tushare")).strip() or "tushare"
    token = str(form.get("tushare_token", "")).strip()
    epoch_raw = str(form.get("epoch", "")).strip()
    history_years_raw = str(form.get("history_years", "3")).strip() or "3"

    current = await run_blocking(_load_datasource_config)
    current.update(
        {
            "data_source": data_source,
            "tushare_token": token,
            "epoch": epoch_raw or current.get("epoch"),
            "history_years": history_years_raw,
        }
    )

    try:
        epoch = datetime.datetime.strptime(epoch_raw, "%Y-%m-%d").date()
        history_years = max(1, int(history_years_raw))

        def _persist_and_reload() -> dict[str, Any]:
            init_wizard.save_data_init_config(
                epoch=epoch,
                tushare_token=token,
                history_years=history_years,
                data_source=data_source,
            )
            return _load_datasource_config()

        saved = await run_blocking(_persist_and_reload)
        listing = await run_blocking(provider_listing)
        return _render_page(req, saved, success_message="数据源配置已保存", listing=listing)
    except Exception as exc:
        logger.warning(f"保存数据源配置失败: {exc}")
        listing = await run_blocking(provider_listing)
        return _render_page(req, current, error_message=f"保存失败：{exc}", listing=listing)
