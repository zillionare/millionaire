"""Strategy backtest views."""

import json
from collections.abc import Mapping
from typing import Any

import fasthtml.common as fh
from fasthtml.common import *
from fasthtml.common import (
    A,
    Div,
    P,
    Script,
    Span,
    Tr,
)
from monsterui.all import *
from monsterui.all import (
    H3,
    H4,
    Button,
    Details,
    Form,
    Input,
    Summary,
    Td,
    UkIcon,
)
from starlette.requests import Request

from quantide.config.features import (
    supports_live_trading,
)
from quantide.core.enums import BrokerKind
from quantide.core.strategy import Strategy
from quantide.data.sqlite import db
from quantide.service.backtest_params import (
    default_backtest_params,
    format_changed_params,
)
from quantide.service.discovery import strategy_loader
from quantide.service.factor_presets import example_presets, list_presets
from quantide.service.risk_programs import (
    ALLOW_SAME_BAR_REPURCHASE_KEY,
    available_risk_programs,
)
from quantide.service.runner import BacktestRunner
from quantide.service.strategy_runtime import strategy_runtime_manager
from quantide.web.components.factor_picker import factor_picker
from quantide.web.components.risk_inputs import RiskParameterInput, RiskProgramCheckbox
from quantide.web.pages.strategy_backtest_config import (
    _decode_backtest_prefill,
    _default_wizard_features,
    _split_backtest_params,
    default_features_outside_catalog,
)
from quantide.web.pages.strategy_format import (
    _extract_params_from_info,
    _foldable_cell,
    _format_date,
    _format_number,
    _format_percent,
    _format_range,
    _get_strategy_default_params,
    _params_to_text,
    _strategy_dialog_modal,
    _strategy_display_name,
    _strategy_interval_label,
    _strategy_version,
    strategy_close_button,
)
from quantide.web.pages.strategy_metrics import (
    _build_metrics_payload,
)
from quantide.web.pages.strategy_param_meta import param_field, universe_param_field
from quantide.web.pages.strategy_routes import (
    BACKTEST_WIZARD_SCRIPT,
    rt,
)


def _backtest_parameters_text(
    info_params: dict[str, Any] | None, strategy_cls: type[Strategy] | None
) -> str:
    """Backtest parameters text."""
    if info_params:
        # 只展示与默认不同的参数（用户改过的）
        params_text = format_changed_params(info_params, default_backtest_params(strategy_cls))
    elif strategy_cls:
        # 老回测没有落库配置，只能回退到策略默认参数
        params_text = _params_to_text(_get_strategy_default_params(strategy_cls))
    else:
        params_text = "默认"
    return params_text


def _build_backtest_name_cell(
    name: str,
    portfolio_id: str,
    start: object = None,
    end: object = None,
) -> Any:
    """构建回测报告列表中的策略名单元格。"""
    return Td(
        A(
            name,
            href=f"/strategy/backtest/{portfolio_id}",
            cls="text-[#e41815] font-medium hover:underline",
        ),
        P(
            _format_range(start, end),
            cls="mt-1 mb-0 text-xs text-gray-500 whitespace-nowrap",
        ),
        cls="text-gray-900",
    )


def _build_backtest_deploy_button(
    label: str,
    modal_path: str,
    *,
    is_available: bool,
    unavailable_reason: str,
    tone_cls: str = "",
    icon: str | None = None,
) -> Any:
    """构建回测报告列表中的投放按钮。"""
    button_cls = (
        "q-btn q-btn--ghost q-btn--icon" if icon else f"btn btn-secondary btn-sm {tone_cls}"
    )
    content = UkIcon(icon, size=16) if icon else label
    if is_available:
        return Button(
            content,
            cls=button_cls,
            type="button",
            title=label,
            aria_label=label,
            hx_get=modal_path,
            hx_target="#modal-container",
        )
    return Span(
        Button(
            content,
            cls=f"{button_cls} opacity-50 cursor-not-allowed pointer-events-none",
            type="button",
            disabled=True,
            aria_label=label,
        ),
        title=f"{label}：{unavailable_reason}" if unavailable_reason else label,
        cls="inline-flex",
    )


