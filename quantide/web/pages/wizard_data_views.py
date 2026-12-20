"""User-facing data requirements, capability results and download confirmation."""

from typing import Any

from fasthtml.common import (
    H3,
    A,
    Div,
    Input,
    Label,
    P,
    Table,
    Tbody,
    Td,
    Th,
    Thead,
    Tr,
)

from quantide.config.realtime_source import DAMAGED_CHOICE_MESSAGE, realtime_source
from quantide.config.tencent_trial import trial_status
from quantide.service.data_source_access import load_access_report
from quantide.service.init_wizard import init_wizard
from quantide.web.components.tencent_trial import TencentTrialControl

REALTIME_CHOICE_FIELD = "realtime_choice"
_REALTIME_ENDPOINTS = {"rt_k", "rt_min"}

STATUS_LABELS = {
    "ok": "通过",
    "denied": "权限不足",
    "invalid_token": "密钥无效",
    "unavailable": "连接异常",
    "unconfirmed": "待确认",
    "incompatible": "字段不完整",
    "rate_limited": "请求受限",
}


def _visible_checks(report: Any, *, show_realtime: bool) -> list[dict[str, Any]]:
    """Keep the wizard table limited to checks the chosen plan actually uses."""
    visible = []
    for row in report["checks"]:
        endpoint = str(row.get("endpoint") or "")
        if endpoint == "rt_min":
            continue
        if endpoint == "rt_k" and not show_realtime:
            continue
        visible.append(row)
    return visible


def AccessReport(
    report: Any = None,
    source: str | None = None,
    *,
    show_realtime: bool = False,
) -> Any:
    """Explain dataset permissions without exposing credentials or internal component names."""
    report = report or load_access_report(init_wizard.get_state())
    if report and source and report.get("source") != source:
        report = None
    if not report:
        return P("尚未检测。", cls="text-sm mt-4")
    checks = _visible_checks(report, show_realtime=show_realtime)
    tushare_minute_fallback = (
        report.get("source") == "tushare"
        and report.get("minute_source") == "baostock"
        and any(row.get("endpoint") == "stk_mins" and row.get("status") != "ok" for row in checks)
    )
    return Div(
        H3("数据源检测结果", cls="font-semibold mt-4"),
        Table(
            Thead(Tr(Th("所需数据"), Th("结果"), Th("说明"))),
            Tbody(
                *(
                    Tr(Td(row["label"]), Td(STATUS_LABELS[row["status"]]), Td(row["message"]))
                    for row in checks
                )
            ),
            cls="w-full text-sm mt-2",
        ),
        P(
            "您的 Tushare 账号未开通历史 30 分钟权限，30分钟线由 BaoStock 提供，"
            "在请求时可能受限额影响，建议保持默认以便快速演示；后续可在系统设置中打开。",
            cls="mt-2 rounded border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800",
        )
        if tushare_minute_fallback
        else None,
        A(
            "查看 Tushare 权限说明",
            href="https://tushare.pro/document/1?doc_id=108",
            target="_blank",
            rel="noopener noreferrer",
            cls="text-sm text-gray-600 underline hover:text-gray-900 mt-2 inline-block",
        )
        if report.get("source") == "tushare"
        else None,
    )


def _realtime_choice() -> tuple[str, bool]:
    """Read the stored choice, reporting whether it had to be discarded."""
    try:
        return realtime_source(), False
    except ValueError:
        return "", True


def _realtime_default(report: Any, selected: str) -> str:
    """Pick a deliberate default without hiding the choice from the user."""
    ready = bool(report.get("realtime_ready"))
    expired = trial_status().expired
    state = init_wizard.get_state()
    if selected == "tushare" and ready:
        return selected
    if selected in {"none", "workshop"}:
        return selected
    if ready:
        return "tushare"
    committed_realtime_step = state.init_completed or int(state.init_step or 0) > 6
    if selected == "tencent" and not expired and committed_realtime_step:
        return selected
    return "none"


def _realtime_option(value: str, text: str, *, selected: bool, disabled: bool = False) -> Any:
    return Label(
        Input(
            type="radio",
            name=REALTIME_CHOICE_FIELD,
            value=value,
            checked=selected,
            disabled=disabled,
        ),
        f" {text}",
        cls="block mt-3",
    )


