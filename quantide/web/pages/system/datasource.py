"""系统设置 - 数据源模块

只保留当前数据源配置表单与 Flash 提示。数据覆盖概览在「数据维护 → 行情数据」，
同步操作与执行记录统一收口在「系统设置 → 数据同步」。
"""

from __future__ import annotations

import datetime
from typing import Any

import fasthtml.common as fh
from fasthtml.common import *
from fasthtml.common import (
    Div,
    Option,
    P,
    Span,
)

# Use FastHTML's plain Label/Input for form elements to avoid MonsterUI's uk-label/uk-input styling
from fasthtml.common import Label as _Label
from fasthtml.common import Select as _Select
from loguru import logger
from monsterui.all import *
from monsterui.all import (
    H2,
    H3,
    UkIcon,
)
from starlette.requests import Request

from quantide.config.settings import get_settings
from quantide.data.models.app_state import AppState
from quantide.data.sqlite import db
from quantide.service.init_wizard import init_wizard
from quantide.web.application import fast_app
from quantide.web.components.baostock_usage import baostock_usage_notice, minute30_background_notice
from quantide.web.components.data_source_comparison import (
    data_source_comparison_modal,
    data_source_comparison_trigger,
    tushare_homepage_link,
)
from quantide.web.layouts.main import MainLayout
from quantide.web.pages.provider_panel import (
    connect_from_form,
    enable_from_form,
    provider_listing,
    provider_panel,
)
from quantide.web.pages.system._flash import flash_banner, flash_banners
from quantide.web.pages.system._provider_secrets import (
    delete_secret_submission,
    provider_secrets_card,
    save_secret_submission,
)
from quantide.web.theme import AppTheme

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
        "minute30_mode": "all_shsz",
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
        placeholder = "不填即可使用免费的 BaoStock"
    clear_row = (
        Div(
            fh.Input(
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
            "Tushare Token（选填）",
            fr="source-token",
            cls="block text-sm font-medium text-gray-700 mb-1",
        ),
        fh.Input(
            type="password",
            name="tushare_token",
            id="source-token",
            disabled=not viewer_is_admin,
            value="",
            placeholder=placeholder,
            autocomplete="new-password",
            cls="q-input w-full",
        ),
        clear_row,
        cls="mb-4",
    )


def _build_config_card(config: dict[str, Any], *, viewer_is_admin: bool = True) -> Div:
    """构建配置信息卡片（绝不在 HTML 表单中回传明文 Token）。"""
    epoch = config.get("epoch")
    mode = config.get("minute30_mode") or "all_shsz"
    source = "Tushare Pro" if str(config.get("tushare_token") or "").strip() else "BaoStock"
    choices = (
        ("example_pool", "示例标的（完成后后台补齐全部沪深）"),
        ("all_shsz", "全部沪深股票"),
        ("none", "不自动下载"),
    )

    return fh.Form(
        Div(
            H3("历史行情", cls="text-base font-semibold"),
            data_source_comparison_trigger("/system/datasource/comparison"),
            cls="flex flex-wrap items-center justify-between gap-2 mb-2",
        ),
        P(
            f"当前使用 {source}。填写 ",
            tushare_homepage_link(),
            " Token 并保存后，优先使用 Tushare。已有 Token 时留空不会删除。",
            cls="text-sm text-gray-600 leading-relaxed mb-4",
        ),
        fh.Input(type="hidden", name="data_source", value="auto"),
        fh.Input(type="hidden", name="history_years", value=str(config.get("history_years", 1))),
        _token_input_group(config.get("tushare_token"), viewer_is_admin=viewer_is_admin),
        Div(
            Div(
                _Label("数据起始日", fr="source-epoch", cls="q-label"),
                fh.Input(
                    type="date",
                    name="epoch",
                    id="source-epoch",
                    value=str(epoch or "")[:10],
                    cls="q-input w-full",
                    disabled=not viewer_is_admin,
                ),
            ),
            Div(
                _Label("30 分钟线自动同步范围", fr="source-minute", cls="q-label"),
                _Select(
                    *(
                        Option(label, value=value, selected=mode == value)
                        for value, label in choices
                    ),
                    name="minute30_mode",
                    id="source-minute",
                    cls="q-input w-full",
                    disabled=not viewer_is_admin,
                ),
                P("最多同步最近一年，且不会早于数据起始日。", cls="mt-1 text-xs text-gray-500"),
            ),
            cls="grid grid-cols-1 md:grid-cols-2 gap-4",
        ),
        minute30_background_notice(notice_id="datasource-minute30-notice", include_usage=False),
        Div(
            fh.Button("保存配置", type="submit", cls="q-btn q-btn--sm q-settings-action")
            if viewer_is_admin
            else fh.Span("仅管理员可修改配置", cls="text-xs text-gray-500"),
            cls="mt-5 pt-4 border-t border-gray-100 flex justify-end",
        ),
        action="/system/datasource/save",
        method="post",
        cls="card p-5",
    )


def _workshop_switchable_card() -> Any:
    """Show verified realtime plans that are ready for explicit activation."""
    try:
        from quantide.providers.quote_plan import NAMES
        from quantide.service.quote_observation import switchable_plans

        plans = switchable_plans()
    except (OSError, ValueError, TypeError):
        return None
    if not plans:
        return None
    return Div(
        H3("实时行情方案", cls="text-base font-semibold"),
        P(
            "以下 AI 工坊方案已完成一日观察，可以切换使用。系统不会自动切换，"
            "请打开对应会话并确认启用。",
            cls="mt-1 text-sm text-gray-600",
        ),
        *(
            Div(
                Span(NAMES.get(item["source"], item["source"]), cls="text-sm font-medium"),
                fh.A(
                    "打开观察会话",
                    href=f"/factors/studio/?session_id={item['session_id']}",
                    cls="q-btn q-btn--sm q-btn--ghost ml-3",
                )
                if item.get("session_id")
                else None,
                cls="mt-2 flex items-center",
            )
            for item in plans
        ),
        cls="card p-5 mb-6",
    )


def _baostock_recovery(viewer_is_admin: bool) -> Any:
    from quantide.service.baostock_usage import read_local_usage

    usage = read_local_usage()
    notice = baostock_usage_notice(notice_id="baostock-usage-notice")
    if not usage.blacklist_id:
        return notice
    link = fh.A(
        "查询 BaoStock 访问限制",
        href="https://www.baostock.com/blacklist",
        target="_blank",
        rel="noopener noreferrer",
        cls="q-btn q-btn--sm q-btn--ghost",
    )
    action = (
        fh.Form(
            fh.Input(type="hidden", name="probe", value=usage.blacklist_id),
            _Label(
                fh.Input(type="checkbox", name="confirmed", value="yes", required=True),
                " 我已确认官方解除限制",
            ),
            fh.Button("验证连接并恢复访问", type="submit", cls="q-btn q-btn--sm q-btn--ghost"),
            action="/system/datasource/baostock/verify",
            method="post",
            cls="flex flex-wrap gap-3 items-center",
        )
        if viewer_is_admin
        else P("请联系本机管理员验证连接。")
    )
    return Div(notice, link, action, cls="card p-5 mb-6")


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
                UkIcon("database", size=22, cls="mr-2 text-gray-500"),
                H2("数据源", cls="text-2xl font-bold"),
                cls="flex items-center",
            ),
            P(
                "保存配置不会立即下载行情。如需补齐数据，请前往",
                fh.A("数据同步", href="/system/jobs/", cls="underline"),
                "。",
                cls="mt-2 text-sm text-gray-500",
            ),
            cls="mb-6",
        ),
        *flashes,
        _baostock_recovery(viewer_is_admin),
        _workshop_switchable_card(),
        Div(_build_config_card(config, viewer_is_admin=viewer_is_admin), cls="mb-6"),
        provider_secrets_card(req, viewer_is_admin=viewer_is_admin),
        Div(provider_panel(listing), cls="mb-6", data_provider_section="1"),
        cls="max-w-4xl mx-auto p-4 md:p-8",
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


