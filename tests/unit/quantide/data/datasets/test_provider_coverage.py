"""Coverage gate semantics before a provider is connected or switched in."""

from __future__ import annotations

import polars as pl

from quantide.data.datasets.ports import DatasetCapability
from quantide.data.datasets.provider_coverage import (
    DAILY_ONLY_WARNING,
    ST_WARNING_MISSING,
    assess_provider_coverage,
    blocking_text,
)
from quantide.data.datasets.samples import read_sample

CAPS = (
    DatasetCapability(dataset="calendar", markets=("SH", "SZ")),
    DatasetCapability(dataset="security_list", markets=("SH", "SZ")),
    DatasetCapability(dataset="bars:1d", markets=("SH", "SZ"), interval="1d"),
)


def _frames() -> dict[str, pl.DataFrame]:
    return {
        "calendar": read_sample("calendar"),
        "security_list": read_sample("security_list"),
        "bars:1d": read_sample("bars:1d"),
    }


def test_minimum_core_datasets_pass_and_missing_st_is_only_a_warning():
    frames = _frames()
    frames["bars:1d"] = frames["bars:1d"].drop("is_st")
    report = assess_provider_coverage("p", CAPS, frames)

    assert report["approved"] is True, report
    assert report["missing_datasets"] == []
    assert "st_missing" in report["warnings"]
    assert ST_WARNING_MISSING in report["warning_texts"]
    assert "回测无法排除 ST，策略与实际投资行为可能不一致" in ST_WARNING_MISSING
    assert "daily_only" in report["warnings"]
    assert DAILY_ONLY_WARNING in report["warning_texts"]


def test_declared_st_status_removes_the_missing_st_warning():
    frames = _frames()
    frames["bars:1d"] = frames["bars:1d"].drop("is_st")
    caps = (*CAPS, DatasetCapability(dataset="st_status", markets=("SH", "SZ")))
    report = assess_provider_coverage("p", caps, frames)

    assert report["approved"] is True, report
    assert "st_missing" not in report["warnings"]
    assert ST_WARNING_MISSING not in report["warning_texts"]


def test_missing_or_all_null_required_daily_field_blocks_connection():
    frames = _frames()
    frames["bars:1d"] = frames["bars:1d"].drop("amount")
    report = assess_provider_coverage("p", CAPS, frames)
    assert report["approved"] is False
    assert "amount" in blocking_text(report)

    frames = _frames()
    frames["bars:1d"] = frames["bars:1d"].with_columns(pl.lit(None, dtype=pl.Float64).alias("adjust"))
    report = assess_provider_coverage("p", CAPS, frames)
    assert report["approved"] is False
    assert "adjust" in report["missing_fields"]
    assert "adjust" in blocking_text(report)


def test_missing_calendar_or_security_list_blocks_connection():
    frames = _frames()
    frames.pop("calendar")
    caps = tuple(cap for cap in CAPS if cap.dataset != "calendar")
    report = assess_provider_coverage("p", caps, frames)
    assert report["approved"] is False
    assert "calendar" in report["missing_datasets"]
    assert "缺少必需数据集 calendar" in blocking_text(report)

    frames = _frames()
    frames.pop("security_list")
    caps = tuple(cap for cap in CAPS if cap.dataset != "security_list")
    report = assess_provider_coverage("p", caps, frames)
    assert report["approved"] is False
    assert "security_list" in report["missing_datasets"]
    assert "缺少必需数据集 security_list" in blocking_text(report)

    # A declared dataset whose preview read is empty is also blocking.
    report = assess_provider_coverage("p", CAPS, {"calendar": _frames()["calendar"]})
    assert report["approved"] is False
    assert "bars:1d" in report["missing_datasets"]
    assert "security_list" in report["missing_datasets"]


def test_market_coverage_mismatch_is_blocking():
    caps = (
        DatasetCapability(dataset="calendar", markets=("SH",), interval=None),
        DatasetCapability(dataset="security_list", markets=("SH", "SZ")),
        DatasetCapability(dataset="bars:1d", markets=("SH", "SZ"), interval="1d"),
    )
    report = assess_provider_coverage("p", caps, _frames())
    assert report["approved"] is False
    assert "calendar:SZ" in report["missing_markets"]


def test_declared_30m_removes_daily_only_warning():
    caps = (*CAPS, DatasetCapability(dataset="bars:30m", markets=("SH", "SZ"), interval="30m"))
    report = assess_provider_coverage("p", caps, _frames())
    assert report["approved"] is True
    assert report["daily_only"] is False
    assert "daily_only" not in report["warnings"]
