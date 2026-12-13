"""Backtest data-insufficient modal: unified footer and accurate repair guidance.

The 30-minute preflight failure used to mix a ``q-btn`` primary link with a
``btn btn-ghost`` close button, and it told users to adjust dates even when the
gap was per-symbol/per-slot minute history that only a minute sync can fill.
These tests pin the shared footer styling and the entry-point each gap can
really be repaired from.
"""

from __future__ import annotations

import datetime

import pytest
from fasthtml.common import to_xml

from quantide.service.data_coverage import (
    CoverageGap,
    CoverageReport,
    DataCoverageError,
    MinuteCoverageReport,
)
from quantide.web.pages import strategy_backtest_config as config
from quantide.web.pages.strategy_format import strategy_close_button


def _dialog_modal(title, body, footer, *, modal_id, width_cls):  # noqa: ANN001, ANN202
    from fasthtml.common import Div

    return Div(
        Div(title, cls="q-modal__header"),
        Div(body, cls="q-modal__body"),
        Div(footer, cls="q-modal__footer"),
        id=modal_id,
        cls="q-modal-overlay",
    )


def _minute_error(*missing: str) -> DataCoverageError:
    report = MinuteCoverageReport(
        start=datetime.date(2026, 9, 1),
        end=datetime.date(2026, 11, 20),
        symbols=tuple(missing),
        sessions=(),
        covered=(),
        missing=tuple(missing),
    )
    return DataCoverageError(report.message(), report)


def _daily_error() -> DataCoverageError:
    report = CoverageReport(
        start=datetime.date(2026, 9, 1),
        end=datetime.date(2026, 11, 20),
        epoch=datetime.date(2005, 1, 1),
        gaps=(CoverageGap("bars:1d", (datetime.date(2026, 9, 2),)),),
    )
    return DataCoverageError(report.message(), report)


def _modal(error: Exception, form: dict[str, object]) -> str:
    node = config.build_backtest_error_modal(
        error,
        form,
        dialog_modal=_dialog_modal,
        close_button=strategy_close_button,
    )
    return to_xml(node)


def test_minute_gap_modal_uses_one_consistent_button_style() -> None:
    html = _modal(
        _minute_error("000001.SZ"),
        {"start_date": "2026-09-01", "end_date": "2026-11-20", "interval": "30m"},
    )

    # Both footer controls are q-btn; no leftover "btn btn-ghost" mixture.
    # ``uk-btn`` is appended by the Button component itself, so it is expected.
    assert "q-btn q-btn--primary" in html
    assert "q-btn q-btn--ghost" in html
    assert "btn btn-ghost" not in html
    assert "uk-btn btn" not in html


def test_minute_gap_modal_does_not_tell_user_to_change_dates() -> None:
    html = _modal(
        _minute_error("000001.SZ"),
        {"start_date": "2026-09-01", "end_date": "2026-11-20", "interval": "30m"},
    )

    assert "返回调整日期" not in html
    assert "返回修改回测设置" in html
    assert "000001.SZ" in html
    assert "不一定是回测日期选错" in html
    # The per-slot nature of the gap is explained, not just the date range.
    assert "10:00" in html and "15:00" in html


def test_minute_gap_modal_links_to_the_minute_sync_entry() -> None:
    html = _modal(
        _minute_error("000001.SZ"),
        {"start_date": "2026-09-01", "end_date": "2026-11-20", "interval": "30m"},
    )

    assert 'href="/system/jobs/#minute30-sync"' in html
    assert "前往数据同步" in html
    assert "沪深 30 分钟线" in html and "立即同步" in html
    # The daily-data page cannot fill minute bars, so it must not be the CTA.
    assert "前往行情数据补全" not in html


def test_minute_gap_modal_states_what_the_repair_entry_cannot_do() -> None:
    html = _modal(
        _minute_error("000001.SZ"),
        {"start_date": "2026-09-01", "end_date": "2026-11-20", "interval": "30m"},
    )

    assert "不能补 30 分钟线" in html
    assert "暂不支持指定任意区间或只补单个标的" in html
    assert "北交所分钟线不在 BaoStock 覆盖内" in html
    assert "不会用日线或未闭合 K 线代替" in html


def test_minute_gap_modal_keeps_technical_details() -> None:
    error = _minute_error("000001.SZ")
    html = _modal(
        error,
        {"start_date": "2026-09-01", "end_date": "2026-11-20", "interval": "30m"},
    )

    assert "查看技术详情" in html
    assert "30 分钟回测缺少已收盘分钟行情" in html


def test_daily_gap_modal_prefills_the_requested_range_for_market_update() -> None:
    html = _modal(
        _daily_error(),
        {"start_date": "2024-01-01", "end_date": "2026-12-08", "interval": "1d"},
    )

    assert (
        'href="/data/market/?tab=update&amp;start_date=2024-01-01&amp;end_date=2026-12-08"' in html
    )
    assert "前往行情数据补全" in html
    assert "前往数据同步" not in html
    # Dates are not automatically wrong: the copy must allow keeping them.
    assert "日期可以不变" in html
    assert "不支持按单个标的或回测周期筛选" in html