def _build_backtest_action_cell(
    portfolio_id: str,
    deployment_modes: dict[str, dict[str, Any]] | None = None,
    *,
    paper_available: bool = True,
    paper_unavailable_reason: str = "",
    live_available: bool = True,
    live_unavailable_reason: str = "",
    hx_swap_oob: bool = False,
) -> Any:
    """构建回测报告列表操作列。"""
    deployment_modes = deployment_modes or strategy_runtime_manager.backtest_deployment_modes(
        portfolio_id
    )
    controls: list[Any] = []

    if "paper" in deployment_modes:
        controls.append(
            Span(
                "仿真中",
                cls=(
                    "inline-flex items-center rounded-full bg-[#fff3f2] px-3 py-1 "
                    "text-xs font-medium text-[#e41815]"
                ),
            )
        )
    else:
        controls.append(
            _build_backtest_deploy_button(
                "转仿真运行",
                f"/strategy/backtest/{portfolio_id}/deploy/paper/modal",
                is_available=paper_available,
                unavailable_reason=paper_unavailable_reason,
                icon="play",
            )
        )

    if supports_live_trading():
        if "live" in deployment_modes:
            controls.append(
                Span(
                    "实盘中",
                    cls=(
                        "inline-flex items-center rounded-full bg-green-50 px-3 py-1 "
                        "text-xs font-medium text-green-600"
                    ),
                )
            )
        else:
            controls.append(
                _build_backtest_deploy_button(
                    "转实盘",
                    f"/strategy/backtest/{portfolio_id}/deploy/live/modal",
                    is_available=live_available,
                    unavailable_reason=live_unavailable_reason,
                )
            )

    controls.append(
        Button(
            UkIcon("trash-2", size=14),
            title="删除回测",
            hx_get=f"/strategy/backtest/{portfolio_id}/delete/modal",
            hx_target="#modal-container",
            cls=(
                "w-8 h-8 flex items-center justify-center bg-transparent border-0 "
                "shadow-none p-0 text-red-500 hover:text-red-700"
            ),
            type="button",
        )
    )

    attrs: dict[str, Any] = {"id": f"backtest-actions-{portfolio_id}"}
    if hx_swap_oob:
        attrs["hx_swap_oob"] = "true"

    return Td(Div(*controls, cls="flex flex-wrap items-center gap-2"), **attrs)


def _build_strategy_rows(strategies: dict[str, Any]) -> list[Any]:
    """构建策略列表行。

    Args:
        strategies: 策略字典

    Returns:
        list: 行数据
    """
    rows = []
    for name, cls in strategies.items():
        doc = cls.__doc__ or "暂无描述"
        display_name = _strategy_display_name(name, cls)
        version = _strategy_version(cls)
        portfolios = db.get_portfolios_by_strategy(name)
        history_count = portfolios.height if hasattr(portfolios, "height") else 0
        latest_link = None
        latest_date = "--"
        if not portfolios.is_empty():
            portfolios = portfolios.sort("start", descending=True)
            latest_row = portfolios.row(0, named=True)
            latest_date = _format_date(latest_row.get("end") or latest_row.get("start"))
            latest_link = latest_row.get("portfolio_id")

        latest_cell = (
            A(
                latest_date,
                href=f"/strategy/backtest/{latest_link}",
                cls="text-[#e41815] hover:underline",
            )
            if latest_link
            else Span("--", cls="text-gray-400")
        )

        action_controls: list[Any] = [
            fh.Button(
                UkIcon("play", size=16, cls="text-[#e41815]"),
                title="重新运行回测",
                hx_get=f"/strategy/{name}/backtest/modal",
                hx_target="#modal-container",
                hx_indicator="#global-loading",
                cls="q-btn q-btn--sm q-btn--ghost",
                type="button",
            )
        ]
        action_controls.append(
            A(
                "优化",
                title="参数优化：在样本内挑选参数并用样本外检验",
                href=f"/strategy/{name}/optimize",
                cls="q-btn q-btn--sm",
            )
        )
        from quantide.web.pages.qualification_ui import qualification_cell

        rows.append(
            Tr(
                Td(
                    Div(*action_controls, cls="strategy-actions flex items-center gap-2"),
                    cls="whitespace-nowrap",
                ),
                Td(
                    Span(display_name, cls="text-gray-900 font-medium"),
                    Span(
                        _strategy_interval_label(cls),
                        cls="ml-2 px-1.5 py-0.5 rounded bg-gray-100 text-[11px] text-gray-600",
                    ),
                    cls="text-gray-900",
                ),
                Td(doc, cls="text-gray-600 max-w-md whitespace-normal break-words"),
                Td(version, cls="text-gray-900 whitespace-nowrap"),
                Td(qualification_cell(name, cls), cls="whitespace-nowrap"),
                Td(f"{history_count}次", cls="text-gray-900 whitespace-nowrap"),
                Td(latest_cell, cls="whitespace-nowrap"),
                cls="border-b border-gray-200 hover:bg-gray-50",
            )
        )
    return rows


