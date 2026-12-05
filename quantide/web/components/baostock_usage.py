"""Shared BaoStock local-usage and 30-minute background-status notices.

The usage notice is a *local observation* only. BaoStock has no public quota
endpoint, so the remote remaining budget is explicitly reported as not
displayable rather than estimated or invented.

The background notice reports the optional 30-minute download separately from
the core initialization: a finished core run must never be presented as a
finished 30-minute download.
"""

from __future__ import annotations

from typing import Any

from fasthtml.common import Div, P, Small

_SCOPE = {
    "all_shsz": "全部沪深标的（北交所分钟线不在覆盖内）",
    "example_pool": "示例标的",
}


def baostock_usage_notice(*, notice_id: str | None = None) -> Any:
    """Render the read-only local BaoStock usage notice.

    Never raises: an unreadable record degrades to an explanatory line.
    """
    from quantide.service.baostock_usage import BaostockUsage, read_local_usage, usage_lines

    try:
        usage = read_local_usage()
    except Exception:  # pragma: no cover - defence in depth for a page render
        usage = BaostockUsage(state="unreadable", used_today=None)
    headline, detail = usage_lines(usage)
    return Div(
        P(headline, cls="text-sm font-medium text-gray-700"),
        Small(detail, cls="block text-xs text-gray-500"),
        id=notice_id,
        cls="mt-2 rounded border border-gray-200 bg-gray-50 px-3 py-2",
    )


def minute30_background_notice(*, notice_id: str = "minute30-background-notice") -> Any:
    """Render the optional 30-minute background job state plus local usage.

    Returns ``None`` when no 30-minute download was requested. While the job is
    still running the text says so explicitly and never reports completion.
    """
    from quantide.web.pages.wizard_sync import minute30_status_payload

    try:
        payload = minute30_status_payload()
    except Exception:  # pragma: no cover - defence in depth for a page render
        return None
    mode = payload["mode"]
    if mode not in _SCOPE:
        return None
    if payload["error"]:
        state_text = f"后台下载未完成：{payload['error']}"
        tone = "border-amber-200 bg-amber-50 text-amber-800"
    elif payload["done"]:
        state_text = "后台下载已完成"
        tone = "border-emerald-200 bg-emerald-50 text-emerald-700"
    elif payload["running"]:
        state_text = (
            f"正在后台下载（{payload['progress']}%），可继续使用系统；"
            "主初始化完成不代表该后台下载已完成。"
        )
        tone = "border-sky-200 bg-sky-50 text-sky-800"
    else:
        state_text = "后台下载尚未开始"
        tone = "border-gray-200 bg-gray-50 text-gray-700"
    return Div(
        P(f"30 分钟线（{_SCOPE[mode]}）：{state_text}", cls="text-sm font-medium"),
        baostock_usage_notice(notice_id=f"{notice_id}-usage"),
        cls=f"mt-4 rounded-lg border px-4 py-3 {tone}",
        id=notice_id,
    )
