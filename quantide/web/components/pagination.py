"""Shared compact pagination control for report tables.

The control keeps the caller's tab and filter fields in both page links and the
jump form, uses the design-system button/input sizes, and wraps on narrow
screens instead of pushing the summary and page controls together.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from fasthtml.common import A, Button, Div, Form, Input, Span

#: Number of page-number buttons shown around the current page.
_PAGE_WINDOW_RADIUS = 2


def split_into_groups(rows: Sequence[Mapping[str, Any]], group_key: str) -> list[list[Any]]:
    """Split ordered rows into day groups without reordering or dropping rows."""
    groups: dict[Any, list[Any]] = {}
    order: list[Any] = []
    for row in rows:
        key = row.get(group_key)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(row)
    return [groups[key] for key in order]


def paginate_groups(
    rows: Sequence[Mapping[str, Any]],
    page: int,
    *,
    group_key: str,
    page_size: int,
) -> tuple[list[Any], int, int, int]:
    """Paginate rows by whole groups so one group never spans two pages.

    Args:
        rows: Ordered rows carrying ``group_key`` (for positions: ``dt``).
        page: Requested page, clamped into the valid range.
        group_key: Field identifying one group (one trading day).
        page_size: Maximum number of groups per page.

    Returns:
        tuple: (flattened rows of the page, current page, total pages, total groups).
    """
    groups = split_into_groups(rows, group_key)
    total_groups = len(groups)
    page_size = max(1, int(page_size))
    total_pages = max(1, (total_groups + page_size - 1) // page_size)
    current = max(1, min(int(page or 1), total_pages))
    selected = groups[(current - 1) * page_size : current * page_size]
    return [row for group in selected for row in group], current, total_pages, total_groups


def _window_pages(page: int, total_pages: int) -> range:
    start = max(1, page - _PAGE_WINDOW_RADIUS)
    end = min(total_pages, start + _PAGE_WINDOW_RADIUS * 2)
    start = max(1, end - _PAGE_WINDOW_RADIUS * 2)
    return range(start, end + 1)


def _page_links(page: int, total_pages: int, url: Callable[[int], str]) -> list[Any]:
    links: list[Any] = []
    for number in _window_pages(page, total_pages):
        if number == page:
            links.append(
                Span(
                    str(number),
                    cls="q-page-link q-page-link--active",
                    aria_current="page",
                )
            )
        else:
            links.append(
                A(
                    str(number),
                    href=url(number),
                    cls="q-page-link",
                    aria_label=f"第 {number} 页",
                )
            )
    return links


def _step_link(
    label: str,
    target: int,
    *,
    url: Callable[[int], str],
    disabled: bool,
    rel: str,
) -> Any:
    if disabled:
        return Span(label, cls="q-page-link q-page-link--disabled", aria_disabled="true")
    return A(label, href=url(target), cls="q-page-link", rel=rel, aria_label=label)


def _jump_form(
    action: str,
    page: int,
    total_pages: int,
    hidden_fields: Sequence[tuple[str, str]],
) -> Any:
    return Form(
        *[Input(type="hidden", name=name, value=value) for name, value in hidden_fields],
        Input(
            type="number",
            name="page",
            value=str(page),
            min="1",
            max=str(total_pages),
            inputmode="numeric",
            aria_label="页码",
            cls="q-input q-input--sm q-page-jump__input",
        ),
        Button("跳转", type="submit", cls="q-btn q-btn--sm"),
        action=action,
        method="get",
        enctype="application/x-www-form-urlencoded",
        cls="q-pagination__jump",
        aria_label="跳转到指定页",
    )


def PaginationBar(
    *,
    page: int,
    total_pages: int,
    summary: Any,
    url: Callable[[int], str],
    jump_action: str | None = None,
    hidden_fields: Sequence[tuple[str, str]] = (),
    aria_label: str = "分页",
) -> Any:
    """Render one compact pagination bar for a report table.

    Args:
        page: Current page (clamped to the valid range).
        total_pages: Number of pages; at least one.
        summary: Summary text or element rendered before the controls.
        url: Build the href for a target page, preserving tab and filters.
        jump_action: Form action used by the jump control; omit to hide it.
        hidden_fields: Tab/filter fields carried by the jump form.
        aria_label: Accessible name for the pagination landmark.

    Returns:
        A navigation Div with summary, jump form and page buttons.
    """
    total_pages = max(1, int(total_pages))
    page = max(1, min(int(page), total_pages))
    controls: list[Any] = []
    if jump_action:
        controls.append(_jump_form(jump_action, page, total_pages, hidden_fields))
    controls.append(
        Div(
            _step_link("上一页", page - 1, url=url, disabled=page <= 1, rel="prev"),
            *_page_links(page, total_pages, url),
            _step_link("下一页", page + 1, url=url, disabled=page >= total_pages, rel="next"),
            cls="q-pagination__pages",
        )
    )
    return Div(
        Span(summary, cls="q-pagination__summary"),
        Div(*controls, cls="q-pagination__controls"),
        cls="q-pagination",
        role="navigation",
        aria_label=aria_label,
    )
