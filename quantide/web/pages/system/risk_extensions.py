"""系统设置 - 用户风控扩展模块

用户风控扩展与数据源无关：本页只负责启用/停用、复制教学模板，并展示
当前进程已加载的风控程序。修改状态后需要重启服务才会重新装配。
"""

from __future__ import annotations

from typing import Any

import fasthtml.common as fh
from fasthtml.common import *
from fasthtml.common import (
    Code,
    Div,
    P,
)
from monsterui.all import *
from monsterui.all import (
    H2,
    H3,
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
from quantide.web.theme import AppTheme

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
        action, label = "disable", "停用扩展"
        state = "已启用" if status["file_exists"] else "已启用，但找不到扩展文件"
        hint = "停用后保留扩展文件。"
    elif status["file_exists"]:
        action, label = "enable", "启用扩展"
        state = "已找到扩展文件，尚未启用"
        hint = "启用后，服务将在下次启动时执行该文件。请先确认代码来源可信。"
    else:
        action, label = "copy-example", "复制教学模板并启用"
        state = "尚未创建扩展文件"
        hint = "没有自己的风控代码？可以先复制教学模板，了解如何编写规则。"
    loaded = "、".join(status["loaded_program_ids"]) or "无"
    return Div(
        H3("用户风控扩展（可选）", cls="text-base font-semibold mb-3"),
        P(state, cls="text-sm font-medium"),
        P(hint, cls="mt-1 text-sm text-gray-600"),
        Div(
            P("扩展文件：", Code("extensions/risk_extensions.py", cls="break-all")),
            P(f"当前已加载的风控规则：{loaded}", cls="mt-2 break-words"),
            cls="mt-4 p-3 rounded-md bg-gray-50 text-sm text-gray-600",
        ),
        Div(
            P("启用、停用或修改代码后，请重启后台服务。", cls="text-xs text-gray-500"),
            fh.Form(
                fh.Button(label, type="submit", cls="q-btn q-btn--sm"),
                action=f"/system/risk-extensions/{action}",
                method="post",
                cls="inline-flex m-0",
            ),
            cls="mt-4 pt-4 border-t flex flex-wrap items-center justify-between gap-3",
        ),
        cls="card p-5",
    )


def _render_page(
    req: Request,
    *,
    success_message: str | None = None,
    error_message: str | None = None,
) -> Any:
    layout = MainLayout(title="风控扩展")
    layout.set_sidebar_active("/system/risk-extensions")

    flashes = flash_banners(success_message=success_message, error_message=error_message)

    page_content = Div(
        Div(
            Div(
                UkIcon("shield", size=22, cls="mr-2 text-gray-500"),
                H2("风控扩展", cls="text-2xl font-bold"),
                cls="flex items-center",
            ),
            P(
                "为策略添加自己的止损等规则。重启服务后，可在回测向导的「选择风控」中选用。",
                cls="mt-2 text-sm text-gray-500",
            ),
            cls="mb-6",
        ),
        *flashes,
        _build_extension_card(),
        cls="max-w-4xl mx-auto p-4 md:p-8",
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
