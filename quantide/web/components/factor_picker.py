"""Shared tabbed factor picker for backtests and factor combinations.

The picker keeps every group in the DOM so switching tabs never loses a
selection.  Each group (and the whole picker) reports how many factors are
currently selected, and the manual area can be disabled while a saved
combination drives the factor set.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable
from typing import Any

from fasthtml.common import Button, Div, Input, Label, P, Script, Span
from loguru import logger

from quantide.factors.registry import (
    EXTERNAL_GROUP,
    allowed_factor_intervals,
    feature_docs,
    feature_groups,
)
from quantide.service.factor_audit import (
    WindTunnelBadgeView,
    factor_wind_tunnel_badges,
)

# Display-path degradation covers record files that cannot be read or parsed.
# The execution gate keeps calling ``factor_wind_tunnel_badge`` directly so an
# unknown badge state is still a hard refusal there.
_RECORD_READ_ERRORS = (OSError, ValueError, TypeError)

PICKER_SCRIPT = """
(function () {
  function pickerFor(element) {
    return element ? element.closest('[data-factor-picker]') : null;
  }
  function updateCounts(picker) {
    if (!picker) { return; }
    var total = 0;
    var panels = picker.querySelectorAll('[data-factor-group]');
    for (var i = 0; i < panels.length; i++) {
      var panel = panels[i];
      var count = panel.querySelectorAll('input[type="checkbox"]:checked').length;
      total += count;
      var badge = picker.querySelector(
        '[data-factor-count="' + panel.getAttribute('data-factor-group') + '"]'
      );
      if (badge) { badge.textContent = String(count); }
    }
    var totalBadge = picker.querySelector('[data-factor-total]');
    if (totalBadge) { totalBadge.textContent = String(total); }
  }
  function selectedCount(picker) {
    if (!picker) { return 0; }
    return picker.querySelectorAll('input[type="checkbox"]:checked').length;
  }
  function presetSelected(picker) {
    var select = picker.querySelector('select[data-factor-preset]');
    return Boolean(select && select.value);
  }
  function hasSelection(picker) {
    return presetSelected(picker) || selectedCount(picker) > 0;
  }
  function clearError(picker) {
    var error = picker ? picker.querySelector('[data-factor-error]') : null;
    if (error) { error.textContent = ''; error.hidden = true; }
  }
  function syncPresetState(picker) {
    if (!picker) { return; }
    var locked = presetSelected(picker);
    var boxes = picker.querySelectorAll('input[type="checkbox"]');
    if (locked) {
      picker.dataset.manualSelection = JSON.stringify(
        Array.prototype.map.call(
          Array.prototype.filter.call(boxes, function (box) { return box.checked; }),
          function (box) { return box.value; }
        )
      );
    } else if (picker.dataset.manualSelection) {
      var restore = new Set(JSON.parse(picker.dataset.manualSelection));
      for (var r = 0; r < boxes.length; r++) {
        boxes[r].checked = restore.has(boxes[r].value);
      }
      delete picker.dataset.manualSelection;
    }
    for (var i = 0; i < boxes.length; i++) {
      var box = boxes[i];
      if (locked) {
        box.checked = false;
        box.disabled = true;
      } else if (box.getAttribute('data-blocked') !== '1') {
        box.disabled = false;
      }
    }
    var hint = picker.querySelector('[data-factor-locked-hint]');
    if (hint) { hint.hidden = !locked; }
    if (hasSelection(picker)) { clearError(picker); }
    updateCounts(picker);
  }
  window.qFactorPickerTab = function (button) {
    var picker = pickerFor(button);
    if (!picker) { return; }
    var group = button.getAttribute('data-factor-tab');
    var tabs = picker.querySelectorAll('[data-factor-tab]');
    for (var i = 0; i < tabs.length; i++) {
      tabs[i].setAttribute('aria-selected', String(tabs[i] === button));
    }
    var panels = picker.querySelectorAll('[data-factor-group]');
    for (var j = 0; j < panels.length; j++) {
      panels[j].hidden = panels[j].getAttribute('data-factor-group') !== group;
    }
  };
  window.qFactorPickerChanged = function (input) {
    var picker = pickerFor(input);
    updateCounts(picker);
    // A stale "请选择…" message must disappear as soon as the requirement is met.
    if (hasSelection(picker)) { clearError(picker); }
  };
  window.qFactorPickerPreset = function (select) {
    syncPresetState(pickerFor(select));
  };
  window.qFactorPickerValidate = function (picker, message) {
    if (!picker) { return true; }
    if (hasSelection(picker)) { clearError(picker); return true; }
    var error = picker.querySelector('[data-factor-error]');
    if (error) {
      error.textContent = message || '请选择一个因子组合，或至少勾选一个因子。';
      error.hidden = false;
      error.scrollIntoView({ block: 'nearest' });
    }
    return false;
  };
})();
"""


def _factor_choice(
    name: str,
    doc: str,
    field: str,
    *,
    selected: bool = False,
    badge: WindTunnelBadgeView | None = None,
) -> tuple[Any, bool]:
    blocked = badge is not None and badge.badge_status == "FAIL"
    is_checked = selected and not blocked
    # ``badge is None`` means the record store could not be read: show the
    # status as unknown instead of guessing, and never treat it as a pass.
    status = badge.badge_status if badge is not None else "UNKNOWN"
    node = Label(
        Input(
            type="checkbox",
            name=field,
            value=name,
            data_factor_id=name,
            data_blocked="1" if blocked else "0",
            checked=is_checked,
            disabled=blocked,
            onchange="qFactorPickerChanged(this)",
            cls="checkbox checkbox-sm",
        ),
        Span(name, cls="break-all"),
        Span("风洞未通过，已阻断", cls="text-red-700") if blocked else None,
        Span("验证状态未知", cls="text-amber-700") if badge is None else None,
        title=doc,
        data_wind_tunnel=status,
        cls=(
            "flex items-center gap-2 py-0.5 text-xs "
            + ("cursor-not-allowed text-red-700" if blocked else "cursor-pointer")
        ),
    )
    return node, is_checked


def _badge_views(names: Iterable[str]) -> dict[str, WindTunnelBadgeView] | None:
    """Resolve every factor badge with one record read; ``None`` when unreadable.

    Only expected read/parse failures degrade a display page.  The execution
    gate (``resolve_feature_selection``) keeps raising on the same input.
    """
    try:
        return factor_wind_tunnel_badges(names)
    except _RECORD_READ_ERRORS as exc:
        logger.warning(
            "因子风洞记录读取失败，因子选择器降级为不显示验证状态（{}）",
            type(exc).__name__,
        )
        return None


def _corrupt_notice() -> Any:
    """Inline banner shown when the record store could not be read."""
    return P(
        "因子风洞记录损坏，无法显示验证状态；修复记录前请勿依赖徽章判断。",
        data_factor_corrupt="1",
        role="status",
        cls="mb-2 rounded border border-amber-300 bg-amber-50 px-2 py-1 text-xs text-amber-800",
    )


def _group_tab(group: str, index: int, count: int = 0) -> Any:
    return Button(
        Span(group),
        Span(
            str(count),
            data_factor_count=group,
            cls="ml-1 rounded bg-gray-100 px-1 text-[10px] text-gray-600",
        ),
        type="button",
        role="tab",
        data_factor_tab=group,
        aria_selected=str(index == 0).lower(),
        onclick="qFactorPickerTab(this)",
        cls="q-tab",
    )


def _picker_groups(interval: str) -> OrderedDict[str, list[str]]:
    """Collect groups for ``interval`` plus allowed coarser intervals (D-40)."""
    allowed = allowed_factor_intervals(interval)
    if allowed == {interval}:
        return feature_groups(interval)
    merged: OrderedDict[str, list[str]] = OrderedDict()
    coarser = [name for name in ("1d", "1M") if name in allowed and name != interval]
    for current in (interval, *coarser):
        for group, names in feature_groups(current).items():
            bucket = merged.setdefault(group, [])
            for name in names:
                if name not in bucket:
                    bucket.append(name)
    return merged


def _build_group_panels(
    groups: OrderedDict[str, list[str]],
    field: str,
    selected_set: set[str],
    badges: dict[str, WindTunnelBadgeView] | None,
) -> tuple[list[Any], list[Any], int]:
    """Render tab buttons and grid panels for each factor group."""
    order = [EXTERNAL_GROUP, *(name for name in groups if name != EXTERNAL_GROUP)]
    docs = feature_docs()
    tabs: list[Any] = []
    panels: list[Any] = []
    total_selected = 0
    for i, group in enumerate(order):
        choices = [
            _factor_choice(
                name,
                docs.get(name, ""),
                field,
                selected=name in selected_set,
                badge=None if badges is None else badges.get(name),
            )
            for name in groups.get(group, [])
        ]
        group_count = sum(1 for _, checked in choices if checked)
        total_selected += group_count
        tabs.append(_group_tab(group, i, group_count))
        body = (
            Div(
                *(node for node, _ in choices),
                cls="grid grid-cols-1 sm:grid-cols-2 gap-x-3",
            )
            if choices
            else P("暂无自定义因子", cls="text-sm text-gray-500")
        )
        panels.append(Div(body, data_factor_group=group, role="tabpanel", hidden=i != 0))
    return tabs, panels, total_selected


def factor_picker(
    interval: str,
    *,
    field: str,
    preset_select: Any = None,
    heading: str = "选择因子",
    selected: Iterable[str] = (),
) -> Any:
    """Render grouped factor tabs; ``preset_select`` links an optional combination.

    Args:
        interval: Bar interval whose factors should be offered.
        field: Checkbox ``name`` used when the surrounding form is submitted.
        preset_select: Optional ``select`` element rendered above the tabs; when
            it holds a value the manual checkboxes are disabled.
        heading: Heading text shown with the inline selected-factor count.
        selected: Optional factor IDs to pre-check on initial render.

    Returns:
        A ``Div`` carrying the picker data attributes and its client script.
    """
    selected_set = {str(item) for item in (selected or ())}
    groups = _picker_groups(interval)
    names = [name for group_names in groups.values() for name in group_names]
    badges = _badge_views(names)
    tabs, panels, total_selected = _build_group_panels(groups, field, selected_set, badges)
    return Div(
        preset_select,
        Div(
            Span(heading, cls="text-sm font-semibold text-gray-600"),
            Span("（已选择 ", cls="ml-1 text-xs text-gray-500"),
            Span(
                str(total_selected),
                data_factor_total="1",
                cls="font-semibold text-gray-900 text-xs",
            ),
            Span(" 个因子）", cls="text-xs text-gray-500"),
            cls="mb-2 flex items-center",
        ),
        *([_corrupt_notice()] if badges is None else []),
        Div(
            *tabs,
            role="tablist",
            aria_label="因子组",
            cls="flex flex-wrap border-b border-gray-200 mb-3 gap-1",
        ),
        P(
            "已选择因子组合，手选因子已禁用；切回「不使用组合」可恢复手选。",
            data_factor_locked_hint="1",
            hidden=True,
            cls="mb-1 text-xs text-amber-700",
        ),
        *panels,
        P("", data_factor_error="1", hidden=True, cls="mt-2 text-xs text-red-600"),
        Script(PICKER_SCRIPT),
        data_factor_picker="1",
    )


__all__ = ["PICKER_SCRIPT", "factor_picker"]
