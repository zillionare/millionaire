"""Signal panels: the actual account's selection and its dry-run shadow.

Both panels read the durable record written at computation time.  Statuses are
rendered explicitly so "no record yet", "waiting for data", "completed with no
candidate" and "failed" never collapse into an empty table.
"""

from __future__ import annotations

from typing import Any

from fasthtml.common import H3, Div, P, Span, Table, Tbody, Td, Th, Thead, Tr

from quantide.service.strategy_signals import (
    ACTUAL,
    AWAITING_DATA,
    EMPTY,
    FAILED,
    READY,
    SHADOW,
    UNSUPPORTED,
    StrategySignal,
    StrategySignalStore,
    store_for,
)

_STATUS_TEXT = {
    READY: "已生成信号",
    EMPTY: "已完成，无候选",
    AWAITING_DATA: "等待数据",
    FAILED: "生成失败",
    UNSUPPORTED: "该周期不做选股",
}

_STATUS_CLASS = {
    READY: "bg-green-50 text-green-700",
    EMPTY: "bg-gray-100 text-gray-600",
    AWAITING_DATA: "bg-amber-50 text-amber-700",
    FAILED: "bg-red-50 text-red-700",
    UNSUPPORTED: "bg-gray-100 text-gray-500",
}


def _status_badge(signal: StrategySignal | None) -> Any:
    if signal is None:
        return Span(
            "尚无记录",
            cls="px-2 py-0.5 rounded text-xs bg-gray-100 text-gray-500",
            data_signal_status="none",
        )
    return Span(
        _STATUS_TEXT.get(signal.status, signal.status),
        cls=f"px-2 py-0.5 rounded text-xs {_STATUS_CLASS.get(signal.status, '')}",
        data_signal_status=signal.status,
    )


def _meta_row(label: str, value: str) -> Any:
    return Div(
        Span(label, cls="text-xs text-gray-500"),
        Span(value or "未知", cls="text-sm font-medium text-gray-900 ml-2"),
        cls="flex items-center gap-1",
        data_signal_meta=label,
    )


def _ranking_table(signal: StrategySignal | None) -> Any:
    if signal is None or signal.status != READY or not signal.candidates:
        return Div()
    targets = set(signal.targets)
    rows = []
    for index, item in enumerate(signal.candidates, start=1):
        asset = str(item.get("asset") or "")
        rows.append(
            Tr(
                Td(str(item.get("rank") or index)),
                Td(asset),
                Td(str(item.get("name") or "-")),
                Td(f"{float(item.get('ml_score') or item.get('score') or 0.0):+.4f}"),
                Td(str(item.get("board") or "-")),
                Td("目标" if asset in targets else ""),
            )
        )
    return Table(
        Thead(
            Tr(
                Th("排名"),
                Th("证券"),
                Th("名称"),
                Th("分数"),
                Th("板块"),
                Th("目标"),
            )
        ),
        Tbody(*rows),
        cls="uk-table uk-table-divider uk-table-small",
    )


def SignalPanel(
    *,
    title: str,
    signal: StrategySignal | None,
    empty_hint: str,
    data_attr: str,
) -> Any:
    """Render one instance's latest signal with explicit status and timing."""
    body: list[Any] = [
        Div(
            H3(title, cls="text-base font-semibold text-gray-900"),
            _status_badge(signal),
            cls="flex items-center gap-3 mb-3",
        )
    ]
    if signal is None:
        body.append(P(empty_hint, cls="text-sm text-gray-500"))
    else:
        body.append(
            Div(
                _meta_row("交易日", signal.signal_date),
                _meta_row("闭合槽", signal.slot),
                _meta_row("生成时间", signal.generated_at),
                _meta_row("数据截止", signal.data_cutoff),
                cls="flex flex-wrap gap-4 mb-3",
            )
        )
        if signal.status == FAILED:
            body.append(P(f"失败原因：{signal.error}", cls="text-sm text-red-600"))
        elif signal.status == AWAITING_DATA:
            hint = f"（{signal.error}）" if signal.error else ""
            body.append(
                P(f"该交易日的行情尚未就绪，暂无候选。{hint}", cls="text-sm text-amber-700")
            )
        elif signal.status == UNSUPPORTED:
            body.append(P(signal.error or "该周期不产生选股候选。", cls="text-sm text-gray-600"))
        elif signal.status == EMPTY:
            body.append(P("选股已完成，但当日没有符合条件的候选。", cls="text-sm text-gray-600"))
        else:
            body.append(_ranking_table(signal))
    return Div(
        *body,
        cls="bg-white dark:bg-gray-800 rounded-lg shadow p-4",
        **{data_attr: "1"},
    )


def _signal_store(portfolio_id: str) -> StrategySignalStore:
    """Resolve the store for one account's runtime, never creating the DB here."""
    from quantide.service.strategy_tracking import tracking_store

    return store_for(tracking_store.path)


def TradeSignalPanel(
    portfolio_id: str,
    slot: str | None = None,
    *,
    bar_interval: str = "1d",
    store: StrategySignalStore | None = None,
) -> Any:
    """Render the selected simulated account's own selection record.

    ``slot`` pins the closed slot so the actual and shadow panels show the same
    one; without it the newest recorded slot is used, including a slot that is
    only waiting for data or failed.
    """
    target = store or _signal_store(portfolio_id)
    signal = target.latest_for_portfolio(
        portfolio_id, source=ACTUAL, slot=slot, bar_interval=bar_interval
    )
    return SignalPanel(
        title="选股信号",
        signal=signal,
        empty_hint="该账户尚未产生选股记录。",
        data_attr="data-trade-signal",
    )


def ShadowSignalPanel(
    portfolio_id: str,
    slot: str | None = None,
    *,
    bar_interval: str = "1d",
    store: StrategySignalStore | None = None,
) -> Any:
    """Render the dry-run shadow's own selection for the same closed slot."""
    target = store or _signal_store(portfolio_id)
    signal = target.latest_for_portfolio(
        portfolio_id, source=SHADOW, slot=slot, bar_interval=bar_interval
    )
    return SignalPanel(
        title="影子选股信号",
        signal=signal,
        empty_hint="dry-run 影子尚未产生该交易日的信号。",
        data_attr="data-shadow-signal",
    )


__all__ = ["ShadowSignalPanel", "SignalPanel", "TradeSignalPanel"]
