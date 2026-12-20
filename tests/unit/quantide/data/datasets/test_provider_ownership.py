"""Registry ownership routing: provider-owned slices stop built-in writers."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import polars as pl

from quantide.config.paths import set_app_config_dir_override
from quantide.data.datasets.ownership import (
    dataset_has_provider_owner,
    exclude_provider_owned_assets,
    exclude_provider_owned_rows,
    provider_owned_markets,
    provider_owners_for,
)
from quantide.data.datasets.ports import DatasetCapability
from quantide.data.datasets.registry import enable_provider, record_check


def _state(tmp_path: Path):
    previous = set_app_config_dir_override(tmp_path)
    capabilities = (
        DatasetCapability(dataset="calendar", markets=("SH",)),
        DatasetCapability(dataset="security_list", markets=("SH",)),
        DatasetCapability(dataset="bars:1d", markets=("SH",), interval="1d"),
        DatasetCapability(dataset="bars:30m", markets=("SH",), interval="30m"),
    )
    record_check(
        provider_id="ext",
        version="1.0.0",
        source_hash="h",
        sample_version="v",
        sample_digest="d",
        checker_version="c",
        fingerprint="fp",
        status="ACCEPTED",
        capabilities=capabilities,
    )
    enable_provider("ext", dataset="calendar", market="SH")
    enable_provider("ext", dataset="security_list", market="SH")
    enable_provider("ext", dataset="bars:1d", market="SH", interval="1d")
    enable_provider("ext", dataset="bars:30m", market="SH", interval="30m")
    return previous


def test_ownership_helpers_filter_only_owned_markets(tmp_path):
    previous = _state(tmp_path)
    try:
        assert provider_owned_markets("calendar") == frozenset({"SH"})
        assert dataset_has_provider_owner("security_list") is True
        assert provider_owners_for("bars:1d") == {"ext": ["bars:1d|SH|1d"]}
        frame = pl.DataFrame(
            {
                "date": [dt.date(2024, 1, 2)] * 2,
                "asset": ["600000.SH", "000001.SZ"],
                "close": [10.0, 20.0],
            }
        )
        kept = exclude_provider_owned_rows(frame, "bars:1d")
        assert kept["asset"].to_list() == ["000001.SZ"]
        assert exclude_provider_owned_assets(["600000.SH", "000001.SZ"], "bars:30m") == [
            "000001.SZ"
        ]
    finally:
        set_app_config_dir_override(previous)


def test_builtin_calendar_and_stock_list_updates_stand_down_for_provider(tmp_path, monkeypatch):
    from quantide.data.fetchers import registry as fetcher_registry
    from quantide.data.models import calendar as calendar_module
    from quantide.data.models.stocks import stock_list

    previous = _state(tmp_path)
    try:
        monkeypatch.setattr(
            calendar_module,
            "_calendar_fetch_start",
            lambda: (_ for _ in ()).throw(AssertionError("builtin calendar fetch must not run")),
        )
        calendar_module.Calendar().update()
        monkeypatch.setattr(
            fetcher_registry,
            "get_data_fetcher",
            lambda *_a, **_k: (_ for _ in ()).throw(
                AssertionError("builtin stock list fetch must not run")
            ),
        )
        stock_list.update()
    finally:
        set_app_config_dir_override(previous)
