"""Data-source provider panel: per-key enablement and live verdict badges.

The panel is a thin view over ``provider_service.list_providers_isolated``;
enable and replace call the same service function the CLI uses, so both write
one registry. It never renders a token and never offers source editing.
"""

from __future__ import annotations

from typing import Any, cast

from fasthtml.common import (
    H3,
    Details,
    Div,
    Form,
    Input,
    P,
    Span,
    Summary,
    Table,
    Tbody,
    Td,
    Th,
    Thead,
    Tr,
)
from fasthtml.common import Button as ActionButton

from quantide.data.datasets.schema import CORE_DATASETS, OPTIONAL_DATASETS, DatasetId

_STATUS_TONES = {
    "PASS": "bg-emerald-50 text-emerald-700 border-emerald-200",
    "ACCEPTED": "bg-emerald-50 text-emerald-700 border-emerald-200",
    "FAIL": "bg-red-50 text-red-700 border-red-200",
    "INCONCLUSIVE": "bg-amber-50 text-amber-700 border-amber-200",
    "STALE": "bg-slate-100 text-slate-700 border-slate-300",
    "UNVERIFIED": "bg-gray-50 text-gray-500 border-gray-200",
}
_STATUS_LABELS = {
    "PASS": "通过",
    "ACCEPTED": "已接受轻微差异",
    "FAIL": "未通过",
    "INCONCLUSIVE": "证据不足",
    "STALE": "已过期",
    "UNVERIFIED": "未检验",
}

#: Core datasets first, then the optional ones, in contract order.
DATASET_ORDER: tuple[str, ...] = (*CORE_DATASETS, *OPTIONAL_DATASETS)


def status_badge(status: str) -> Any:
    """Render one five-state verdict badge with a stable test id."""
    tone = _STATUS_TONES.get(status, _STATUS_TONES["UNVERIFIED"])
    label = _STATUS_LABELS.get(status, _STATUS_LABELS["UNVERIFIED"])
    return Span(
        label,
        cls=f"inline-flex items-center rounded-full border px-2 py-0.5 text-xs {tone}",
        data_provider_status=status,
    )


def _status_cell(provider: dict[str, Any]) -> Any:
    """Badge plus the reason a stored verdict is no longer current."""
    badge = status_badge(provider["status"])
    reason = provider.get("stale_reason")
    if not reason:
        return Td(badge, cls="px-3 py-2")
    return Td(
        Div(
            badge,
            P(reason, cls="mt-1 text-xs text-slate-500", data_provider_stale_reason="1"),
        ),
        cls="px-3 py-2",
    )


def _connect_action(provider: dict[str, Any], owner: str | None) -> Any:
    """Offer 接入/切换 only for a current PASS/ACCEPTED provider not already owning."""
    if owner == provider["provider_id"] or provider.get("status") not in {"PASS", "ACCEPTED"}:
        return ""
    label = "切换" if owner else "接入"
    return Form(
        Input(type="hidden", name="provider_id", value=provider["provider_id"]),
        ActionButton(label, type="submit", cls="q-btn q-btn--sm q-btn--ghost"),
        action="/system/datasource/provider/connect",
        method="post",
        cls="inline-flex",
        data_provider_connect=provider["provider_id"],
    )


def _capability_rows(
    provider: dict[str, Any], capability: dict[str, Any], enabled: dict[str, str]
) -> list[Any]:
    dataset = capability["dataset"]
    interval = capability.get("interval") or "-"
    rows: list[Any] = []
    for market in capability.get("markets") or []:
        key = f"{dataset}|{market}|{interval}"
        owner = enabled.get(key)
        is_owner = owner == provider["provider_id"]
        rows.append(
            Tr(
                Td(dataset, cls="px-3 py-2 text-sm"),
                Td(market, cls="px-3 py-2 text-sm"),
                Td(interval, cls="px-3 py-2 text-sm"),
                Td(provider["provider_id"], cls="px-3 py-2 text-sm"),
                _status_cell(provider),
                Td(
                    "已启用" if is_owner else (owner or "—"),
                    cls="px-3 py-2 text-sm text-gray-600",
                ),
                Td(_connect_action(provider, owner), cls="px-3 py-2 text-sm"),
            )
        )
    return rows


def _rows(listing: dict[str, Any]) -> list[Any]:
    enabled = listing.get("enabled") or {}
    rows: list[Any] = []
    for provider in listing.get("providers") or []:
        for capability in provider.get("capabilities") or []:
            rows.extend(_capability_rows(provider, capability, enabled))
    return rows


