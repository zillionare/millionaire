"""Factor combination management and ablation comparison pages.

The page keeps two kinds of rows in one table:

* read-only built-in examples, which carry an ``示例`` badge and can only be
  copied into a user combination;
* user combinations, which can be edited and deleted.

Creating a combination uses a two-step wizard: factors first (must be
non-empty), then the generated-but-editable ID and the display name.  The
combination deliberately does not bind a training label; a backtest takes its
label from the first step of the backtest wizard.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import math
import secrets
from typing import Any

from fasthtml.common import (
    H1,
    H2,
    H3,
    A,
    Button,
    Div,
    Form,
    Input,
    Label,
    NotStr,
    Option,
    P,
    Script,
    Select,
    Span,
    Table,
    Tbody,
    Td,
    Th,
    Thead,
    Tr,
)
from starlette.requests import Request
from starlette.responses import RedirectResponse

from quantide.service.factor_presets import (
    DEFAULT_STRATEGY_ID,
    EXAMPLE_PRESETS,
    FactorPreset,
    copy_example_preset,
    create_factor_combination,
    delete_preset,
    example_presets,
    list_presets,
    preset_updated_at,
    save_preset,
    strategy_interval,
    update_factor_combination,
)
from quantide.service.research_backtest import AblationStudySpec, run_ablation
from quantide.web.components.factor_picker import factor_picker
from quantide.web.layouts.main import MainLayout
from quantide.web.pages.strategy_routes import rt
from quantide.web.session_data import SessionData

_WIZARD_SCRIPT = """
(function () {
  function comboRoot() { return document.getElementById('factor-combination-dialog'); }
  function showStep(step) {
    var root = comboRoot();
    if (!root) { return; }
    var panels = root.querySelectorAll('[data-combo-step]');
    for (var i = 0; i < panels.length; i++) {
      panels[i].hidden = panels[i].getAttribute('data-combo-step') !== String(step);
    }
    var controls = root.querySelectorAll('[data-combo-show]');
    for (var j = 0; j < controls.length; j++) {
      controls[j].hidden = controls[j].getAttribute('data-combo-show') !== String(step);
    }
  }
  window.showFactorCombinationStep = showStep;
  window.openFactorCombination = function () {
    var root = comboRoot();
    if (!root) { return; }
    showStep(1);
    var error = root.querySelector('[data-combo-error]');
    if (error) { error.hidden = true; }
    root.hidden = false;
  };
  window.closeFactorCombination = function () {
    var root = comboRoot();
    if (!root) { return; }
    root.hidden = true;
    if (root.hasAttribute('data-editing')) { location.replace('/strategy/presets'); }
  };
  window.factorCombinationNext = function () {
    var root = comboRoot();
    if (!root) { return; }
    var picker = root.querySelector('[data-factor-picker]');
    if (!window.qFactorPickerValidate(picker)) { return; }
    var idInput = root.querySelector('input[name="preset_id"]');
    var nameInput = root.querySelector('input[name="name"]');
    if (idInput && !idInput.value) {
      var stamp = new Date();
      function pad(value) { return String(value).padStart(2, '0'); }
      idInput.value = 'combo_' + stamp.getFullYear() + pad(stamp.getMonth() + 1) +
        pad(stamp.getDate()) + '_' + pad(stamp.getHours()) + pad(stamp.getMinutes()) +
        pad(stamp.getSeconds());
    }
    showStep(2);
    if (nameInput) { nameInput.focus(); }
  };
  window.factorCombinationSubmit = function (form) {
    var root = form && form.closest
      ? form.closest('#factor-combination-dialog')
      : comboRoot();
    if (!root) { return true; }
    var picker = root.querySelector('[data-factor-picker]');
    if (!window.qFactorPickerValidate(picker)) { showStep(1); return false; }
    var nameInput = root.querySelector('input[name="name"]');
    if (nameInput && !nameInput.value.trim()) {
      var error = root.querySelector('[data-combo-error]');
      if (error) { error.textContent = '请输入组合显示名称。'; error.hidden = false; }
      nameInput.focus();
      return false;
    }
    var submit = root.querySelector('button[type="submit"]');
    if (submit) { submit.disabled = true; submit.textContent = '保存中...'; }
    return true;
  };
  function syncComparison(form) {
    var select = form.elements.baseline;
    var strategy = select.selectedOptions[0].dataset.strategy;
    var count = 0;
    var available = 0;
    var boxes = form.querySelectorAll('input[name="variant"]');
    boxes.forEach(function (box) {
      var excluded = box.value === select.value || box.dataset.strategy !== strategy;
      box.parentElement.hidden = excluded;
      if (excluded) { box.checked = false; }
      else { available++; }
      if (box.checked) { count++; }
    });
    boxes.forEach(function (box) {
      box.disabled = box.parentElement.hidden || (!box.checked && count >= 5);
    });
    form.querySelector('button[type="submit"]').disabled = !count;
    form.querySelector('[data-no-peers]').hidden = available !== 0;
  }
  var comparison = document.getElementById('combo-compare');
  if (comparison) {
    comparison.addEventListener('change', function () { syncComparison(comparison); });
    syncComparison(comparison);
  }
  if (!window.__qFactorCombinationBound) {
    window.__qFactorCombinationBound = true;
    // 点击半透明遮罩背景关闭；点击卡片内部不关闭。
    document.addEventListener('click', function (event) {
      var target = event.target;
      if (target && target.id === 'factor-combination-dialog') {
        closeFactorCombination();
      }
    });
    document.addEventListener('keydown', function (event) {
      if (event.key !== 'Escape' && event.key !== 'Esc') { return; }
      var root = comboRoot();
      if (root && !root.hidden) { closeFactorCombination(); }
    });
  }
})();
"""

_DIALOG_STYLE = """
<style>
  .combo-table th, .combo-table td:nth-child(n+3) { white-space: nowrap; }
  .combo-table td:nth-child(-n+2) { overflow-wrap: anywhere; white-space: normal; }
  .combo-table th:first-child { width: 24%; }
  .combo-table th:nth-child(2) { width: 31%; }
  .combo-table td:nth-child(2) { min-width: 10rem; }
  .combo-table td:first-child { min-width: 9rem; }
  .combo-table form, .combo-table button, #combo-compare button { width: auto; margin: 0; }
  .combo-table .strategy-actions { display: flex; align-items: center; gap: 4px; }
  #combo-compare [hidden] { display: none !important; }
  #combo-compare label { margin: 0; font-size: 14px; }
  #combo-compare .q-input { margin: 4px 0 0; }
  #combo-compare select.q-input { max-width: 100%; width: 26rem; display: block; }
  #combo-compare button:disabled { cursor: not-allowed; opacity: .55; }
  /* 普通 Div 遮罩没有原生弹窗的 hidden 语义：``.q-modal-overlay`` 与按钮的
     display 规则都会覆盖 UA 的 [hidden]，这里统一强制隐藏。 */
  #factor-combination-dialog[hidden],
  #factor-combination-dialog [hidden] { display: none !important; }
  #factor-combination-dialog .combo-dialog__form {
    display: flex; flex-direction: column; flex: 1; min-height: 0; margin: 0;
  }
  #factor-combination-dialog .combo-dialog__body {
    flex: 1; min-height: 0; max-height: 62vh; overflow: auto; padding: 16px 20px;
  }
  #factor-combination-dialog .combo-dialog__footer {
    display: flex; justify-content: flex-end; gap: 8px;
    padding: 10px 20px; border-top: 1px solid var(--border);
  }
  /* PicoCSS 会把 type=submit 拉满整行；这里恢复设计系统的按钮宽度。 */
  #factor-combination-dialog .combo-dialog__footer button {
    width: auto; min-height: 36px; margin: 0;
  }