@rt("/baostock/verify", methods=["POST"])
async def verify_baostock(req: Request) -> Any:
    """Only an administrator may request one login after vendor confirmation."""
    from quantide.data.fetchers.baostock_minute import BaostockMinuteFetcher
    from quantide.service.background import run_blocking
    from quantide.web.pages.system._auth import require_admin

    denied = require_admin(req)
    if denied is not None:
        return denied
    form = await req.form()
    error, success = None, None
    if form.get("confirmed") != "yes" or not form.get("probe"):
        error = "请先确认 BaoStock 已解除限制。"
    else:
        try:
            await run_blocking(BaostockMinuteFetcher().verify_release, str(form["probe"]))
        except Exception:
            error = "验证未通过，未恢复自动访问。请核实限制状态、网络和本地预算。"
        else:
            success = "BaoStock 登录成功。可前往数据同步继续下载，或等待下次维护。"
    return _render_page(
        req,
        await run_blocking(_load_datasource_config),
        listing=await run_blocking(provider_listing),
        error_message=error,
        success_message=success,
    )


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
            req, config, error_message="请选择要启用的自定义数据源、数据类型和市场", listing=listing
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


@rt("/provider/connect", methods=["POST"])
async def connect_provider(req: Request) -> Any:
    """Preflight, rebase factors, enable and append-sync from the data-source page."""
    from quantide.service.background import run_blocking
    from quantide.web.pages.system._auth import require_admin

    denied = require_admin(req)
    if denied is not None:
        return denied
    form = await req.form()
    provider_id = str(form.get("provider_id", "")).strip()
    if not provider_id:
        config = await run_blocking(_load_datasource_config)
        listing = await run_blocking(provider_listing)
        return _render_page(req, config, error_message="缺少要接入的自定义数据源", listing=listing)
    message = await run_blocking(connect_from_form, provider_id)
    config = await run_blocking(_load_datasource_config)
    listing = await run_blocking(provider_listing)
    failed = message.startswith("接入失败")
    return _render_page(
        req,
        config,
        success_message=None if failed else message,
        error_message=message if failed else None,
        listing=listing,
    )