def provider_panel(listing: dict[str, Any]) -> Any:
    """Render the provider table plus skipped-file and registry diagnostics."""
    error = str(listing.get("error") or "").strip()
    if error:
        guidance = (
            error
            if "registry.json" in error
            else f"{error}（请检查、修复或重置 registry.json 注册表文件后刷新页面）"
        )
        return Div(
            H3("自定义数据源（可选）", cls="text-base font-semibold mb-2"),
            Div(
                P("数据源注册表加载失败，已停止渲染可用列表：", cls="font-semibold text-red-800"),
                P(guidance, cls="text-sm text-red-700 mt-1"),
                cls="p-4 rounded border border-red-200 bg-red-50",
                role="alert",
                data_provider_error="1",
            ),
            cls="card p-5",
            data_provider_panel="1",
        )
    rows = _rows(listing)
    skipped = listing.get("skipped") or []
    body = (
        Table(
            Thead(
                Tr(
                    *[
                        Th(label, cls="px-3 py-2 text-left text-xs text-gray-500")
                        for label in (
                            "数据类型",
                            "市场",
                            "周期",
                            "自定义数据源",
                            "风洞验证",
                            "启用状态",
                            "操作",
                        )
                    ]
                )
            ),
            Tbody(*rows),
            cls="min-w-full divide-y divide-gray-200",
        )
        if rows
        else Details(
            Summary("如何接入自己的数据？", cls="cursor-pointer text-sm text-gray-600"),
            P(
                "在命令行用 millionaire provider init 创建数据源插件，再通过风洞验证、注册并启用。",
                cls="mt-2 text-sm text-gray-500",
            ),
            data_provider_empty="1",
        )
    )
    diagnostics = (
        Div(
            *[
                P(
                    f"{item['path']}：{item['reason']} {item.get('detail', '')}".strip(),
                    cls="text-xs text-amber-700",
                )
                for item in skipped
            ],
            cls="mt-3",
            data_provider_skipped=str(len(skipped)),
        )
        if skipped
        else Span("")
    )
    return Div(
        H3("自定义数据源（可选）", cls="text-base font-semibold mb-2"),
        P(
            "同一市场、周期和数据类型只能启用一个通过风洞验证的自定义数据源。"
            if rows
            else "还没有接入自定义数据源。只使用内置行情时，无需在这里设置。",
            cls="text-sm text-gray-500 mb-3",
        ),
        _consistency_banner(),
        Div(body, cls="overflow-x-auto"),
        diagnostics,
        cls="card p-5",
        data_provider_panel="1",
    )


def _consistency_banner() -> Any:
    """Render the persisted D-42 30m-vs-1d consistency banner (non-blocking)."""
    from quantide.data.datasets.consistency import load_consistency_report

    report = load_consistency_report()
    if not report:
        return Span("")
    status = str(report.get("status") or "OK")
    summary = str(report.get("rule_summary") or "")
    tone = (
        "mb-3 rounded border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800"
        if status == "WARN"
        else "mb-3 rounded border border-emerald-200 bg-emerald-50 px-3 py-2 "
        "text-xs text-emerald-700"
    )
    return Div(
        f"30m/日线一致性 [{status}]：{summary}",
        cls=tone,
        data_consistency_report=status,
    )


def provider_listing() -> dict[str, Any]:
    """Fetch the live listing for the page; tolerant of a broken provider file.

    Discovery runs in a controlled child process, so the long-lived web process
    never imports user provider modules and a hanging provider cannot block the
    settings page.
    """
    from quantide.service.provider_service import list_providers_isolated

    try:
        return list_providers_isolated()
    except Exception as exc:  # discovery must never break the settings page
        return {"providers": [], "skipped": [], "enabled": {}, "error": str(exc)}


def enable_from_form(provider_id: str, dataset: str, market: str, interval: str | None) -> str:
    """Enable through the shared service; returns a human-readable outcome."""
    from quantide.service.provider_service import enable_with_consistency

    try:
        key, consistency = enable_with_consistency(
            provider_id,
            dataset=cast(DatasetId, dataset),
            market=market,
            interval=interval,
        )
    except Exception as exc:
        return f"启用失败：{exc}"
    if consistency is not None:
        status = str(consistency.get("status") or "OK")
        summary = str(consistency.get("rule_summary") or "")
        return f"已启用 {key} → {provider_id}（30m/日线一致性 {status}：{summary}）"
    return f"已启用 {key} → {provider_id}"


def connect_from_form(provider_id: str) -> str:
    """Run the shared preflight/rebase/enable/append-sync switch from the page."""
    from quantide.service.provider_switch import (
        clear_preview_cache,
        connect_provider,
    )

    try:
        record = connect_provider(provider_id)
    except Exception as exc:
        return f"接入失败：{exc}"
    finally:
        clear_preview_cache()
    if record.get("status") != "succeeded":
        message = f"接入失败：{record.get('error') or '未知原因'}"
        if record.get("rolled_back"):
            message += "；已回滚已写入的注册表与复权因子"
        return message
    factor = record.get("factor_rebase")
    assets = factor.get("assets") if isinstance(factor, dict) else []
    keys = record.get("enabled_keys") or []
    message = f"已接入 {provider_id}：启用 {len(keys)} 个切片"
    if assets:
        message += f"，换算 {len(assets)} 个资产的复权因子"
    sync = record.get("sync_task")
    if isinstance(sync, dict) and sync.get("task_id"):
        message += f"，同步任务 {sync['task_id']}"
    return message + "。"