</style>
"""


def _layout(title: str) -> MainLayout:
    layout = MainLayout(title=title)
    layout.header_active = "策略"
    layout.sidebar_menu = [
        {"title": "策略列表", "url": "/strategy"},
        {"title": "因子组合与对比", "url": "/strategy/presets", "active": True},
    ]
    return layout


def _delete_form(preset_id: str) -> Any:
    """Danger-styled delete control: red text, red border, transparent background."""
    return Form(
        Button("删除", type="submit", cls="q-btn q-btn--sm q-btn--outline-brand"),
        method="post",
        action=f"/strategy/presets/{preset_id}/delete",
        onsubmit="return confirm('确定删除这个因子组合？');",
    )


def _example_actions(example_id: str) -> Any:
    return Form(
        Button("复制", type="submit", cls="q-btn q-btn--sm q-btn--ghost"),
        method="post",
        action=f"/strategy/presets/examples/{example_id}/save",
        cls="strategy-actions",
    )


def _example_rows() -> list[Any]:
    rows: list[Any] = []
    for example in example_presets():
        rows.append(
            Tr(
                Td(example.preset_id, cls="px-3 py-2 font-mono text-xs text-gray-500"),
                Td(
                    Span(example.name, cls="font-medium text-gray-900"),
                    Span(
                        "示例",
                        cls=(
                            "ml-2 rounded border border-gray-200 bg-gray-50 px-1.5 py-0.5 "
                            "text-[11px] text-gray-600"
                        ),
                    ),
                    title=example.description,
                    cls="px-3 py-2",
                ),
                Td(str(len(example.features)), cls="px-3 py-2 text-right"),
                Td("日线", cls="px-3 py-2 text-xs"),
                Td("只读", cls="px-3 py-2 text-xs text-gray-500"),
                Td(_example_actions(example.preset_id), cls="px-3 py-2"),
                cls="bg-gray-50/40",
            )
        )
    return rows


def _user_rows(presets: list[FactorPreset]) -> list[Any]:
    rows: list[Any] = []
    for preset in presets:
        updated = preset_updated_at(preset)
        period = {"1d": "日线", "30m": "30 分钟", "1M": "月线"}.get(
            preset.bar_interval, preset.bar_interval
        )
        rows.append(
            Tr(
                Td(preset.preset_id, cls="px-3 py-2 font-mono text-xs"),
                Td(preset.name, cls="px-3 py-2"),
                Td(str(len(preset.features)), cls="px-3 py-2 text-right"),
                Td(period, cls="px-3 py-2 text-xs"),
                Td(
                    updated.date().isoformat() if updated else "—",
                    title=preset.updated_at.replace("T", " "),
                    cls="px-3 py-2 text-xs text-gray-500",
                ),
                Td(
                    Div(
                        A(
                            "编辑",
                            href=f"/strategy/presets?edit={preset.preset_id}",
                            cls="q-btn q-btn--sm q-btn--ghost",
                        ),
                        _delete_form(preset.preset_id),
                        cls="strategy-actions",
                    ),
                    cls="px-3 py-2",
                ),
            )
        )
    return rows


def _combination_table(presets: list[FactorPreset]) -> Any:
    rows = [*_example_rows(), *_user_rows(presets)]
    body = (
        Tbody(*rows)
        if rows
        else Tbody(Tr(Td("暂无因子组合", colspan="6", cls="p-4 text-gray-500")))
    )
    return Table(
        Thead(
            Tr(
                Th("ID", cls="px-3 py-2"),
                Th("名称", cls="px-3 py-2"),
                Th("因子数", cls="px-3 py-2 text-right"),
                Th("周期", cls="px-3 py-2"),
                Th("更新", cls="px-3 py-2"),
                Th("操作", cls="px-3 py-2"),
            )
        ),
        body,
        cls="combo-table w-full text-left text-sm",
    )


def _new_combination_dialog(edit: FactorPreset | None = None) -> Any:
    """Two-step wizard: pick factors, then confirm the ID and display name.

    Uses the same ``.q-modal-overlay`` + ``.q-modal`` structure as the other
    strategy dialogs.  A native ``<dialog>`` would inherit PicoCSS's forced
    ``min-width/min-height: 100%`` flex row, which splits the wizard into two
    side-by-side columns floating on a translucent backdrop.
    """
    interval = edit.bar_interval if edit else strategy_interval(DEFAULT_STRATEGY_ID)
    title = f"编辑因子组合：{edit.name}" if edit else "新建因子组合"
    header = Div(
        H3(title, cls="text-base font-semibold"),
        Span("第 1 / 2 步：选择因子", data_combo_step="1", cls="ml-2 text-xs text-gray-500"),
        Span(
            "第 2 / 2 步：命名与确认",
            data_combo_step="2",
            hidden=True,
            cls="ml-2 text-xs text-gray-500",
        ),
        cls="q-modal__header flex items-center gap-2",
    )
    return Div(
        Div(
            header,
            Form(
                Div(
                    Div(
                        P(
                            "修改因子后，下一步可更改名称。保存不会改变已有的回测结果。"
                            if edit
                            else "至少选择一个因子。回测时再选择训练标签。",
                            cls="mb-2 text-xs text-gray-500",
                        ),
                        factor_picker(
                            interval, field="features", selected=edit.features if edit else ()
                        ),
                        data_combo_step="1",
                        cls="combo-dialog__body",
                    ),
                    Div(
                        Div(
                            Span("组合 ID", cls="text-sm font-medium text-gray-600 w-24 shrink-0"),
                            Input(
                                name="preset_id",
                                value=edit.preset_id if edit else "",
                                readonly=bool(edit),
                                placeholder="自动生成，可编辑",
                                pattern="[a-z0-9][a-z0-9_-]{1,63}",
                                cls="q-input w-full font-mono",
                            ),
                            cls="flex items-center gap-2 mb-2",
                        ),
                        P(
                            "编辑时组合 ID 保持不变。"
                            if edit
                            else "小写字母、数字、下划线或短横线，不能与内置示例重名。",
                            cls="ml-[6.5rem] mb-3 text-xs text-gray-500",
                        ),
                        Div(
                            Span("显示名称", cls="text-sm font-medium text-gray-600 w-24 shrink-0"),
                            Input(
                                name="name",
                                placeholder="例如：动量与反转",
                                cls="q-input w-full",
                                value=edit.name if edit else "",
                            ),
                            cls="flex items-center gap-2 mb-2",
                        ),
                        P("", data_combo_error="1", hidden=True, cls="mt-2 text-xs text-red-600"),
                        data_combo_step="2",
                        hidden=True,
                        cls="combo-dialog__body",
                    ),
                    Div(
                        Button(
                            "取消",
                            type="button",
                            cls="q-btn q-btn--ghost",
                            onclick="closeFactorCombination()",
                        ),
                        Button(
                            "上一步",
                            type="button",
                            cls="q-btn q-btn--ghost",
                            onclick="showFactorCombinationStep(1)",
                            data_combo_show="2",
                            hidden=True,
                        ),
                        Button(
                            "下一步：命名",
                            type="button",
                            cls="q-btn",
                            onclick="factorCombinationNext()",
                            data_combo_show="1",
                        ),
                        Button(
                            "保存组合",
                            type="submit",
                            cls="q-btn",
                            data_combo_show="2",
                            hidden=True,
                        ),
                        cls="combo-dialog__footer",
                    ),
                ),
                Input(type="hidden", name="revision", value=edit.compute_hash()) if edit else None,
                cls="combo-dialog__form",
                method="post",
                action=f"/strategy/presets/{edit.preset_id}/update"
                if edit
                else "/strategy/presets/create",
                onsubmit="return factorCombinationSubmit(this)",
            ),
            cls="q-modal max-w-3xl",
        ),
        id="factor-combination-dialog",
        cls="q-modal-overlay",
        hidden=not edit,
        data_editing="1" if edit else None,
        role="dialog",
        aria_modal="true",
        aria_label=title,
        data_q_self_managed="1",
    )


def _error_banner(message: str) -> Any:
    if not message:
        return None
    return Div(
        message,
        cls="mb-4 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700",
    )


def _ablation_form(presets: list[FactorPreset]) -> Any:
    from quantide.service.data_coverage import default_backtest_date_window

    choices = [
        (f"example:{item.preset_id}", f"{item.name}（示例）", DEFAULT_STRATEGY_ID)
        for item in example_presets()
    ] + [(item.preset_id, f"{item.name} · {item.preset_id}", item.strategy_id) for item in presets]
    options = [Option(name, value=key, data_strategy=strategy) for key, name, strategy in choices]
    boxes = [
        Label(
            Input(type="checkbox", name="variant", value=key, data_strategy=strategy),
            Span(name, cls="break-all"),
            cls="inline-flex items-center gap-1",
            hidden=i == 0,
        )
        for i, (key, name, strategy) in enumerate(choices)
    ]
    start, end, _ = default_backtest_date_window("1d")
    return Div(
        H2("组合回测对比", cls="text-lg font-semibold"),
        P(
            "想知道某个因子有没有帮助？复制一个示例，只去掉这个因子并保存。"
            "选择原示例作为基准，勾选副本，用相同的日期、本金和费用回测，比较年化收益和最大回撤。",
            cls="mt-1 text-sm text-gray-500",
        ),
        Form(
            Label("基准组合", Select(*options, name="baseline", cls="q-input")),
            P("对比组合（选 1 至 5 个）", cls="text-sm mt-4"),
            Div(*boxes, cls="flex flex-wrap gap-3 mt-1"),
            P(
                "没有使用相同策略的其他组合，请换一个基准组合。",
                data_no_peers="1",
                hidden=True,
                cls="text-sm text-gray-500",
            ),
            Div(
                Label(
                    "开始日期",
                    Input(name="start", type="date", value=start, required=True, cls="q-input"),
                ),
                Label(
                    "结束日期",
                    Input(name="end", type="date", value=end, required=True, cls="q-input"),
                ),
                Label(
                    "初始本金（元）",
                    Input(
                        name="principal",
                        type="number",
                        min="0.01",
                        step="0.01",
                        value="1000000",
                        required=True,
                        cls="q-input",
                    ),
                ),
                Button("运行对比回测", type="submit", cls="q-btn", disabled=True),
                cls="mt-4 flex flex-wrap items-end gap-3",
            ),
            id="combo-compare",
            method="post",
            action="/strategy/presets/ablation/run",
            onsubmit="var b=this.querySelector('button'); b.disabled=true;b.textContent='回测中…';",
            cls="mt-4",
        ),
        cls="rounded-xl border border-gray-100 bg-white p-4 shadow-sm",
    )


@rt("/presets")
def preset_index(req: Request, session: SessionData) -> Any:
    query = getattr(req, "query_params", {}) or {}
    error = str(query.get("error") or "")
    presets = list_presets()
    edit_id = query.get("edit")
    edit = next((item for item in presets if item.preset_id == edit_id), None)
    if edit_id and not edit:
        error = "未找到可编辑的组合，请刷新后重试。"
    layout = _layout("因子组合与对比")
    layout.set_main_block(
        lambda: Div(
            Div(
                Div(
                    H1("因子组合与对比", cls="text-2xl font-bold"),
                    P(
                        "示例只读。点击「复制」会保存一份副本，打开后可增删因子、修改名称，不影响原示例。",
                        cls="mt-1 text-sm text-gray-500",
                    ),
                ),
                Button(
                    "新建因子组合",
                    type="button",
                    cls="q-btn",
                    onclick="openFactorCombination()",
                ),
                cls="flex items-start justify-between gap-4",
            ),
            _error_banner(error),
            Div(
                _combination_table(presets),
                cls="mt-4 overflow-x-auto rounded-xl border border-gray-100 bg-white p-4 shadow-sm",
            ),
            Div(_ablation_form(presets), cls="mt-4"),
            _new_combination_dialog(edit),
            Script(_WIZARD_SCRIPT),
            NotStr(_DIALOG_STYLE),
            cls="max-w-6xl mx-auto py-8",
        )
    )
    return layout.render(req)


def _redirect_error(message: str) -> RedirectResponse:
    from urllib.parse import quote

    return RedirectResponse(f"/strategy/presets?error={quote(message)}", status_code=303)


def _combination_form_features(form: Any) -> list[str]:
    getlist = getattr(form, "getlist", None)
    raw = list(getlist("features")) if callable(getlist) else [form.get("features")]
    return [str(item).strip() for item in raw if str(item or "").strip()]


@rt("/presets/create", methods=["POST"])
async def preset_create(req: Request) -> Any:
    form = await req.form()
    features = list(dict.fromkeys(_combination_form_features(form)))
    preset_id = str(form.get("preset_id") or "").strip().lower()
    name = str(form.get("name") or "").strip()
    if not preset_id:
        preset_id = f"combo_{secrets.token_hex(4)}"
    try:
        create_factor_combination(preset_id, name, features)
    except ValueError as exc:
        return _redirect_error(str(exc))
    return RedirectResponse("/strategy/presets", status_code=303)


@rt("/presets/save", methods=["POST"])
async def preset_save(req: Request) -> Any:
    """Legacy JSON/CLI-compatible save route (keeps ``label_kind`` support)."""
    form = await req.form()
    features = [item.strip() for item in str(form.get("features") or "").split(",") if item.strip()]
    save_preset(
        str(form.get("preset_id") or ""),
        str(form.get("name") or ""),
        features,
        label_kind=str(form.get("label_kind") or "raw_return"),
    )
    return RedirectResponse("/strategy/presets", status_code=303)


@rt("/presets/examples/{preset_id}/save", methods=["POST"])
def preset_example_save(preset_id: str) -> RedirectResponse:
    try:
        copied = copy_example_preset(preset_id)
    except (KeyError, ValueError) as exc:
        return _redirect_error(str(exc))
    return RedirectResponse(f"/strategy/presets?edit={copied.preset_id}", status_code=303)


@rt("/presets/{preset_id}/update", methods=["POST"])
async def preset_update(req: Request, preset_id: str) -> RedirectResponse:
    form = await req.form()
    try:
        await asyncio.to_thread(
            update_factor_combination,
            preset_id,
            str(form.get("name") or ""),
            _combination_form_features(form),
            str(form.get("revision") or ""),
        )
    except (KeyError, ValueError, TimeoutError) as exc:
        return _redirect_error(str(exc))
    return RedirectResponse("/strategy/presets", status_code=303)


@rt("/presets/{preset_id}/delete", methods=["POST"])
def preset_delete(req: Request, preset_id: str) -> RedirectResponse:
    if any(example.preset_id == preset_id for example in EXAMPLE_PRESETS):
        return _redirect_error("内置示例为只读内容，不能删除。")
    delete_preset(preset_id)
    return RedirectResponse("/strategy/presets", status_code=303)


def _metric(value: Any, suffix: str = "") -> str:
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return "—"
    if suffix == "pp":
        return f"{value * 100:+.2f} 个百分点"
    return f"{value:.2%}" if suffix == "%" else f"{value:,.2f}"


def _ablation_result_view(report: dict[str, Any]) -> Any:
    spec = report["spec"]
    baseline = report["baseline"]
    base_key = spec["baseline_preset_id"]
    names = report.get("preset_names", {})
    items = [{**baseline, **baseline.get("metrics", {})}, *report["variants"]]
    keys = [base_key, *spec["variant_preset_ids"]]
    rows = []
    for key, item in zip(keys, items, strict=True):
        rows.append(
            Tr(
                Td(("基准：" if key == base_key else "") + names.get(key, key), title=key),
                Td(_metric(item.get("annual_return"), "%")),
                Td(_metric(item.get("annual_excess"), "pp")),
                Td(_metric(item.get("max_drawdown"), "%")),
                Td(_metric(item.get("sharpe"))),
                Td(_metric(item.get("calmar"))),
                Td(_metric(item.get("turnover"))),
                Td(_metric(item.get("total_fees"))),
            )
        )
    return Div(
        H2("组合回测对比结果", cls="text-lg font-semibold"),
        P(
            f"{spec['start']} 至 {spec['end']} · 初始本金 {_metric(spec['principal'])} 元",
            cls="text-xs text-gray-500",
        ),
        Table(
            Thead(
                Tr(
                    *(
                        Th(label)
                        for label in (
                            "组合",
                            "年化收益",
                            "较基准年化收益",
                            "最大回撤",
                            "夏普比率",
                            "卡玛比率",
                            "换手",
                            "费用（元）",
                        )
                    )
                )
            ),
            Tbody(*rows),
            cls="mt-2 w-full text-sm whitespace-nowrap",
        ),
        cls="mt-4 overflow-x-auto rounded-xl border border-gray-100 bg-white p-4 shadow-sm",
    )


def _comparison_spec(form: Any) -> AblationStudySpec:
    try:
        start = dt.date.fromisoformat(str(form.get("start")))
        end = dt.date.fromisoformat(str(form.get("end")))
        principal = float(str(form.get("principal", "1000000")))
    except ValueError as exc:
        raise ValueError("请输入有效的开始日期、结束日期和初始本金。") from exc
    if not math.isfinite(principal) or principal <= 0:
        raise ValueError("初始本金必须大于零。")
    return AblationStudySpec(
        baseline_preset_id=str(form.get("baseline") or ""),
        variant_preset_ids=tuple(str(value) for value in form.getlist("variant")),
        start=start,
        end=end,
        principal=principal,
    )


@rt("/presets/ablation/run", methods=["POST"])
async def preset_ablation_run(req: Request) -> Any:
    form = await req.form()
    removed_interval = str(form.get("remove_source_interval") or "").strip()
    if removed_interval:
        # AC-6004: the strict contract swaps process-wide market/calendar/strategy
        # singletons.  The web server is a long-lived shared process, so running it
        # here would expose every other reader to the isolated market.  Until the
        # strict entry runs in a real worker subprocess, refuse it at admission
        # instead of mistaking an in-process lock for isolation.
        return _redirect_error(
            "Web 暂不执行严格源周期消融（AC-6004）：该模式会替换进程级行情/日历/策略缓存，"
            "需先接入独立工作子进程。剩余接线：1) 通过 process_runner 以 spawn 子进程执行"
            "run_strict_ablation；2) 子进程仅绑定调用方配置目录并重放签名快照，不写父进程单例；"
            "3) 回传 JSON 报告并验证快照摘要。请使用 CLI："
            "millionaire backtest run --ablation-vs <baseline> --remove-source-interval 1d。"
        )
    try:
        report = await asyncio.to_thread(run_ablation, _comparison_spec(form))
    except (ValueError, KeyError, FileNotFoundError, RuntimeError) as exc:
        return _redirect_error(str(exc))
    layout = _layout("组合回测对比")
    layout.set_main_block(
        lambda: Div(
            A("← 返回因子组合", href="/strategy/presets", cls="text-gray-500"),
            _ablation_result_view(report),
            cls="max-w-6xl mx-auto py-8",
        )
    )
    return layout.render(req)


__all__ = ["preset_index"]
