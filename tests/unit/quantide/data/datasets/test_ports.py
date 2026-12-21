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


def _route(dataset: str, request: DatasetRequest) -> pl.DataFrame:
    if request.dataset == "st_status":
        return _st_frame()
    return empty_frame(request.dataset)


class _Provider:
    def read_calendar(self, request):
        return _route("calendar", request)

    def read_security_list(self, request):
        return _route("security_list", request)

    def read_bars_1d(self, request):
        return _route("bars:1d", request)

    def read_adj_factor(self, request):
        return _route("adj_factor", request)

    def read_limit_price(self, request):
        return _route("limit_price", request)

    def read_bars_30m(self, request):
        return _route("bars:30m", request)

    def read_st_status(self, request):
        return _route("st_status", request)


def _ports() -> ProviderDatasetPorts:
    return ProviderDatasetPorts(
        _Provider(),
        [DatasetCapability(dataset="st_status", markets=("SH", "SZ"))],
    )


def test_declared_dataset_is_served():
    ports = _ports()
    frame = ports.read_st_status(DatasetRequest(dataset="st_status", markets=("SH",)))
    assert frame.height == 1


def test_undeclared_dataset_is_not_supported():
    ports = _ports()
    with pytest.raises(NotSupportedError):
        ports.read_bars_1d(DatasetRequest(dataset="bars:1d", markets=("SH",), interval="1d"))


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
        _Provider(), [DatasetCapability(dataset="st_status", markets=("SSE",))]
    )
    assert ports.read_st_status(DatasetRequest(dataset="st_status", markets=("SH",))).height == 1


def test_capability_covers_reports_membership():
    capability = DatasetCapability(dataset="st_status", markets=("SH", "SZ"))
    assert capability.covers("SH")
    assert capability.covers("SZSE")
    assert not capability.covers("BJ")


def test_declares_reports_interval_requirement():
    ports = ProviderDatasetPorts(
        _Provider(), [DatasetCapability(dataset="bars:1d", markets=("SH",), interval="1d")]
    )
    assert ports.declares("bars:1d", interval="1d")
    assert not ports.declares("bars:1d", interval="30m")
    assert not ports.declares("bars:30m", interval="30m")


def test_none_result_becomes_typed_empty_frame():
    class _ReturnsNone:
        def read_st_status(self, request: DatasetRequest):
            del request
            return None

        read_calendar = read_security_list = read_bars_1d = read_adj_factor = None
        read_limit_price = read_bars_30m = read_bars_1d

    class _NoneProvider:
        def read_calendar(self, request):
            return None

        def read_security_list(self, request):
            return None

        def read_bars_1d(self, request):
            return None

        def read_adj_factor(self, request):
            return None

        def read_limit_price(self, request):
            return None

        def read_bars_30m(self, request):
            return None

        def read_st_status(self, request):
            return None

    ports = ProviderDatasetPorts(
        _NoneProvider(),
        [DatasetCapability(dataset="st_status", markets=("SH",))],
    )
    frame = ports.read_st_status(DatasetRequest(dataset="st_status"))
    assert frame.height == 0
    assert "status" in frame.columns
