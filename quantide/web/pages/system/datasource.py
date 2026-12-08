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
from quantide.web.components.data_source_comparison import (
    data_source_comparison_modal,
    data_source_comparison_trigger,
    tushare_homepage_link,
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
                "minute30_mode": state.minute30_mode,
            }
    except Exception as e:
        logger.warning(f"加载数据源配置失败: {e}")

    settings = get_settings()
    return {
        "data_source": settings.data_source,
        "tushare_token": settings.tushare_token if hasattr(settings, "tushare_token") else "",
        "epoch": settings.epoch,
        "history_years": 1,
        "minute30_mode": "example_pool",
    }


# ========== UI 组件 ==========


def _build_flash(message: str, tone: str) -> Div:
    return flash_banner(message, tone)


def _mask_token_value(raw_token: object) -> str:
    token = str(raw_token or "").strip()
    if not token:
        return ""
    if len(token) > 4:
        return token[:2] + "•" * (len(token) - 4) + token[-2:]
    return "•" * len(token)


def _token_input_group(raw_token: object, *, viewer_is_admin: bool) -> Any:
    token = str(raw_token or "").strip()
    has_token = bool(token)
    masked = _mask_token_value(token) if (has_token and viewer_is_admin) else ""
    if has_token:
        placeholder = (
            f"已配置（{masked}），留空保持不变；输入新值覆盖"
            if viewer_is_admin
            else "已配置（仅管理员可修改）"
        )
    else:
        placeholder = "选填；填写后自动切换为 Tushare 主源"
    clear_row = (
        Div(
            Input(
                type="checkbox",
                name="clear_tushare_token",
                value="1",
                id="clear-tushare-token",
                cls="checkbox checkbox-xs mr-2",
            ),
            _Label(
                "清空已保存的 Tushare Token（改用内置 BaoStock）",
                fr="clear-tushare-token",
                cls="text-xs text-gray-600 cursor-pointer",
            ),
            cls="mt-2 flex items-center",
        )
        if has_token and viewer_is_admin
        else None
    )
    return Div(
        _Label(
            "Tushare Token（选配，强烈推荐；留空自动使用 BaoStock）",
            cls="block text-sm font-medium text-gray-700 mb-1",
        ),
        Input(
            type="password",
            name="tushare_token",
            value="",
            placeholder=placeholder,
            autocomplete="new-password",
            cls="input input-bordered w-full",
        ),
        clear_row,
        cls="mb-4",
    )


