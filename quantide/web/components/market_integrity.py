"""Common overview, controls and results for local daily and intraday checks."""

from collections.abc import Sequence
from typing import Any

from fasthtml.common import H3, A, Button, Div, Form, Input, Label, P, Span, Style

from quantide.data.stores.base import ParquetStorage

TABS = (("overview", "概要"), ("verify", "数据校验"), ("update", "手动补全"))
_FORM_STYLE = """
.integrity-panel {container-type:inline-size;}
.integrity-fields {
  display:grid; grid-template-columns:minmax(12rem,1fr) 10rem 10rem max-content;
  align-items:end; gap:1rem; margin:0;
}
.integrity-fields.with-scope {
  grid-template-columns:10rem minmax(12rem,1fr) 10rem 10rem max-content;
}
.integrity-fields label {display:grid; gap:4px; margin:0; min-width:0; font-size:14px;}
.integrity-fields .q-input {display:block; width:100%; min-width:0;}
.integrity-fields button.q-btn {width:max-content; justify-self:start; height:36px;}
.integrity-panel .htmx-indicator:not(.htmx-request) {display:none;}
@container (max-width: 53rem) {
  .integrity-fields.with-scope {grid-template-columns:repeat(2,minmax(0,1fr));}
}
@container (max-width: 42rem) {
  .integrity-fields {grid-template-columns:repeat(2,minmax(0,1fr));}
  .integrity-fields:not(.with-scope) label:first-child {grid-column:1/-1;}
}
@container (max-width: 22rem) {
  .integrity-fields, .integrity-fields.with-scope {grid-template-columns:minmax(0,1fr);}
}
"""


def metrics(values: Sequence[tuple[str, str]], *, stale: bool = False) -> Any:
    return Div(
        *(
            Div(
                P(label, cls="text-sm text-gray-500"),
                P(
                    value,
                    cls="text-xl font-semibold" + (" text-red-600" if stale and i == 1 else ""),
                ),
                cls="p-4 bg-gray-50 rounded-lg",
            )
            for i, (label, value) in enumerate(values)
        ),
        cls="grid gap-4 integrity-metrics",
        style="grid-template-columns:repeat(auto-fit,minmax(min(100%,10rem),1fr))",
    )


def overview(
    name: str,
    store: ParquetStorage | None,
    note: Any,
    verify: str,
    browse: str,
    *,
    stale: bool = False,
) -> Any:
    first = store.start if store is not None else None
    last = store.end if store is not None else None
    size = store.storage_bytes if store is not None else 0
    usage = f"{size / 1024**3:.2f} GB" if size >= 1024**3 else f"{size / 1024**2:.2f} MB"
    return Div(
        H3(f"{name}数据状态", cls="text-xl font-semibold"),
        metrics(
            [
                ("数据起始日期", str(first or "--")),
                ("数据结束日期", str(last or "--")),
                ("数据天数", f"{store.total_dates if store is not None else 0} 天"),
                ("存储占用", usage),
            ],
            stale=stale,
        ),
        note,
        Div(
            A("校验完整性", href=verify, cls="q-btn"),
            A("浏览行情数据", href=browse, cls="q-btn"),
            cls="flex flex-wrap gap-3",
        ),
        cls="space-y-5",
    )


def date_fields(start: str, end: str) -> tuple[Any, ...]:
    return tuple(
        Label(text, Input(name=key, type="date", value=value, required=True, cls="q-input"))
        for text, key, value in (("开始日期", "start_date", start), ("结束日期", "end_date", end))
    )


def panel(title: str, body: Any, *details: Any) -> Any:
    return Div(
        Style(_FORM_STYLE),
        H3(title, cls="text-xl font-semibold mb-4"),
        Div(body, *details, cls="integrity-panel p-5 bg-white border rounded-lg space-y-3 mb-6"),
    )


def verification(
    start: str, end: str, assets: str, note: str, *, scope: Any = None, **attrs: Any
) -> Any:
    tip = (
        "最多 100 只，填写后优先于校验范围" if scope is not None else "留空校验证券列表中的全部证券"
    )
    result_id = "minute-result" if scope is not None else "verify-result"
    form = Form(
        scope,
        Label(
            "指定证券",
            Input(name="assets", value=assets, placeholder="600000.SH, 000001.SZ", cls="q-input"),
            title=tip,
        ),
        *date_fields(start, end),
        Button("校验完整性", type="submit", cls="q-btn q-btn--primary"),
        hx_target=f"#{result_id}",
        hx_indicator="#verify-spinner",
        hx_sync="this:replace",
        cls="integrity-fields" + (" with-scope" if scope is not None else ""),
        **attrs,
    )
    return Div(
        panel(
            "数据一致性校验",
            form,
            P(note, cls="text-sm text-gray-500"),
            Span(
                "正在校验本地数据…",
                id="verify-spinner",
                cls="htmx-indicator text-sm",
                role="status",
            ),
        ),
        Div(id=result_id, aria_live="polite"),
    )