def _build_backtest_rows(
    strategies: dict[str, Any],
    *,
    paper_available: bool = True,
    paper_unavailable_reason: str = "",
    live_available: bool = True,
    live_unavailable_reason: str = "",
) -> list[Any]:
    """构建回测报告列表行。

    Args:
        strategies: 策略字典
        paper_available: 是否允许转入仿真。
        paper_unavailable_reason: 仿真不可用原因。
        live_available: 是否允许转入实盘。
        live_unavailable_reason: 实盘不可用原因。

    Returns:
        list: 行数据
    """
    rows: list[Any] = []
    portfolios = db.portfolios_all()
    if portfolios.is_empty():
        return rows
    if "start" in portfolios.columns:
        portfolios = portfolios.sort("start", descending=True)
    capabilities = {
        "paper_available": paper_available,
        "paper_unavailable_reason": paper_unavailable_reason,
        "live_available": live_available,
        "live_unavailable_reason": live_unavailable_reason,
    }
    for row in portfolios.iter_rows(named=True):
        rendered = _backtest_report_row(row, strategies, capabilities)
        if rendered is not None:
            rows.append(rendered)
    return rows


def _build_param_inputs(
    params: dict[str, Any],
    *,
    labeled: bool,
    overrides: dict[str, Any] | None = None,
    link_universe: bool = False,
) -> list[Any]:
    """构建参数输入行。

    Args:
        params: 参数默认值。
        labeled: 是否显示中文标签与说明。
        overrides: 覆盖值（如参数优化结果回填）。
        link_universe: 股票池模式专属参数是否带联动标记。

    Returns:
        list: 输入行。
    """
    if not labeled:
        return [
            Div(
                Span(k, cls="text-sm font-medium text-gray-500 w-48 shrink-0"),
                Input(
                    name=f"param_{k}",
                    value=str((overrides or {}).get(k, v)),
                    cls="q-input w-full",
                ),
                cls="flex items-center gap-2 mb-2",
            )
            for k, v in params.items()
        ]
    rows: list[Any] = []
    for key, value in params.items():
        if link_universe and key in {
            "index_pool_codes",
            "universe_seed",
            "universe_size",
            "market_cap_trim_pct",
        }:
            rows.append(universe_param_field(key, value, overrides=overrides))
        else:
            rows.append(param_field(key, value, overrides=overrides))
    return rows


def _preset_selector(interval: str | None = None) -> Any:
    """因子组合下拉：只读示例与用户组合，默认不选。"""
    presets = [
        preset for preset in list_presets() if interval is None or preset.bar_interval == interval
    ]
    examples = example_presets() if interval in (None, "1d") else ()
    example_options = [
        fh.Option(
            f"示例：{example.name}",
            value=f"example:{example.preset_id}",
            data_features=json.dumps(list(example.features)),
            data_example="1",
        )
        for example in examples
    ]
    user_options = [
        fh.Option(
            f"{preset.name} ({preset.preset_id})",
            value=preset.preset_id,
            data_features=json.dumps(list(preset.features)),
        )
        for preset in presets
    ]
    return Div(
        Div(
            Span(
                "因子组合",
                cls="w-16 whitespace-nowrap shrink-0 text-xs font-medium text-gray-600",
            ),
            fh.Select(
                fh.Option("不使用组合（手动勾选因子）", value="", selected=True),
                *example_options,
                *user_options,
                name="preset_id",
                data_factor_preset="1",
                onchange="qFactorPickerPreset(this)",
                cls="q-input h-8 flex-1 min-w-0",
            ),
            A(
                "管理组合",
                href="/strategy/presets",
                cls="whitespace-nowrap shrink-0 text-xs text-[#e41815]",
            ),
            cls="mb-3 flex items-center gap-2",
        ),
        P(
            "选择组合后由组合决定因子，手选区会清空并禁用；切回「不使用组合」可恢复手选。"
            "组合不绑定训练标签，标签以本步第一行为准。",
            cls="mb-2 text-xs text-gray-500",
        ),
    )


