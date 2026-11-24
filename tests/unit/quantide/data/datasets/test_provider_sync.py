"""Sync gating and scope: only a registered PASS provider writes its own keys."""

from __future__ import annotations

import textwrap
from pathlib import Path

import polars as pl
import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.data.datasets import discovery as discovery_module
from quantide.data.datasets.samples import SAMPLE_VERSION
from quantide.data.datasets.registry import (
    ProviderRegistryError,
    enable_provider,
    load_registry,
    record_check,
)
from quantide.data.datasets.store import read_aux
from quantide.service.provider_sync import SyncRefused, sync_provider

_GOOD = """
import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin
from quantide.data.datasets.samples import read_sample


def read(request: DatasetRequest) -> pl.DataFrame:
    frame = read_sample("st_status")
    if request.markets:
        frame = frame.filter(
            pl.col("asset").str.split(".").list.last().is_in(list(request.markets))
        )
    return frame


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="good_st",
    capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
    read=read,
)
"""

_OTHER = """
import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin
from quantide.data.datasets.samples import read_sample


def read(request: DatasetRequest) -> pl.DataFrame:
    frame = read_sample("st_status")
    return frame.filter(pl.col("asset").str.starts_with("6"))


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="other_st",
    capabilities=(DatasetCapability(dataset="st_status", markets=("SH",)),),
    read=read,
)
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    config = tmp_path / "config"
    market = tmp_path / "market"
    previous = set_app_config_dir_override(config)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(market))
    directory = config / "providers"
    directory.mkdir(parents=True)
    yield directory, market
    set_app_config_dir_override(previous)


def _write(directory: Path, name: str, body: str) -> None:
    (directory / f"{name}.py").write_text(textwrap.dedent(body), encoding="utf-8")


def _register(provider_id: str, status: str = "PASS", markets=("SH", "SZ")) -> None:
    from quantide.data.datasets.ports import DatasetCapability

    record_check(
        provider_id=provider_id,
        version="1.0.0",
        source_hash="hash",
        sample_version=SAMPLE_VERSION,
        checker_version="1.0.0",
        fingerprint="fp",
        status=status,
        capabilities=(DatasetCapability(dataset="st_status", markets=markets),),
    )


def _current_hash(directory: Path, provider_id: str) -> str:
    from quantide.data.datasets.registry import source_hash_for

    return source_hash_for(directory / f"{provider_id}.py")


def _register_current(directory: Path, provider_id: str, status="PASS") -> None:
    from quantide.data.datasets.ports import DatasetCapability

    record_check(
        provider_id=provider_id,
        version="1.0.0",
        source_hash=_current_hash(directory, provider_id),
        sample_version=SAMPLE_VERSION,
        checker_version="1.0.0",
        fingerprint="fp",
        status=status,
        capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
    )


def test_unregistered_provider_is_refused(env):
    directory, _ = env
    _write(directory, "good_st", _GOOD)
    with pytest.raises(SyncRefused, match="尚未注册"):
        sync_provider("good_st", directory=directory)


def test_stale_provider_is_refused(env):
    directory, _ = env
    _write(directory, "good_st", _GOOD)
    _register("good_st")  # fingerprint source hash "hash" never matches the file
    with pytest.raises(SyncRefused, match="STALE"):
        sync_provider("good_st", directory=directory)


def test_non_pass_provider_is_refused(env):
    directory, _ = env
    _write(directory, "good_st", _GOOD)
    _register_current(directory, "good_st", status="INCONCLUSIVE")
    with pytest.raises(SyncRefused, match="PASS"):
        sync_provider("good_st", directory=directory)


def test_enabled_key_is_written(env):
    directory, market = env
    _write(directory, "good_st", _GOOD)
    _register_current(directory, "good_st")
    enable_provider("good_st", dataset="st_status", market="SH")
    plan = sync_provider("good_st", start="2024-01-01", end="2024-12-31", directory=directory)
    assert plan.allowed == (("st_status", "SH"),)
    assert plan.as_dict()["rows_written"] > 0
    assert not read_aux("st_status", market).is_empty()


def test_unenabled_market_is_refused_not_written(env):
    directory, market = env
    _write(directory, "good_st", _GOOD)
    _register_current(directory, "good_st")
    enable_provider("good_st", dataset="st_status", market="SH")
    plan = sync_provider("good_st", start="2024-01-01", end="2024-12-31", directory=directory)
    assert [item["key"] for item in plan.refused] == ["st_status|SZ|-"]
    assert [item["code"] for item in plan.refused] == ["not_enabled"]
    frame = read_aux("st_status", market)
    assert frame.filter(pl.col("asset").str.ends_with(".SZ")).is_empty()


def test_other_providers_key_is_not_overwritten(env):
    directory, _ = env
    _write(directory, "good_st", _GOOD)
    _write(directory, "other_st", _OTHER)
    _register_current(directory, "good_st")
    _register_current(directory, "other_st")
    enable_provider("other_st", dataset="st_status", market="SH")
    plan = sync_provider("good_st", markets=["SH"], directory=directory)
    assert plan.allowed == ()
    assert plan.refused and plan.refused[0]["key"] == "st_status|SH|-"
    assert load_registry().enabled["st_status|SH|-"] == "other_st"


def test_sync_is_idempotent(env):
    directory, market = env
    _write(directory, "good_st", _GOOD)
    _register_current(directory, "good_st")
    enable_provider("good_st", dataset="st_status", market="SH")
    first = sync_provider("good_st", start="2024-01-01", end="2024-12-31", directory=directory)
    second = sync_provider("good_st", start="2024-01-01", end="2024-12-31", directory=directory)
    assert first.as_dict()["rows_written"] == second.as_dict()["rows_written"]
    frame = read_aux("st_status", market)
    assert frame.select(["date", "asset"]).is_duplicated().sum() == 0


def test_dataset_filter_limits_the_scope(env):
    directory, _ = env
    _write(directory, "good_st", _GOOD)
    _register_current(directory, "good_st")
    enable_provider("good_st", dataset="st_status", market="SH")
    plan = sync_provider(
        "good_st", datasets=["limit_price"], directory=directory
    )
    assert plan.allowed == ()
    assert plan.refused == ()


def test_unknown_provider_raises(env):
    with pytest.raises(ProviderRegistryError, match="找不到"):
        sync_provider("ghost", directory=env[0])
