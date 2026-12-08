"""Factor combination management and ablation comparison pages.

The page keeps two kinds of rows in one table:

* read-only built-in examples, which carry an ``示例`` badge and can only be
  copied into a user combination;
* user combinations, which can be deleted.

Creating a combination uses a two-step wizard: factors first (must be
non-empty), then the generated-but-editable ID and the display name.  The
combination deliberately does not bind a training label; a backtest takes its
label from the first step of the backtest wizard.
"""

from __future__ import annotations

import asyncio
import datetime as dt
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
    copy_example_preset,
    create_factor_combination,
    delete_preset,
    example_presets,
    list_presets,
    load_preset,
    save_preset,
    strategy_interval,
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
    if (nameInput) { nameInput.focus(); }
    showStep(2);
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
        {"title": "因子组合与消融", "url": "/strategy/presets", "active": True},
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
        Button("复制为我的组合", type="submit", cls="q-btn q-btn--sm"),
        method="post",
        action=f"/strategy/presets/examples/{example_id}/save",
        cls="inline-block",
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
                    P(example.description, cls="mt-1 text-xs text-gray-500"),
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


def _user_rows() -> list[Any]:
    rows: list[Any] = []
    for preset in list_presets():
        rows.append(
            Tr(
                Td(preset.preset_id, cls="px-3 py-2 font-mono text-xs"),
                Td(preset.name, cls="px-3 py-2"),
                Td(str(len(preset.features)), cls="px-3 py-2 text-right"),
                Td(preset.bar_interval, cls="px-3 py-2 text-xs"),
                Td(preset.updated_at, cls="px-3 py-2 text-xs text-gray-500"),
                Td(_delete_form(preset.preset_id), cls="px-3 py-2"),
            )
        )
    return rows


def _combination_table() -> Any:
    rows = [*_example_rows(), *_user_rows()]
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
        cls="w-full text-left text-sm",
    )


def _new_combination_dialog() -> Any:
    """Two-step wizard: pick factors, then confirm the ID and display name.

    Uses the same ``.q-modal-overlay`` + ``.q-modal`` structure as the other
    strategy dialogs.  A native ``<dialog>`` would inherit PicoCSS's forced
    ``min-width/min-height: 100%`` flex row, which splits the wizard into two
    side-by-side columns floating on a translucent backdrop.
    """
    interval = strategy_interval(DEFAULT_STRATEGY_ID)
    header = Div(
        H3("新建因子组合", cls="text-base font-semibold"),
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
                            "组合只保存因子清单；回测时使用的训练标签取自回测向导第二步。",
                            cls="mb-2 text-xs text-gray-500",
                        ),
                        factor_picker(interval, field="features"),
                        data_combo_step="1",
                        cls="combo-dialog__body",
                    ),
                    Div(
                        Div(
                            Span("组合 ID", cls="text-sm font-medium text-gray-600 w-24 shrink-0"),
                            Input(
                                name="preset_id",
                                placeholder="自动生成，可编辑",
                                pattern="[a-z0-9][a-z0-9_-]{1,63}",
                                cls="q-input w-full font-mono",
                            ),
                            cls="flex items-center gap-2 mb-2",
                        ),
                        P(
                            "小写字母、数字、下划线或短横线，不能与内置示例重名。",
                            cls="ml-[6.5rem] mb-3 text-xs text-gray-500",
                        ),
                        Div(
                            Span("显示名称", cls="text-sm font-medium text-gray-600 w-24 shrink-0"),
                            Input(
                                name="name", placeholder="例如：动量与反转", cls="q-input w-full"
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
                            cls="q-btn q-btn--outline-brand",
                            onclick="factorCombinationNext()",
                            data_combo_show="1",
                        ),
                        Button(
                            "保存组合",
                            type="submit",
                            cls="q-btn q-btn--primary",
                            data_combo_show="2",
                            hidden=True,
                        ),
                        cls="combo-dialog__footer",
                    ),
                ),
                cls="combo-dialog__form",
                method="post",
                action="/strategy/presets/create",
                onsubmit="return factorCombinationSubmit(this)",
            ),
            cls="q-modal max-w-3xl",
        ),
        id="factor-combination-dialog",
        cls="q-modal-overlay",
        hidden=True,
        role="dialog",
        aria_modal="true",
        aria_label="新建因子组合",
        data_q_self_managed="1",
    )


def _error_banner(message: str) -> Any:
    if not message:
        return None
    return Div(
        message,
        cls="mb-4 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700",
    )


