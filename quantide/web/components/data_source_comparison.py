"""Updatable data-source comparison document loader and modal viewer."""

from __future__ import annotations

import re
from importlib import resources
from pathlib import Path
from typing import Any

from fasthtml.common import (
    H2,
    H3,
    H4,
    A,
    Button,
    Code,
    Div,
    Li,
    Ol,
    P,
    Span,
    Strong,
    Table,
    Tbody,
    Td,
    Th,
    Thead,
    Tr,
    Ul,
)

_DOC_FILENAME = "data-source-comparison.md"
_INLINE_TOKEN_RE = re.compile(r"(\[([^\]]+)\]\((https?://[^)\s]+)\)|\*\*([^*]+)\*\*|`([^`]+)`)")
_TABLE_DIVIDER_RE = re.compile(r"^\|?[\s:\-|]+\|?$")

SHORT_COMPARISON_TOOLTIP = (
    "不配置 Tushare 时由内置 BaoStock 免配置提供沪深日线与 30 分钟线，"
    "但会缺少历史涨跌停价、每日市值/换手、指数日线与成分权重及北交所标的；点击查看完整说明。"
)


def load_comparison_markdown(*, path: Path | None = None) -> str:
    """Read the packaged comparison Markdown document dynamically."""
    if path is not None:
        return path.read_text(encoding="utf-8")
    resource = resources.files("quantide.resources.docs").joinpath(_DOC_FILENAME)
    return resource.read_text(encoding="utf-8")


def _render_inline(text: str) -> list[Any]:
    parts: list[Any] = []
    pos = 0
    for match in _INLINE_TOKEN_RE.finditer(text):
        if match.start() > pos:
            parts.append(text[pos : match.start()])
        if match.group(2) is not None and match.group(3) is not None:
            parts.append(
                A(
                    match.group(2),
                    href=match.group(3),
                    target="_blank",
                    rel="noopener noreferrer",
                    cls="text-red-700 underline hover:text-red-900",
                )
            )
        elif match.group(4) is not None:
            parts.append(Strong(match.group(4), cls="font-semibold text-gray-900"))
        elif match.group(5) is not None:
            parts.append(
                Code(
                    match.group(5),
                    cls="rounded bg-gray-100 px-1 py-0.5 text-xs font-mono text-gray-800",
                )
            )
        pos = match.end()
    if pos < len(text):
        parts.append(text[pos:])
    return parts or [text]


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _consume_table(lines: list[str], start: int) -> tuple[Any, int]:
    headers = _split_table_row(lines[start])
    idx = start + 2  # skip header + divider
    body_rows: list[Any] = []
    while idx < len(lines) and "|" in lines[idx] and lines[idx].strip():
        cells = _split_table_row(lines[idx])
        body_rows.append(
            Tr(
                *(
                    Td(*_render_inline(cell), cls="border-b border-gray-100 px-3 py-2 align-top")
                    for cell in cells
                )
            )
        )
        idx += 1
    table = Div(
        Table(
            Thead(
                Tr(
                    *(
                        Th(
                            *_render_inline(col),
                            cls=(
                                "border-b border-gray-200 bg-gray-50 px-3 py-2 "
                                "text-left font-semibold text-gray-700"
                            ),
                        )
                        for col in headers
                    )
                )
            ),
            Tbody(*body_rows),
            cls="w-full border-collapse text-xs text-gray-700",
        ),
        cls="my-3 overflow-x-auto rounded border border-gray-200",
    )
    return table, idx


def _consume_list(lines: list[str], start: int, *, ordered: bool) -> tuple[Any, int]:
    pattern = re.compile(r"^\s*\d+\.\s+(.*)$") if ordered else re.compile(r"^\s*-\s+(.*)$")
    items: list[Any] = []
    idx = start
    while idx < len(lines):
        match = pattern.match(lines[idx])
        if not match:
            break
        items.append(Li(*_render_inline(match.group(1)), cls="leading-relaxed"))
        idx += 1
    if ordered:
        return Ol(*items, cls="my-2 list-decimal space-y-1.5 pl-5 text-sm text-gray-700"), idx
    return Ul(*items, cls="my-2 list-disc space-y-1.5 pl-5 text-sm text-gray-700"), idx


def _parse_heading(stripped: str) -> Any | None:
    if stripped.startswith("# "):
        return H2(stripped[2:].strip(), cls="mb-3 text-lg font-semibold text-gray-900")
    if stripped.startswith("## "):
        return H3(stripped[3:].strip(), cls="mt-4 mb-2 text-base font-semibold text-gray-900")
    if stripped.startswith("### "):
        return H4(stripped[4:].strip(), cls="mt-3 mb-1 text-sm font-semibold text-gray-800")
    return None