@rt("/secrets/save", methods=["POST"])
async def save_provider_secret(req: Request) -> Any:
    """Batch or single save of generic custom data-source credentials."""
    from quantide.service.background import run_blocking
    from quantide.web.pages.system._auth import require_admin

    denied = require_admin(req)
    if denied is not None:
        return denied
    form = await req.form()
    saved, error = save_secret_submission(form)
    config = await run_blocking(_load_datasource_config)
    listing = await run_blocking(provider_listing)
    success = "已保存凭证：" + "、".join(saved) if saved else None
    return _render_page(
        req, config, success_message=success, error_message=error or None, listing=listing
    )


@rt("/secrets/delete", methods=["POST"])
async def delete_provider_secret(req: Request) -> Any:
    """Delete one saved generic custom data-source credential."""
    from quantide.service.background import run_blocking
    from quantide.web.pages.system._auth import require_admin

    denied = require_admin(req)
    if denied is not None:
        return denied
    form = await req.form()
    message, error = delete_secret_submission(form)
    config = await run_blocking(_load_datasource_config)
    listing = await run_blocking(provider_listing)
    return _render_page(
        req, config, success_message=message or None, error_message=error or None, listing=listing
    )


@rt("/comparison")
async def comparison_doc(req: Request) -> Any:
    """渲染可更新的「数据源差异」说明弹窗。"""
    del req
    return data_source_comparison_modal()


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
        else str(current.get("minute30_mode") or "all_shsz")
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