def _build_feature_selection_panel(
    interval: str = "1d",
    strategy_cls: Any = None,
    prefill: Mapping[str, Any] | None = None,
) -> Any:
    """构建因子选择面板（向导第二步）。

    顺序固定为「训练标签」→「因子组合」→「选择因子」；日线默认不选组合、
    不勾任何因子；含 ``DEFAULT_FEATURES`` 的策略预勾选其默认因子集。
    默认因子不在因子目录中时（1M 月度特征），本步允许不勾选而沿用默认集。
    """
    optional_default = default_features_outside_catalog(strategy_cls, interval)
    return Div(
        H4("因子与训练标签", cls="text-sm font-semibold text-gray-600 mb-2"),
        Div(
            Span(
                "训练标签",
                cls="w-16 whitespace-nowrap shrink-0 text-xs font-medium text-gray-600",
            ),
            fh.Select(
                fh.Option("raw_return（未来收益）", value="raw_return", selected=True),
                fh.Option("excess_mean（截面超额）", value="excess_mean"),
                fh.Option("cs_rank（截面秩）", value="cs_rank"),
                name="param_label_kind",
                cls="q-input h-8 flex-1 min-w-0",
            ),
            cls="mb-2 flex items-center gap-2",
        ),
        P(
            "训练标签决定模型学习的目标；因子组合只提供因子清单。",
            cls="mb-3 text-xs text-gray-500",
        ),
        P(
            "不勾选因子或组合时，沿用策略默认特征："
            + " / ".join(str(item) for item in getattr(strategy_cls, "DEFAULT_FEATURES", ()) or ())
            + "。",
            cls="mb-3 text-xs text-gray-500",
        )
        if optional_default
        else None,
        factor_picker(
            interval,
            field="param_features",
            preset_select=_preset_selector(interval),
            heading="选择因子",
            selected=_default_wizard_features(strategy_cls, prefill),
        ),
        data_bt_features_optional="1" if optional_default else None,
    )