def test_daily_gap_modal_ignores_unparseable_dates_in_the_link() -> None:
    body, href = config._missing_data_modal_parts(
        _daily_error(),
        {"start_date": "not-a-date", "end_date": "2026-12-08", "interval": "1d"},
    )

    assert href == "/data/market/?tab=update&end_date=2026-12-08"
    assert "not-a-date" not in to_xml(body)


def test_daily_gap_wins_when_a_30m_run_reports_daily_and_minute_gaps() -> None:
    """A 30m request can fail the daily check first; that entry is the real fix."""
    report = CoverageReport(
        start=datetime.date(2026, 9, 1),
        end=datetime.date(2026, 11, 20),
        epoch=datetime.date(2005, 1, 1),
        gaps=(CoverageGap("bars:1d", (datetime.date(2026, 9, 2),)),),
    )
    error = DataCoverageError(report.message(), report)

    assert config._is_minute_data_gap(error) is False

    html = _modal(
        error,
        {"start_date": "2026-09-01", "end_date": "2026-11-20", "interval": "30m"},
    )
    assert "前往行情数据补全" in html
    assert "前往数据同步" not in html


def test_daily_gap_modal_names_the_missing_symbol_from_readiness() -> None:
    from dataclasses import dataclass

    from quantide.data.datasets.readiness import DatasetNotReady, ReadinessReport

    @dataclass(frozen=True)
    class _Gap:
        dataset: str
        asset: str | None

    error = DatasetNotReady(
        "所需数据集未就绪：missing_asset:bars:1d[000001.SZ]",
        ReadinessReport(gaps=(_Gap("bars:1d", "000001.SZ"),)),
    )

    body, href = config._missing_data_modal_parts(
        error,
        {"start_date": "2026-09-01", "end_date": "2026-11-20", "interval": "1d"},
    )

    assert "000001.SZ" in to_xml(body)
    assert href == "/data/market/?tab=update&start_date=2026-09-01&end_date=2026-11-20"


def test_real_minute_validation_error_is_classified_as_minute_gap() -> None:
    """The real preflight must carry a report the modal can read symbols from."""
    from quantide.service.data_coverage import validate_minute_backtest_coverage

    class _EmptyStore:
        def available_sessions(self, assets, start, end):  # noqa: ANN001, ANN202
            return {}

    with pytest.raises(DataCoverageError) as excinfo:
        validate_minute_backtest_coverage(
            datetime.date(2026, 9, 1),
            datetime.date(2026, 11, 20),
            symbols=["000001.SZ"],
            store=_EmptyStore(),
        )

    error = excinfo.value
    assert isinstance(error.report, MinuteCoverageReport)
    assert config.minute_gap_symbols(error) == ("000001.SZ",)
    assert config._is_minute_data_gap(error) is True

    html = _modal(
        error,
        {"start_date": "2026-09-01", "end_date": "2026-11-20", "interval": "30m"},
    )
    assert "返回修改回测设置" in html
    assert 'href="/system/jobs/#minute30-sync"' in html


def test_unknown_failure_keeps_a_plain_close_button() -> None:
    html = _modal(
        RuntimeError("boom"),
        {"start_date": "2026-09-01", "end_date": "2026-11-20", "interval": "1d"},
    )

    assert "回测失败: boom" in html
    assert "q-btn q-btn--ghost" in html
    assert "q-btn q-btn--primary" not in html


def test_range_confirm_modal_spells_out_the_keep_dates_option() -> None:
    adjusted = ("2025-12-08", "2026-12-07")
    local_range = (("2025-12-08", "2026-12-07"), adjusted)
    phone = pytest.MonkeyPatch()
    try:
        phone.setattr(
            config,
            "_parse_range_mismatch",
            lambda form: (("2024-01-01", "2026-12-08"), *local_range),
        )
        node = config.maybe_backtest_range_confirm_modal(
            "dual_ma",
            {"start_date": "2024-01-01", "end_date": "2026-12-08", "interval": "1d"},
            dialog_modal=_dialog_modal,
            close_button=strategy_close_button,
        )
    finally:
        phone.undo()
    assert node is not None
    html = to_xml(node)

    assert "去行情数据补全日线" in html
    assert "tab=update&amp;start_date=2024-01-01&amp;end_date=2026-12-08" in html
    assert "保持日期不变" in html
    assert "不会补造数据" in html
    assert "2025-12-08 ～ 2026-12-07" in html
    assert "btn btn-ghost" not in html


def test_market_update_href_omits_empty_bounds() -> None:
    assert config.market_update_href(None, None) == "/data/market/?tab=update"
    assert (
        config.market_update_href("2026-09-01", "2026-11-20")
        == "/data/market/?tab=update&start_date=2026-09-01&end_date=2026-11-20"
    )


def test_market_update_link_target_really_prefills_the_dates() -> None:
    """The CTA must land on a page that fills the range, not a bare form."""
    from types import SimpleNamespace

    from quantide.web.pages.data_market import _UpdateTab

    html = to_xml(
        _UpdateTab(
            SimpleNamespace(query_params={"start_date": "2026-09-01", "end_date": "2026-11-20"})
        )
    )

    assert 'name="start_date" type="date" value="2026-09-01"' in html
    assert 'name="end_date" type="date" value="2026-11-20"' in html
    # Honest scope: the page only offers a date range plus index codes.
    assert 'name="index_codes"' in html
    assert 'name="symbols"' not in html
    assert 'name="interval"' not in html
