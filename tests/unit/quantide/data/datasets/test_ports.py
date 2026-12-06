"""Per-dataset ports adapt one read function and reject undeclared requests."""

from __future__ import annotations

import datetime as dt

import polars as pl
import pytest

from quantide.data.datasets.errors import NotSupportedError
from quantide.data.datasets.ports import (
    DatasetCapability,
    DatasetRequest,
    ProviderDatasetPorts,
)
from quantide.data.datasets.schema import empty_frame


def _st_frame() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "date": [dt.date(2024, 5, 15)],
            "asset": ["600519.SH"],
            "is_st": [False],
            "status": ["ok"],
            "reason": [None],
            "effective_date": [None],
        }
    )


def _read(request: DatasetRequest) -> pl.DataFrame:
    if request.dataset == "st_status":
        return _st_frame()
    return empty_frame(request.dataset)


def _ports() -> ProviderDatasetPorts:
    return ProviderDatasetPorts(
        _read,
        [DatasetCapability(dataset="st_status", markets=("SH", "SZ"))],
    )


def test_declared_dataset_is_served():
    ports = _ports()
    frame = ports.read_st_status(DatasetRequest(dataset="st_status", markets=("SH",)))
    assert frame.height == 1


def test_undeclared_dataset_is_not_supported():
    ports = _ports()
    with pytest.raises(NotSupportedError):
        ports.read_bars(DatasetRequest(dataset="bars:1d", markets=("SH",), interval="1d"))


def test_undeclared_market_is_not_supported():
    ports = _ports()
    with pytest.raises(NotSupportedError):
        ports.read_st_status(DatasetRequest(dataset="st_status", markets=("BJ",)))


def test_assets_outside_declared_markets_are_rejected():
    ports = _ports()
    with pytest.raises(NotSupportedError):
        ports.read_st_status(
            DatasetRequest(dataset="st_status", assets=("920163.BJ",))
        )


def test_assets_inside_declared_markets_are_accepted():
    ports = _ports()
    frame = ports.read_st_status(
        DatasetRequest(dataset="st_status", assets=("600519.SH", "000001.SZ"))
    )
    assert frame.height == 1


def test_exchange_code_is_normalised():
    ports = ProviderDatasetPorts(
        _read, [DatasetCapability(dataset="st_status", markets=("SSE",))]
    )
    assert ports.read_st_status(DatasetRequest(dataset="st_status", markets=("SH",))).height == 1


def test_capability_covers_reports_membership():
    capability = DatasetCapability(dataset="st_status", markets=("SH", "SZ"))
    assert capability.covers("SH")
    assert capability.covers("SZSE")
    assert not capability.covers("BJ")


def test_declares_reports_interval_requirement():
    ports = ProviderDatasetPorts(
        _read, [DatasetCapability(dataset="bars:1d", markets=("SH",), interval="1d")]
    )
    assert ports.declares("bars:1d", interval="1d")
    assert not ports.declares("bars:1d", interval="30m")
    assert not ports.declares("bars:30m", interval="30m")


def test_none_result_becomes_typed_empty_frame():
    def _returns_none(request: DatasetRequest):
        del request
        return None

    ports = ProviderDatasetPorts(
        _returns_none,
        [DatasetCapability(dataset="st_status", markets=("SH",))],
    )
    frame = ports.read_st_status(DatasetRequest(dataset="st_status"))
    assert frame.height == 0
    assert "status" in frame.columns