def _build_risk_selection_panel(
    strategy_cls: Any,
    interval: str = "1d",
    selected: list[dict[str, Any]] | None = None,
) -> Any:
    """Build the explicit, priority-ordered risk-program step."""
    selected_by_id = {
        str(item.get("id")): item for item in (selected or []) if isinstance(item, dict)
    }
    cards: list[Any] = []
    try:
        programs = available_risk_programs(strategy_cls, interval)
    except Exception:
        programs = []
    for index, program in enumerate(programs):
        program_id = str(program["id"])
        item = selected_by_id.get(program_id)
        checked = item is not None
        params = dict(program.get("params") or {})
        params.update((item or {}).get("params") or {})
        priority = (item or {}).get("priority", index)
        param_inputs = [
            Div(
                Span(key, cls="text-xs text-gray-500 w-32 shrink-0"),
                RiskParameterInput(index, key, value, "q-input w-full"),
                cls="flex items-center gap-2 mb-1",
            )
            for key, value in params.items()
        ]
        cards.append(
            Div(
                RiskProgramCheckbox(program, checked, "font-medium text-sm"),
                P(str(program.get("description") or ""), cls="text-xs text-gray-500 mt-1"),
                Div(
                    Span("优先级", cls="text-xs text-gray-500 w-32 shrink-0"),
                    Input(
                        name=f"risk_priority_{index}",
                        value=str(priority),
                        type="number",
                        min="0",
                        cls="q-input w-24",
                    ),
                    cls="flex items-center gap-2 mt-2 mb-1",
                ),
                Div(*param_inputs, cls="mt-1"),
                cls="rounded-lg border border-gray-200 bg-gray-50 p-3 mb-2",
            )
        )
    if not cards:
        cards.append(
            Div(
                P(
                    "当前没有可用于回测的风控程序。可以选择以下任一方式继续：",
                    cls="text-sm text-gray-700",
                ),
                P(
                    "1. 升级到 millionaire pro：内置真实交易与三重障碍风控程序，"
                    "可直接在本步骤勾选。",
                    cls="mt-2 text-sm text-gray-600",
                ),
                P(
                    A(
                        "2. 前往「系统维护 → 系统设置 → 风控扩展」编写用户风控扩展",
                        href="/system/risk-extensions",
                        cls="text-[#e41815] hover:underline",
                    ),
                    "：点「复制教学模板并启用」后自行编写，重启服务，再回到本向导勾选。",
                    cls="mt-1 text-sm text-gray-600",
                ),
                cls="rounded-lg border border-amber-200 bg-amber-50 p-3 mb-2",
            )
        )
    return Div(
        Input(type="hidden", name="risk_selection_present", value="1"),
        H4("选择风控程序", cls="text-sm font-semibold text-gray-600 mb-1"),
        P(
            "可不选，也可选择多个；优先级越小越先执行。只有提供了明确回测适配器的风控程序会显示。",
            cls="text-xs text-gray-500 mb-2",
        ),
        *cards,
        fh.Label(
            fh.Input(
                type="checkbox",
                name=ALLOW_SAME_BAR_REPURCHASE_KEY,
                value="true",
                checked=True,
                cls="checkbox checkbox-sm",
            ),
            Span("允许风控卖出后同一 bar 再买入", cls="text-sm text-gray-700"),
            cls="flex items-center gap-2 mt-3",
        ),
        P(
            "日线回测仍遵守 T+1；该选项只决定风控卖出后宿主是否可在同一 bar 重新买入。",
            cls="text-xs text-gray-500 mt-1",
        ),
    )


_FEATURE_PANEL_PARAMS = {"bar_interval", "features", "label_kind"}


def _benchmark_field(prefill: dict[str, Any]) -> Any:
    """Render the optional benchmark input shared by every strategy backtest."""
    from quantide.service.benchmarks import available_benchmark_options

    options = available_benchmark_options()
    datalist_options = [fh.Option("不设基准", value="")]
    for opt in options:
        suffix = "" if opt.available else "（本地暂无数据）"
        datalist_options.append(fh.Option(f"{opt.label}{suffix}", value=opt.code))
    return Div(
        Div(
            Span("比较基准", cls="text-sm font-medium text-gray-500 w-24 shrink-0"),
            Div(
                Input(
                    name="benchmark",
                    type="text",
                    list="backtest-benchmark-options",
                    value=str(prefill.get("benchmark") or ""),
                    placeholder="留空不设基准；可选指数或输入股票/ETF 代码",
                    autocomplete="off",
                    cls="q-input w-full",
                ),
                fh.Datalist(*datalist_options, id="backtest-benchmark-options"),
                P(
                    "默认不设基准；支持本地已同步的指数（如 000300.SH）或个股/ETF 代码。",
                    cls="text-xs text-gray-500 mt-1",
                ),
                cls="flex-1",
            ),
            cls="flex items-start gap-2 mb-2",
        )
    )


_ML_MODEL_PARAM_KEYS = ("top_k", "train_window", "future_return_horizon", "retrain_days")
_ML_UNIVERSE_PARAM_KEYS = (
    "universe_mode",
    "index_pool_codes",
    "universe_seed",
    "market_cap_trim_pct",
    "universe_size",
    "universe_rebalance_days",
)
_ML_FILTER_PARAM_KEYS = (
    "exclude_st",
    "exclude_suspended",
    "exclude_limit_locked_on_close",
    "min_listing_days",
)