def _is_block_start(stripped: str) -> bool:
    return (
        not stripped
        or stripped.startswith("#")
        or stripped.startswith("- ")
        or bool(re.match(r"^\d+\.\s+", stripped))
        or "|" in stripped
    )


def _consume_paragraph(lines: list[str], start: int) -> tuple[Any, int]:
    para_lines = [lines[start].strip()]
    idx = start + 1
    while idx < len(lines) and not _is_block_start(lines[idx].strip()):
        para_lines.append(lines[idx].strip())
        idx += 1
    node = P(
        *_render_inline(" ".join(para_lines)),
        cls="my-2 text-sm leading-relaxed text-gray-700",
    )
    return node, idx


def _is_table_start(lines: list[str], idx: int) -> bool:
    return (
        "|" in lines[idx]
        and idx + 1 < len(lines)
        and bool(_TABLE_DIVIDER_RE.match(lines[idx + 1].strip()))
    )


def render_markdown_nodes(markdown_text: str) -> list[Any]:
    """Convert structured Markdown (headings, tables, lists, paragraphs) into FastHTML nodes."""
    lines = markdown_text.splitlines()
    nodes: list[Any] = []
    idx = 0
    while idx < len(lines):
        stripped = lines[idx].strip()
        if not stripped:
            idx += 1
            continue
        heading = _parse_heading(stripped)
        if heading is not None:
            nodes.append(heading)
            idx += 1
        elif _is_table_start(lines, idx):
            table, idx = _consume_table(lines, idx)
            nodes.append(table)
        elif stripped.startswith("- "):
            listing, idx = _consume_list(lines, idx, ordered=False)
            nodes.append(listing)
        elif re.match(r"^\d+\.\s+", stripped):
            listing, idx = _consume_list(lines, idx, ordered=True)
            nodes.append(listing)
        else:
            para, idx = _consume_paragraph(lines, idx)
            nodes.append(para)
    return nodes


def tushare_homepage_link(label: str = "Tushare Pro") -> Any:
    """Render the shared external link to Tushare Pro's official website."""
    return A(
        label,
        href="https://tushare.pro",
        target="_blank",
        rel="noopener noreferrer",
        cls="text-red-700 underline hover:text-red-900",
    )


def data_source_comparison_trigger(
    endpoint: str,
    *,
    label: str = "数据源差异",
    target_id: str = "data-source-comparison-modal-host",
) -> Any:
    """Render a clickable trigger (with hover tooltip) that loads the full comparison doc."""
    return Span(
        Button(
            label,
            type="button",
            title=SHORT_COMPARISON_TOOLTIP,
            hx_get=endpoint,
            hx_target=f"#{target_id}",
            hx_swap="innerHTML",
            cls=(
                "inline-flex items-center text-sm font-medium text-red-700 underline "
                "hover:text-red-900 cursor-pointer bg-transparent border-0 p-0"
            ),
            data_comparison_trigger="1",
        ),
        Span(id=target_id),
        cls="inline",
    )


def data_source_comparison_modal(
    *,
    markdown_text: str | None = None,
    target_id: str = "data-source-comparison-modal-host",
) -> Any:
    """Render the overlay modal containing the rendered comparison document."""
    text = markdown_text if markdown_text is not None else load_comparison_markdown()
    close_js = f"document.getElementById('{target_id}').innerHTML = '';"
    return Div(
        Div(
            Div(
                Div(
                    Span("数据源差异说明", cls="text-base font-semibold text-gray-900"),
                    Button(
                        "关闭",
                        type="button",
                        onclick=close_js,
                        cls=(
                            "rounded border border-gray-300 bg-white px-3 py-1 text-xs "
                            "text-gray-700 hover:bg-gray-50 cursor-pointer"
                        ),
                    ),
                    cls="flex items-center justify-between border-b border-gray-200 px-5 py-3",
                ),
                Div(
                    *render_markdown_nodes(text),
                    cls="max-h-[75vh] overflow-y-auto px-5 py-4",
                ),
                cls="w-full max-w-3xl rounded-lg bg-white shadow-xl border border-gray-200",
            ),
            cls="fixed inset-0 bg-black/50 z-50 flex items-center justify-center p-4",
            onclick=f"if (event.target === this) {{ {close_js} }}",
            role="dialog",
            aria_modal="true",
            aria_label="数据源差异说明",
            data_comparison_modal="1",
        ),
        id="data-source-comparison-dialog",
    )


__all__ = [
    "SHORT_COMPARISON_TOOLTIP",
    "data_source_comparison_modal",
    "data_source_comparison_trigger",
    "load_comparison_markdown",
    "render_markdown_nodes",
    "tushare_homepage_link",
]