def RealtimeSetup() -> Any:
    """Explain the realtime requirement and offer a choice only when needed."""
    report = load_access_report(init_wizard.get_state()) or {}
    ready = bool(report.get("realtime_ready"))
    stored, damaged = _realtime_choice()
    selected = _realtime_default(report, stored)
    if ready and selected != "workshop":
        return Div(
            P("您的 Tushare 账号已有实时行情权限，无须额外配置。请点击下一步继续。"),
            cls="w-full",
        )
    notice = P(DAMAGED_CHOICE_MESSAGE, cls="mb-4 text-sm text-red-600") if damaged else None
    demo = (
        "出于演示本软件功能之目的，本软件提供内置演示行情，覆盖全部 A 股和主要指数，"
        "约每 30 秒刷新一轮，仅在交易时段运行，首次启用后 30 天内可用，到期后需要自己接入行情。"
    )
    intro = (
        "您的 Tushare 账号不包含实时行情权限。" + demo
        if report.get("source") == "tushare"
        else "当前未配置含实时行情权限的 Tushare 账号。" + demo
    )
    return Div(
        notice,
        P(intro, cls="mb-4") if not ready else None,
        _realtime_option("workshop", "保留已验证的 AI 工坊行情源", selected=True)
        if selected == "workshop"
        else None,
        _realtime_option("tushare", "Tushare 实时快照", selected=False) if ready else None,
        Div(
            _realtime_option(
                "none",
                "暂不启用，仅研究回测（仿真功能将不可用）",
                selected=selected == "none",
            ),
            Div(
                TencentTrialControl(checked=selected == "tencent"),
                P(
                    "勾选不代表取得腾讯或交易所的数据授权。到期后需要自己接入行情。"
                    "关闭或重新配置不会延长演示期。",
                    cls="text-sm text-gray-500 mt-1 ml-5",
                ),
                cls="mt-4",
            ),
            cls="mt-3",
        ),
        cls="w-full",
    )


def HistoryConfirmation(state: Any) -> Any:
    """Keep bulk data import behind a named action after both source decisions."""
    history = {
        "tushare": "Tushare Pro（主要数据源）",
        "baostock": "内置 BaoStock（未配置 Tushare，免 Token）",
    }
    minute_modes = {
        "example_pool": "示例标的（约 30 只沪深标的、最近 1 年；完成后后台补齐全部沪深）",
        "all_shsz": "全部沪深标的（后台下载，可中断续传）",
        "none": "暂不下载（后续可在系统设置中打开）",
    }
    realtime = {
        "tushare": "Tushare 实时快照（每分钟更新）",
        "tencent": "内置演示行情（全部 A 股和主要指数，30 天内可用）",
        "extension": "自定义实时行情扩展",
        "workshop": "AI 工坊实时行情源",
        "none": "暂不启用，仅研究回测",
    }
    history_source = str(state.get("data_source") or "baostock")
    minute_mode = str(state.get("minute30_mode") or "example_pool")
    report = load_access_report(init_wizard.get_state()) or {}
    minute_source_val = str(report.get("minute_source") or "")
    if minute_source_val == "tushare":
        minute_provider = "Tushare（stk_mins）"
    elif minute_source_val == "baostock":
        minute_provider = "BaoStock（自动提供）"
    else:
        minute_provider = "优先尝试 Tushare，受限时自动回退 BaoStock"
    try:
        selected_realtime = realtime_source()
    except ValueError:
        # The confirmation page must still render so the user can step back
        # and pick a usable source instead of seeing a blank response.
        selected_realtime = ""
    dataset_summary = (
        "将下载证券列表、交易日历、日线、复权因子、ST、涨跌停及指数历史数据。"
        if history_source == "tushare"
        else (
            "将下载沪深证券列表、交易日历、日线、复权因子与 ST 历史数据"
            "（未配置 Tushare 时不含涨跌停、市值及指数数据）。"
        )
    )
    return Div(
        P("数据源配置已保存。请确认以下内容，再点击“开始下载历史数据”。", cls="mb-4"),
        P(f"历史数据源：{history.get(history_source, history_source)}"),
        P(f"首次下载起点：{state.get('history_start_date') or state.get('epoch', '')}"),
        P(
            f"30 分钟历史线：{minute_modes.get(minute_mode, minute_mode)}"
            + (f"（来源：{minute_provider}）" if minute_mode != "none" else "")
        ),
        P(f"实时行情：{realtime.get(selected_realtime, '尚未配置')}"),
        P(dataset_summary, cls="mt-4"),
        AccessReport(show_realtime=selected_realtime == "tushare"),
    )