def _ablation_form() -> Any:
    presets = list_presets()
    options = [Option(preset.preset_id, value=preset.preset_id) for preset in presets]
    variant_boxes = [
        Span(
            Input(type="checkbox", name="variant", value=preset.preset_id),
            Span(f" {preset.preset_id}", cls="ml-1"),
            cls="mr-3 inline-flex items-center text-sm",
        )
        for preset in presets
    ]
    from quantide.service.data_coverage import default_backtest_date_window

    default_start, default_end, _ = default_backtest_date_window("1d")
    return Div(
        H2("一键消融对比", cls="text-lg font-semibold"),
        P(
            "Baseline 与 Variants 强制使用同一区间、本金、费用、历史数据规则与随机种子。",
            cls="text-xs text-gray-500",
        ),
        Form(
            Div(
                Span("Baseline", cls="text-sm text-gray-500 mr-2"),
                Select(*options, name="baseline", cls="q-input"),
                cls="flex items-center gap-2",
            ),
            Div(*variant_boxes, cls="mt-2"),
            Div(
                Input(name="start", type="date", value=default_start, cls="q-input"),
                Input(name="end", type="date", value=default_end, cls="q-input"),
                Input(name="principal", type="number", value="1000000", cls="q-input"),
                Button("运行消融对比", type="submit", cls="q-btn q-btn--primary"),
                cls="mt-2 flex flex-wrap items-center gap-2",
            ),
            method="post",
            action="/strategy/presets/ablation/run",
            cls="mt-2",
        ),
        P(
            "严格源周期消融（AC-6004）需独立工作子进程，暂只支持 CLI："
            "Web 常驻进程会替换全局行情/日历单例，当前入口不执行该模式。",
            cls="mt-2 text-xs text-amber-700",
        ),
        cls="rounded-xl border border-gray-100 bg-white p-4 shadow-sm",
    )


@rt("/presets")
def preset_index(req: Request, session: SessionData) -> Any:
    query = getattr(req, "query_params", {}) or {}
    error = str(query.get("error") or "")
    layout = _layout("因子组合")
    layout.set_main_block(
        lambda: Div(
            Div(
                Div(
                    H1("因子组合与消融对比", cls="text-2xl font-bold"),
                    P(
                        "组合保存后仍会在每次加载时逐项校验因子存在、周期和风洞准入状态。",
                        cls="mt-1 text-sm text-gray-500",
                    ),
                ),
                Button(
                    "新建因子组合",
                    type="button",
                    cls="q-btn q-btn--primary",
                    onclick="openFactorCombination()",
                ),
                cls="flex items-start justify-between gap-4",
            ),
            _error_banner(error),
            Div(
                _combination_table(),
                cls="mt-4 rounded-xl border border-gray-100 bg-white p-4 shadow-sm",
            ),
            Div(_ablation_form(), cls="mt-4"),
            _new_combination_dialog(),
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
        copy_example_preset(preset_id)
    except (KeyError, ValueError) as exc:
        return _redirect_error(str(exc))
    return RedirectResponse("/strategy/presets", status_code=303)


@rt("/presets/{preset_id}/delete", methods=["POST"])
def preset_delete(req: Request, preset_id: str) -> RedirectResponse:
    if any(example.preset_id == preset_id for example in EXAMPLE_PRESETS):
        return _redirect_error("内置示例为只读内容，不能删除。")
    delete_preset(preset_id)
    return RedirectResponse("/strategy/presets", status_code=303)


def _ablation_result_view(report: dict[str, Any]) -> Any:
    rows = []
    for item in report.get("variants") or []:
        rows.append(
            Tr(
                Td(str(item.get("preset_id") or "")),
                Td(f"{(item.get('annual_return') or 0) * 100:.2f}%"),
                Td(f"{(item.get('annual_excess') or 0) * 100:.2f}%"),
                Td(f"{(item.get('max_drawdown') or 0) * 100:.2f}%"),
                Td(str(item.get("sharpe") or "—")),
                Td(str(item.get("calmar") or "—")),
                Td(f"{item.get('turnover') or 0:.2f}"),
                Td(f"{item.get('total_fees') or 0:.2f}"),
            )
        )
    return Div(
        H2("消融对比结果", cls="text-lg font-semibold"),
        P(
            f"Baseline: {report['spec']['baseline_preset_id']} · "
            f"{report['spec']['start']} ~ {report['spec']['end']}",
            cls="text-xs text-gray-500",
        ),
        Table(
            Thead(
                Tr(
                    Th("Variant"),
                    Th("年化"),
                    Th("年化超额"),
                    Th("最大回撤"),
                    Th("Sharpe"),
                    Th("Calmar"),
                    Th("换手"),
                    Th("费用"),
                )
            ),
            Tbody(*rows),
            cls="mt-2 w-full text-sm",
        ),
        cls="mt-4 rounded-xl border border-gray-100 bg-white p-4 shadow-sm",
    )


@rt("/presets/ablation/run", methods=["POST"])
async def preset_ablation_run(req: Request) -> Any:
    form = await req.form()
    baseline = str(form.get("baseline") or "")
    variants = tuple(str(value) for value in form.getlist("variant"))
    start = dt.date.fromisoformat(str(form.get("start")))
    end = dt.date.fromisoformat(str(form.get("end")))
    principal = float(str(form.get("principal") or 1_000_000))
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
    spec = AblationStudySpec(
        baseline_preset_id=baseline,
        variant_preset_ids=variants[:5],
        start=start,
        end=end,
        principal=principal,
        strategy_id=load_preset(baseline).strategy_id,
    )
    try:
        report = await asyncio.to_thread(run_ablation, spec)
    except ValueError as exc:
        return _redirect_error(str(exc))
    layout = _layout("消融对比")
    layout.set_main_block(
        lambda: Div(
            A("← 返回因子组合", href="/strategy/presets", cls="text-gray-500"),
            _ablation_result_view(report),
            cls="max-w-6xl mx-auto py-8",
        )
    )
    return layout.render(req)


__all__ = ["preset_index"]
