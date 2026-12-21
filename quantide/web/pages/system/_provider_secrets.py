"""Generic custom data-source credential (Secret) card for the data-source page.

The card lists masked saved credentials and lets an administrator add, update or
delete arbitrary environment variables declared by custom data sources.  A
prefill link (``?secret_names=VAR1,VAR2#provider-secrets``) renders empty
password inputs so the user only has to paste values and submit once.  Plaintext
values are never echoed into the HTML, logs or redirect targets.
"""

from __future__ import annotations

from typing import Any

from fasthtml.common import Button as ActionButton
from fasthtml.common import Div, Form, Input, P, Span, Table, Tbody, Td, Th, Thead, Tr

from quantide.data.datasets.provider_secrets import (
    filter_secret_names,
    list_secret_summaries,
    validate_secret_name,
)

SECRETS_ANCHOR = "provider-secrets"


def secret_prefill_names(req: Any) -> list[str]:
    """Return validated, de-duplicated variable names from ``?secret_names=``."""
    raw = req.query_params.get("secret_names") or ""
    return filter_secret_names([raw])


def _prefill_items(
    prefill: list[str], saved: list[dict[str, str]], viewer_is_admin: bool
) -> list[Any]:
    if not prefill:
        return []
    configured = {item["name"] for item in saved}
    rows = []
    for name in prefill:
        status = "已保存，留空保持不变" if name in configured else "等待填写"
        rows.append(
            Div(
                P(name, cls="text-sm font-medium text-gray-900"),
                Input(
                    type="password",
                    name=f"secret_{name}",
                    id=f"provider-secret-{name}",
                    value="",
                    placeholder=status,
                    autocomplete="new-password",
                    disabled=not viewer_is_admin,
                    cls="q-input w-full",
                ),
                cls="mb-2",
            )
        )
    return rows


def _prefill_form(prefill: list[str], saved: list[dict[str, str]], viewer_is_admin: bool) -> Any:
    if not prefill or not viewer_is_admin:
        return None
    return Form(
        P(
            "AI 工坊正在等待以下凭证，保存后请返回工坊回复“已保存”继续校验。",
            cls="text-sm text-amber-900",
            data_secret_prefill_notice="1",
        ),
        Input(type="hidden", name="prefill_names", value=",".join(prefill)),
        *_prefill_items(prefill, saved, viewer_is_admin),
        Div(
            ActionButton("保存待填凭证", type="submit", cls="q-btn q-btn--sm q-settings-action"),
            cls="mt-3 flex justify-end",
        ),
        action="/system/datasource/secrets/save",
        method="post",
        cls="mb-4 rounded-lg border border-amber-200 bg-amber-50 p-3",
        data_secret_prefill_form="1",
    )


def _saved_rows(saved: list[dict[str, str]], viewer_is_admin: bool) -> list[Any]:
    rows = []
    for item in saved:
        name = item["name"]
        action: Any = "—"
        if viewer_is_admin:
            action = Form(
                Input(type="hidden", name="secret_name", value=name),
                ActionButton(
                    "删除",
                    type="submit",
                    cls="q-btn q-btn--sm q-btn--ghost",
                    aria_label=f"删除 {name}",
                ),
                action="/system/datasource/secrets/delete",
                method="post",
                cls="inline-flex",
            )
        rows.append(
            Tr(
                Td(name, cls="px-3 py-2 text-sm font-medium text-gray-900"),
                Td(item["masked"], cls="px-3 py-2 text-sm text-gray-600"),
                Td(action, cls="px-3 py-2 text-sm"),
            )
        )
    return rows


def _saved_list(saved: list[dict[str, str]], viewer_is_admin: bool) -> Any:
    if not saved:
        return P("尚未保存任何自定义数据源凭证。", cls="text-sm text-gray-500")
    return Table(
        Thead(
            Tr(
                *[
                    Th(label, cls="px-3 py-2 text-left text-xs text-gray-500")
                    for label in ("变量名", "当前状态（掩码）", "操作")
                ]
            )
        ),
        Tbody(*_saved_rows(saved, viewer_is_admin)),
        cls="mt-2 min-w-full divide-y divide-gray-200",
        data_secret_table="1",
    )