def _base_backtest_fields(interval: str, prefill: dict[str, Any]) -> list[Any]:
    """Build the date, period, benchmark and log controls shared by every strategy."""
    from quantide.web.pages.strategy_backtest_config import backtest_date_defaults_and_hint

    default_start, default_end, range_hint = backtest_date_defaults_and_hint(interval)
    return [
        Div(
            Span("开始日期", cls="text-sm font-medium text-gray-500 w-24 shrink-0"),
            Input(
                name="start_date",
                type="date",
                value=str(prefill.get("start_date") or default_start),
                required=True,
                cls="q-input w-full",
            ),
            cls="flex items-center gap-2 mb-2",
        ),
        Div(
            Span("结束日期", cls="text-sm font-medium text-gray-500 w-24 shrink-0"),
            Input(
                name="end_date",
                type="date",
                value=str(prefill.get("end_date") or default_end),
                required=True,
                cls="q-input w-full",
            ),
            cls="flex items-center gap-2 mb-2",
        ),
        *([] if range_hint is None else [range_hint]),
        Div(
            Span("周期", cls="text-sm font-medium text-gray-500 w-24 shrink-0"),
            Input(type="hidden", name="interval", value=interval),
            Span(
                {"1d": "日线", "30m": "30分钟线", "1M": "月线"}.get(interval, interval),
                cls="text-sm text-gray-700",
            ),
            Span("（由策略固定）", cls="text-xs text-gray-500"),
            cls="flex items-center gap-2 mb-2",
        ),
        _benchmark_field(prefill),
        Div(
            Span("日志保存", cls="text-sm font-medium text-gray-500 w-24 shrink-0"),
            fh.Label(
                fh.Input(name="save_logs", type="checkbox", cls="checkbox checkbox-sm"),
                Span("保存回测日志到本地文件", cls="text-sm text-gray-700"),
                cls="flex items-center gap-2",
            ),
            cls="flex items-center gap-3 mb-1",
        ),
        P(
            "开启后会在回测运行时同步写入本地 backtest_logs 目录，报告页可反复加载。",
            cls="ml-[6.75rem] mb-2 text-xs text-gray-500",
        ),
    ]


def _trade_parameter_group(trade_params: dict[str, Any], prefill: dict[str, Any]) -> Any:
    """Build the folded cash, fill-mode, slippage and fee group."""
    return Details(
        Summary(
            "交易参数（初始资金 / 成交模式 / 滑点 / 手续费）",
            cls="cursor-pointer text-sm font-semibold text-gray-600",
        ),
        P(
            "这些参数决定初始资金、成交模式、滑点与费用口径；风控程序在后续步骤单独选择。",
            cls="text-xs text-gray-500 mt-2 mb-2",
        ),
        Div(
            Span("初始资金", cls="text-sm font-medium text-gray-500 w-48 shrink-0"),
            Input(
                name="initial_cash",
                type="number",
                value=str(prefill.get("initial_cash") or "1000000"),
                cls="q-input w-full",
            ),
            cls="flex items-center gap-2 mb-2",
        ),
        *_build_param_inputs(trade_params, labeled=True, overrides=prefill.get("params") or {}),
        cls="mt-3 rounded-lg border border-gray-200 bg-gray-50 px-3 py-2",
    )


def _build_backtest_step1(
    cls: Any,
    interval: str,
    prefill: dict[str, Any],
    *,
    feature_selection: bool = False,
) -> Any:
    """Build the date/cash/model parameter step.

    For machine-learning strategies this step only carries the four model
    parameters; the stock pool, filters and factors live in later steps so the
    form has room to breathe.
    """
    default_params = _get_strategy_default_params(cls)
    strategy_params, trade_params = _split_backtest_params(default_params, cls)
    # ``bar_interval`` is fixed by the strategy and shown read-only above; never
    # render it as an editable parameter.
    strategy_params.pop("bar_interval", None)
    if feature_selection:
        strategy_params = {
            key: strategy_params[key] for key in _ML_MODEL_PARAM_KEYS if key in strategy_params
        }
    else:
        strategy_params = {
            key: value for key, value in strategy_params.items() if key not in _FEATURE_PANEL_PARAMS
        }
    prefill_params = prefill.get("params") or {}
    param_inputs = _build_param_inputs(strategy_params, labeled=True, overrides=prefill_params)
    return Div(
        *_base_backtest_fields(interval, prefill),
        Div(
            H4(
                "模型参数" if feature_selection else "策略参数",
                cls="text-sm font-semibold text-gray-600 mt-3 mb-2",
            ),
            *param_inputs,
        ),
        _trade_parameter_group(trade_params, prefill),
        data_bt_step="1",
    )


