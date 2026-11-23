"""系统设置 - 用户风控扩展模块

用户风控扩展与数据源无关：本页只负责启用/停用、复制教学模板，并展示
当前进程已加载的风控程序。修改状态后需要重启服务才会重新装配。
"""

from __future__ import annotations

from typing import Any

from fasthtml.common import *
from fasthtml.common import (
    Code,
    Div,
    P,
    Span,
)
from monsterui.all import *
from monsterui.all import (
    H2,
    H3,
    Button,
    Form,
    UkIcon,
)
from starlette.requests import Request

from quantide.providers.risk_extensions import (
    configure_risk_extension,
    risk_extension_status,
)
from quantide.web.application import fast_app
from quantide.web.layouts.main import MainLayout
from quantide.web.pages.system._auth import require_admin
from quantide.web.pages.system._flash import flash_banners
from quantide.web.theme import PRIMARY_COLOR, AppTheme

# 定义子路由应用
system_risk_extensions_app, rt = fast_app(hdrs=AppTheme.headers())




def _build_extension_card() -> Div:
    """Render the explicit, restart-scoped user risk extension switch."""
    try:
        status = risk_extension_status()
    except Exception as exc:
        return Div(
            f"风控扩展状态读取失败：{exc}",
            cls="p-6 bg-red-50 rounded-lg text-red-700",
        )
    if status["enabled"]:
        switch = Form(
            Button("停用用户风控扩展", type="submit", cls="btn"),
            action="/system/risk-extensions/disable",
            method="post",
        )
        state = Span("已启用（重启服务后按当前状态重新装配）", cls="text-sm text-green-700")
    elif status["file_exists"]:
        switch = Form(
            Button("启用用户风控扩展", type="submit", cls="btn btn-primary"),
            action="/system/risk-extensions/enable",
            method="post",
        )
        state = Span("扩展文件已就绪，尚未启用", cls="text-sm text-amber-700")
    else:
        switch = Form(
            Button("复制教学模板并启用", type="submit", cls="btn btn-primary"),
            action="/system/risk-extensions/copy-example",
            method="post",
        )
        state = Span("默认空注册表；扩展文件尚未创建", cls="text-sm text-gray-600")
    loaded = ", ".join(status["loaded_program_ids"]) or "无"
    return Div(
        H3("用户风控扩展（可选）", cls="text-lg font-semibold text-gray-900 mb-2"),
        P(
            "CE 默认不注册任何风险程序。只有显式启用后，服务启动时才加载 ",
            Code("extensions/risk_extensions.py"),
            "；修改状态后需重启服务。",
            cls="text-sm text-gray-600",
        ),
        P(state, cls="mt-3"),
        P(f"当前进程已加载：{loaded}", cls="mt-1 text-xs text-gray-500"),
        Div(switch, cls="mt-3"),
        cls="p-6 bg-white border border-gray-200 rounded-lg shadow",
    )


def _render_page(
    req: Request,
    *,
    success_message: str | None = None,
    error_message: str | None = None,
) -> Any:
    layout = MainLayout(title="风控扩展")
    layout.set_sidebar_active("/system/risk-extensions")

    flashes = flash_banners(
        success_message=success_message, error_message=error_message
    )

    page_content = Div(
        Div(
            Div(
                UkIcon("shield", size=32, cls="mr-3", style=f"color: {PRIMARY_COLOR};"),
                H2("风控扩展", cls="text-2xl font-bold"),
                cls="flex items-center",
            ),
            P(
                "可插拔风控程序与主策略独立；启用后回测向导的「选择风控」步骤会列出它们。",
                cls="mt-2 text-sm text-gray-500",
            ),
            cls="mb-6",
        ),
        *flashes,
        _build_extension_card(),
        cls="p-8",
    )
    layout.set_main_block(page_content)
    return layout.render(req)


@rt("/")
def index(req: Request) -> Any:
    """用户风控扩展页面。"""
    return _render_page(req)


@rt("/enable", methods=["POST"])
async def enable_risk_extension(req: Request) -> Any:
    """Enable the existing user file; code executes only at service startup."""
    denied = require_admin(req)
    if denied is not None:
        return denied
    try:
        configure_risk_extension(True)
    except Exception as exc:
        return _render_page(req, error_message=f"启用风控扩展失败：{exc}")
    return _render_page(req, success_message="用户风控扩展已启用；重启服务后加载")


@rt("/copy-example", methods=["POST"])
async def copy_example_risk_extension(req: Request) -> Any:
    """Copy the read-only teaching template into the user extension directory."""
    denied = require_admin(req)
    if denied is not None:
        return denied
    try:
        configure_risk_extension(True, copy_example=True)
    except Exception as exc:
        return _render_page(req, error_message=f"复制风控模板失败：{exc}")
    return _render_page(req, success_message="教学风控模板已复制并启用；重启服务后加载")


@rt("/disable", methods=["POST"])
async def disable_risk_extension(req: Request) -> Any:
    """Disable loading on the next service start without deleting user code."""
    denied = require_admin(req)
    if denied is not None:
        return denied
    try:
        configure_risk_extension(False)
    except Exception as exc:
        return _render_page(req, error_message=f"停用风控扩展失败：{exc}")
    return _render_page(req, success_message="用户风控扩展已停用；重启服务后生效")


__all__ = ["system_risk_extensions_app"]
