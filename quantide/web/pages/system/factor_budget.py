"""Persist the external factor-plugin memory budget for the whole service."""

from typing import Any

from fasthtml.common import Button, Div, Form, Input, Label, P
from starlette.requests import Request
from starlette.responses import RedirectResponse

from quantide.config.factor_plugin_budget import (
    DEFAULT_FACTOR_PLUGIN_MEMORY_MB,
    ENV_VAR,
    MAX_FACTOR_PLUGIN_MEMORY_MB,
    MIN_FACTOR_PLUGIN_MEMORY_MB,
    configure_factor_plugin_memory_mb,
    saved_factor_plugin_memory_mb,
)
from quantide.web.application import fast_app
from quantide.web.pages.system._auth import guarded_index, guarded_save
from quantide.web.pages.system._layout import render_settings_page
from quantide.web.theme import AppTheme

system_factor_budget_app, rt = fast_app(hdrs=AppTheme.headers())

#: Anchor the workshop diagnostics link to; keep it stable for saved links.
BUDGET_ANCHOR = "factor-plugin-memory"
_INPUT_ID = "factor-plugin-memory-input"


def _render(req: Request, *, error: str = "", saved: bool = False) -> Any:
    form = Form(
        Div(
            Label("外部因子插件内存上限（MiB）", fr=_INPUT_ID, cls="q-label"),
            Input(
                id=_INPUT_ID,
                name="factor_plugin_memory_mb",
                type="number",
                min=str(MIN_FACTOR_PLUGIN_MEMORY_MB),
                max=str(MAX_FACTOR_PLUGIN_MEMORY_MB),
                step="1",
                value=str(saved_factor_plugin_memory_mb()),
                required=True,
                cls="q-input",
                style="max-width: 16rem;",
            ),
            P(
                f"允许 {MIN_FACTOR_PLUGIN_MEMORY_MB}–{MAX_FACTOR_PLUGIN_MEMORY_MB} MiB，"
                f"默认 {DEFAULT_FACTOR_PLUGIN_MEMORY_MB} MiB。"
                "这是每次插件导入和计算子进程的常驻内存上限，不是预分配；"
                "全市场千万行面板需要更高的上限。超出时风洞只会返回“预算不足”，"
                "不会把正确的公式判为错误。",
                cls="text-xs text-gray-500 mt-1",
            ),
            cls="mb-4 scroll-mt-24",
            id=BUDGET_ANCHOR,
        ),
        P(
            "保存后对新的插件检查立即生效，已有安装无需重建数据库。"
            f"若后台服务环境显式设置了 {ENV_VAR}，该环境变量优先于这里的设置。",
            cls="text-sm text-gray-600 mb-4",
        ),
        Button(
            "保存设置",
            type="submit",
            cls="q-btn q-btn--primary",
            style="width: auto; min-width: 96px;",
        ),
        action="/system/factor-budget/save",
        method="post",
        cls="p-6 bg-white rounded-lg shadow",
    )
    return render_settings_page(
        req,
        title="因子插件预算",
        active="/system/factor-budget",
        body=form,
        error=error,
        saved=saved,
        saved_message="因子插件内存上限已保存，新的插件检查立即使用该值。",
    )


def _save(form: Any) -> Any:
    # Validation errors become the page's inline error via guarded_save.
    configure_factor_plugin_memory_mb(form.get("factor_plugin_memory_mb"))
    return RedirectResponse("/system/factor-budget/?saved=1", status_code=303)


@rt("/")
async def index(req: Request) -> Any:
    return guarded_index(req, _render)


@rt("/save", methods=["POST"])
async def save(req: Request) -> Any:
    return await guarded_save(req, _render, _save)


__all__ = ["BUDGET_ANCHOR", "system_factor_budget_app"]