def _build_universe_filter_step(cls: Any, prefill: dict[str, Any]) -> Any:
    """Build the stock-pool and exclusion-rule step used by ML strategies."""
    default_params = _get_strategy_default_params(cls)
    prefill_params = prefill.get("params") or {}
    universe_params = {
        key: default_params[key] for key in _ML_UNIVERSE_PARAM_KEYS if key in default_params
    }
    filter_params = {
        key: default_params[key] for key in _ML_FILTER_PARAM_KEYS if key in default_params
    }
    return Div(
        H4("股票池构建", cls="text-sm font-semibold text-gray-600 mb-1"),
        P(
            "所有模式都按各交易日当时可见的数据构建股票池，不会引入未来信息。",
            cls="text-xs text-gray-500 mb-2",
        ),
        *_build_param_inputs(
            universe_params, labeled=True, overrides=prefill_params, link_universe=True
        ),
        H4("股票过滤器（剔除规则）", cls="text-sm font-semibold text-gray-600 mt-4 mb-1"),
        P(
            "这些规则适用于所有股票池模式。",
            cls="text-xs text-gray-500 mb-2",
        ),
        *_build_param_inputs(filter_params, labeled=True, overrides=prefill_params),
        data_bt_step="2",
        cls="hidden",
    )


def _build_backtest_steps(
    step1: Any,
    cls: Any,
    interval: str,
    supports_feature_selection: bool,
    *,
    prefill: dict[str, Any],
) -> tuple[list[Any], list[str]]:
    """Build only the steps relevant to the selected strategy."""
    if supports_feature_selection:
        nodes: list[Any] = [
            step1,
            _build_universe_filter_step(cls, prefill),
            Div(
                _build_feature_selection_panel(interval, strategy_cls=cls, prefill=prefill),
                data_bt_step="3",
                cls="hidden",
            ),
            Div(
                _build_risk_selection_panel(cls, interval),
                data_bt_step="4",
                cls="hidden",
            ),
        ]
        labels = ["基础与模型参数", "股票池与过滤器", "训练标签与因子", "选择风控"]
        return nodes, labels
    nodes = [
        step1,
        Div(
            _build_risk_selection_panel(cls, interval),
            data_bt_step="2",
            cls="hidden",
        ),
    ]
    return nodes, ["基础与参数", "选择风控"]


def _build_backtest_footer(name: str, labels: list[str]) -> list[Any]:
    """Build wizard navigation controls for the available steps."""
    total = len(labels)
    controls: list[Any] = [strategy_close_button("取消", data_bt_show="1")]
    for step in range(2, total + 1):
        controls.append(
            Button(
                "上一步",
                type="button",
                cls="btn btn-ghost",
                onclick=f"showBacktestStep({step - 1})",
                data_bt_show=str(step),
            )
        )
    next_class = "q-btn q-btn--outline-brand"
    for step in range(1, total):
        controls.append(
            Button(
                f"下一步：{labels[step]}",
                type="button",
                cls=next_class,
                onclick=f"showBacktestStep({step + 1})",
                data_bt_show=str(step),
            )
        )
    controls.append(
        Button(
            "开始运行",
            type="button",
            cls="q-btn",
            data_bt_submit="1",
            hx_post=f"/strategy/{name}/backtest/run",
            hx_target="#modal-container",
            hx_include="closest form",
            data_bt_show=str(total),
        )
    )
    return controls