def _build_config_card(config: dict[str, Any], *, viewer_is_admin: bool = True) -> Div:
    """构建配置信息卡片（绝不在 HTML 表单中回传明文 Token）。"""
    epoch_str = ""
    if config.get("epoch"):
        epoch_str = (
            config["epoch"].strftime("%Y-%m-%d")
            if hasattr(config["epoch"], "strftime")
            else str(config["epoch"])
        )

    has_token = bool(str(config.get("tushare_token") or "").strip())
    minute30_mode = str(config.get("minute30_mode") or "example_pool")
    active_source_label = (
        "Tushare Pro（主要数据源，已配置 Token）"
        if has_token
        else "内置 BaoStock（未配置 Tushare，免 Token）"
    )

    return Div(
        Div(
            H3("当前数据源与 30 分钟线配置", cls="text-lg font-semibold text-gray-900 mb-3"),
            cls="border-b pb-2 mb-4",
        ),
        Form(
            Div(
                P(
                    f"当前生效主源：{active_source_label}。",
                    "填写 ",
                    tushare_homepage_link(),
                    " Token 将自动以 Tushare 为主源；留空则使用内置 BaoStock，"
                    "但会缺少历史涨跌停等数据。查看 ",
                    data_source_comparison_trigger("/system/datasource/comparison"),
                    cls="text-sm text-gray-600 leading-relaxed mb-3",
                ),
                Input(type="hidden", name="data_source", value="auto"),
            ),
            _token_input_group(config.get("tushare_token"), viewer_is_admin=viewer_is_admin),
            Div(
                _Label("30 分钟线同步范围", cls="block text-sm font-medium text-gray-700 mb-1"),
                _Select(
                    Option(
                        "仅示例标的（约 30 只沪深标的、最近 1 年）",
                        value="example_pool",
                        selected=minute30_mode == "example_pool",
                    ),
                    Option(
                        "全部沪深标的（后台增量下载，可中断续传）",
                        value="all_shsz",
                        selected=minute30_mode == "all_shsz",
                    ),
                    Option(
                        "暂不下载",
                        value="none",
                        selected=minute30_mode == "none",
                    ),
                    name="minute30_mode",
                    cls="select select-bordered w-full",
                ),
                P(
                    "从「仅示例标的」切换为「全部沪深标的」时，已下载的标的会自动增量合并、不会产生数据冲突。",
                    cls="mt-1 text-xs text-gray-500",
                ),
                baostock_usage_notice(notice_id="baostock-usage-notice"),
                minute30_background_notice(notice_id="datasource-minute30-notice"),
                cls="mb-4",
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
                    value=str(config.get("history_years", 1)),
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
                Button(
                    "立即后台补齐全部沪深 30 分钟线",
                    type="submit",
                    formaction="/system/datasource/sync-minute30-all",
                    formmethod="post",
                    cls="btn btn-outline ml-3",
                ),
                cls="flex flex-wrap items-center gap-2",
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
    from quantide.web.pages.system._auth import is_admin

    try:
        viewer_is_admin = is_admin(req)
    except Exception:
        viewer_is_admin = False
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
        Div(_build_config_card(config, viewer_is_admin=viewer_is_admin), cls="mb-6"),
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
    from quantide.web.pages.system._auth import require_admin

    denied = require_admin(req)
    if denied is not None:
        return denied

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


@rt("/comparison")
async def comparison_doc(req: Request) -> Any:
    """渲染可更新的「数据源差异」说明弹窗。"""
    del req
    return data_source_comparison_modal()


@rt("/sync-minute30-all", methods=["POST"])
async def sync_minute30_all(req: Request) -> Any:
    """在后台启动全部沪深标的 30 分钟线增量补齐（不阻塞系统使用）。"""
    from quantide.service.background import run_blocking
    from quantide.web.pages.system._auth import require_admin
    from quantide.web.pages.wizard_sync import start_minute30_background_sync

    denied = require_admin(req)
    if denied is not None:
        return denied

    def _persist_all_mode() -> dict[str, Any]:
        cfg = _load_datasource_config()
        epoch_val = cfg.get("epoch")
        epoch = (
            epoch_val
            if isinstance(epoch_val, datetime.date)
            else datetime.date.fromisoformat(str(epoch_val or "2005-01-01")[:10])
        )
        token = str(cfg.get("tushare_token") or "").strip()
        init_wizard.save_data_init_config(
            epoch=epoch,
            tushare_token=token,
            history_years=max(1, int(cfg.get("history_years") or 1)),
            data_source="tushare" if token else "baostock",
            minute30_mode="all_shsz",
        )
        return _load_datasource_config()

    saved = await run_blocking(_persist_all_mode)
    started = start_minute30_background_sync(mode="all_shsz")
    listing = await run_blocking(provider_listing)
    message = (
        "已启动全部沪深标的 30 分钟线后台补齐（按标的增量合并、支持中断续传），可继续使用系统。"
        if started
        else "已有 30 分钟线后台下载任务正在运行中，请稍候查看进度。"
    )
    return _render_page(req, saved, success_message=message, listing=listing)


def _extract_save_payload(form: Any, current: dict[str, Any]) -> dict[str, Any]:
    requested_source = str(form.get("data_source", "auto")).strip().lower()
    clear_flag = str(form.get("clear_tushare_token", "")).strip().lower() in {"1", "true", "on"}
    raw_token = str(form.get("tushare_token", "")).strip()
    if clear_flag:
        token = ""
    elif raw_token:
        token = raw_token
    else:
        token = str(current.get("tushare_token") or "").strip()
    if requested_source in {"", "auto", "multi"} or (requested_source == "tushare" and not token):
        data_source = "tushare" if token else "baostock"
    else:
        data_source = requested_source
    minute30_raw = str(form.get("minute30_mode", "")).strip()
    minute30_mode = (
        minute30_raw
        if minute30_raw in {"example_pool", "all_shsz", "none"}
        else str(current.get("minute30_mode") or "example_pool")
    )
    return {
        "data_source": data_source,
        "tushare_token": token,
        "epoch": str(form.get("epoch", "")).strip(),
        "history_years": str(form.get("history_years", "1")).strip() or "1",
        "minute30_mode": minute30_mode,
    }


@rt("/save", methods=["POST"])
async def save_config(req: Request) -> Any:
    """保存数据源配置"""
    from quantide.service.background import run_blocking
    from quantide.web.pages.system._auth import require_admin

    denied = require_admin(req)
    if denied is not None:
        return denied

    form = await req.form()
    current = await run_blocking(_load_datasource_config)
    payload = _extract_save_payload(form, current)
    current.update({**payload, "epoch": payload["epoch"] or current.get("epoch")})

    try:
        epoch = datetime.datetime.strptime(payload["epoch"], "%Y-%m-%d").date()
        history_years = max(1, int(payload["history_years"]))

        def _persist_and_reload() -> dict[str, Any]:
            init_wizard.save_data_init_config(
                epoch=epoch,
                tushare_token=payload["tushare_token"],
                history_years=history_years,
                data_source=payload["data_source"],
                minute30_mode=payload["minute30_mode"],
            )
            return _load_datasource_config()

        saved = await run_blocking(_persist_and_reload)
        listing = await run_blocking(provider_listing)
        return _render_page(req, saved, success_message="数据源配置已保存", listing=listing)
    except Exception as exc:
        logger.warning(f"保存数据源配置失败: {exc}")
        listing = await run_blocking(provider_listing)
        return _render_page(req, current, error_message=f"保存失败：{exc}", listing=listing)