def _single_form(viewer_is_admin: bool) -> Any:
    if not viewer_is_admin:
        return P("仅管理员可新增或修改自定义数据源凭证。", cls="mt-3 text-xs text-gray-500")
    return Form(
        Div(
            Div(
                P("变量名", cls="text-xs text-gray-600 mb-1"),
                Input(
                    type="text",
                    name="secret_name",
                    id="provider-secret-name",
                    value="",
                    placeholder="例如 MY_SOURCE_API_KEY",
                    autocomplete="off",
                    cls="q-input w-full",
                ),
                cls="flex-1",
            ),
            Div(
                P("凭证值", cls="text-xs text-gray-600 mb-1"),
                Input(
                    type="password",
                    name="secret_value",
                    id="provider-secret-value",
                    value="",
                    placeholder="仅保存到本机，不在页面回显",
                    autocomplete="new-password",
                    cls="q-input w-full",
                ),
                cls="flex-1",
            ),
            cls="grid grid-cols-1 md:grid-cols-2 gap-3",
        ),
        Div(
            ActionButton("保存凭证", type="submit", cls="q-btn q-btn--sm q-settings-action"),
            cls="mt-3 flex justify-end",
        ),
        action="/system/datasource/secrets/save",
        method="post",
        cls="mt-4 border-t border-gray-100 pt-4",
        data_secret_form="1",
    )


def provider_secrets_card(
    req: Any,
    *,
    viewer_is_admin: bool,
    saved: list[dict[str, str]] | None = None,
) -> Any:
    """Render the generic custom data-source credentials card."""
    entries = list_secret_summaries() if saved is None else saved
    prefill = secret_prefill_names(req)
    return Div(
        Div(
            P("自定义数据源凭证", cls="text-base font-semibold text-gray-900"),
            Span("Secret", cls="ml-2 rounded-full bg-gray-100 px-2 py-0.5 text-xs text-gray-600"),
            cls="flex items-center",
        ),
        P(
            "在此集中保存第三方/自定义数据源所需的环境变量凭证（Token、API Key、账号密码等）。"
            "系统仅按插件声明的 env_requirements 最小权限注入到隔离子进程，"
            "绝不在界面回显或日志中输出明文。",
            cls="mt-2 text-sm text-gray-600 leading-relaxed",
        ),
        _prefill_form(prefill, entries, viewer_is_admin),
        _saved_list(entries, viewer_is_admin),
        _single_form(viewer_is_admin),
        id=SECRETS_ANCHOR,
        cls="card p-5 mb-6 scroll-mt-6",
        data_provider_secrets="1",
    )


def parse_prefill_submission(form: Any) -> dict[str, str]:
    """Collect non-empty batch credential values keyed by their prefilled names."""
    raw_names = str(form.get("prefill_names") or "")
    names = filter_secret_names([raw_names])
    values: dict[str, str] = {}
    for name in names:
        raw = str(form.get(f"secret_{name}") or "")
        if raw.strip():
            values[name] = raw
    return values


def parse_single_submission(form: Any) -> tuple[str, str]:
    """Return the single add/update submission's raw name and value."""
    return str(form.get("secret_name") or "").strip(), str(form.get("secret_value") or "")


def save_secret_submission(form: Any) -> tuple[list[str], str]:
    """Validate and persist one POST from either the batch or single form.

    Returns ``(saved_names, error_message)``.  Never logs or echoes the value.
    """
    from quantide.data.datasets.provider_secrets import save_secrets_batch

    batch = parse_prefill_submission(form)
    single_name, single_value = parse_single_submission(form)
    if single_name or single_value:
        if not single_name:
            return [], "请填写凭证变量名。"
        if not single_value.strip():
            return [], "请填写凭证值。"
        batch = {**batch, single_name: single_value}
    if not batch:
        return [], "请至少填写一个待保存的凭证变量名和凭证值。"
    try:
        for name in batch:
            validate_secret_name(name)
        saved = save_secrets_batch(batch)
    except ValueError as exc:
        return [], str(exc)
    if not saved:
        return [], "凭证值为空，未保存任何内容。"
    return saved, ""


def delete_secret_submission(form: Any) -> tuple[str, str]:
    """Delete one saved credential by name; return ``(message, error_message)``."""
    from quantide.data.datasets.provider_secrets import delete_secret

    name = str(form.get("secret_name") or "").strip()
    if not name:
        return "", "缺少要删除的凭证变量名。"
    try:
        removed = delete_secret(name)
    except ValueError as exc:
        return "", str(exc)
    if not removed:
        return "", f"未找到已保存的凭证：{name}"
    return f"已删除凭证：{name}", ""


__all__ = [
    "SECRETS_ANCHOR",
    "delete_secret_submission",
    "parse_prefill_submission",
    "parse_single_submission",
    "provider_secrets_card",
    "save_secret_submission",
    "secret_prefill_names",
]