@rt("/{name}/backtest/modal")
def backtest_modal(name: str, req: Request | None = None) -> Any:
    """运行回测向导：参数、因子和显式风控程序选择。

    Args:
        name: 策略名。
        req: 请求对象（框架按参数名注入），用于读取参数优化回填。
    """
    strategies = strategy_loader.load_from_cache()
    cls = strategies.get(name)
    if not cls:
        return "Strategy not found"

    try:
        interval = BacktestRunner.strategy_interval(cls)
        display_name = _strategy_display_name(name, cls)
        prefill = _decode_backtest_prefill(req)
        supports_feature_selection = bool(getattr(cls, "SUPPORTS_FEATURE_SELECTION", False))
        steps, labels = _build_backtest_steps(
            _build_backtest_step1(
                cls, interval, prefill, feature_selection=supports_feature_selection
            ),
            cls,
            interval,
            supports_feature_selection,
            prefill=prefill,
        )
    except ValueError as exc:
        return _strategy_dialog_modal(
            "回测配置无效",
            P(str(exc), cls="text-sm text-red-600 whitespace-pre-wrap"),
            strategy_close_button("关闭"),
            modal_id="backtest-error-modal",
            width_cls="max-w-lg",
        )
    footer_controls = _build_backtest_footer(name, labels)
    return Div(
        Div(
            Div(
                H3(f"运行回测 - {display_name}", cls="text-lg font-bold"),
                Span(
                    f"第 1 / {len(steps)} 步",
                    id="backtest-step-indicator",
                    cls="text-xs text-gray-500 ml-2",
                ),
                cls="backtest-dialog__header",
            ),
            Form(
                Div(*steps, cls="backtest-dialog__body"),
                Div(*footer_controls, cls="backtest-dialog__footer"),
                cls="backtest-dialog__form",
            ),
            cls="backtest-dialog",
            role="dialog",
            aria_modal="true",
            aria_label=f"运行回测 - {display_name}",
        ),
        Script(BACKTEST_WIZARD_SCRIPT),
        cls="backtest-dialog-overlay",
        id="strategy-modal",
    )


def _backtest_report_row(
    row: Mapping[str, Any],
    strategies: Mapping[str, type[Strategy]],
    capabilities: Mapping[str, Any],
) -> Any:
    """Render one backtest report after validating its portfolio kind."""
    kind = row.get("kind")
    if isinstance(kind, str):
        try:
            kind = BrokerKind(kind)
        except ValueError:
            return None
    if kind != BrokerKind.BACKTEST:
        return None
    portfolio_id = str(row.get("portfolio_id") or "")
    if not portfolio_id:
        return None
    name = str(row.get("name") or "--")
    strategy_cls = strategies.get(name)
    display_name = _strategy_display_name(name, strategy_cls)
    params_text = _backtest_parameters_text(
        _extract_params_from_info(row.get("info")), strategy_cls
    )
    deployment_modes = strategy_runtime_manager.backtest_deployment_modes(portfolio_id)
    metrics_payload = _build_metrics_payload(portfolio_id)
    annual_return = metrics_payload.get("annual_return")
    max_drawdown = metrics_payload.get("max_drawdown")
    annual_cls = (
        "text-gray-900"
        if annual_return is None
        else ("text-green-600" if annual_return >= 0 else "text-red-600")
    )
    drawdown_cls = (
        "text-gray-900"
        if max_drawdown is None
        else ("text-red-600" if max_drawdown < 0 else "text-gray-900")
    )

    return Tr(
        _build_backtest_name_cell(display_name, portfolio_id, row.get("start"), row.get("end")),
        Td(_strategy_version(strategy_cls), cls="text-gray-600"),
        _foldable_cell(params_text),
        Td(_format_percent(annual_return), cls=f"{annual_cls} font-medium"),
        Td(_format_number(metrics_payload.get("sharpe")), cls="text-gray-900"),
        Td(_format_percent(max_drawdown), cls=drawdown_cls),
        Td(_format_number(metrics_payload.get("sortino")), cls="text-gray-900"),
        _build_backtest_action_cell(
            portfolio_id,
            deployment_modes,
            paper_available=capabilities["paper_available"],
            paper_unavailable_reason=capabilities["paper_unavailable_reason"],
            live_available=capabilities["live_available"],
            live_unavailable_reason=capabilities["live_unavailable_reason"],
        ),
        cls="border-b border-gray-200 hover:bg-gray-50",
    )
