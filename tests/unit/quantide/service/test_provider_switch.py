"""Provider connection switch: isolated preview, factor rebase, enable, rollback."""

from __future__ import annotations

import datetime as dt
import textwrap
from pathlib import Path

import polars as pl
import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.data.datasets.ports import DatasetCapability
from quantide.data.datasets.registry import load_registry, record_check
from quantide.data.datasets.samples import SAMPLE_VERSION, load_manifest, read_sample
from quantide.data.datasets.schema import schema_for
from quantide.data.datasets.store import read_daily_bars, write_daily_bars
from quantide.data.datasets.wind_tunnel import CHECKER_VERSION, provider_fingerprint
from quantide.service.provider_switch import (
    clear_preview_cache,
    connect_provider,
    defer_provider,
    latest_switch,
    list_switches,
    preview_provider,
    retry_switch,
)

CAPABILITIES = (
    DatasetCapability(dataset="calendar", markets=("SH", "SZ")),
    DatasetCapability(dataset="security_list", markets=("SH", "SZ")),
    DatasetCapability(dataset="bars:1d", markets=("SH", "SZ"), interval="1d"),
)

_PROVIDER = """
import pathlib

import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = pathlib.Path(__file__).resolve().parent
_FILES = {
    "calendar": "calendar.parquet",
    "security_list": "security_list.parquet",
    "bars:1d": "bars_1d.parquet",
}


def read(request: DatasetRequest) -> pl.DataFrame:
    return pl.read_parquet(_HERE / _FILES[request.dataset])


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="{provider_id}",
    display_name="Test provider",
    version="1.0.0",
    capabilities=(
        DatasetCapability(dataset="calendar", markets=("SH", "SZ")),
        DatasetCapability(dataset="security_list", markets=("SH", "SZ")),
        DatasetCapability(dataset="bars:1d", markets=("SH", "SZ"), interval="1d"),
    ),
    read=read,
)
"""

_MISSING_DAILY = _PROVIDER.replace(
    'DatasetCapability(dataset="calendar", markets=("SH", "SZ")),', ""
)
_MISSING_CALENDAR = _PROVIDER.replace(
    'DatasetCapability(dataset="calendar", markets=("SH", "SZ")),', ""
).replace(
    '        DatasetCapability(dataset="security_list", markets=("SH", "SZ")),\n',
    '        DatasetCapability(dataset="security_list", markets=("SH", "SZ")),\n',
)


def _daily_rows(*, is_st: bool = True) -> pl.DataFrame:
    sample = read_sample("bars:1d").filter(
        (pl.col("asset") == "601398.SH") & (pl.col("layer") == "recent")
    )
    frame = sample.select(
        [
            name
            for name in schema_for("bars:1d").columns
            if name != "is_st" or is_st
        ]
    )
    if not is_st:
        return frame
    return frame


def _provider_caps(source: str) -> tuple[DatasetCapability, ...]:
    if "DatasetCapability(dataset=\"calendar\"" not in source:
        caps = [cap for cap in CAPABILITIES if cap.dataset != "calendar"]
        if "DatasetCapability(dataset=\"security_list\"" not in source:
            caps = [cap for cap in caps if cap.dataset != "security_list"]
        return tuple(caps)
    if "DatasetCapability(dataset=\"security_list\"" not in source:
        return tuple(cap for cap in CAPABILITIES if cap.dataset != "security_list")
    return CAPABILITIES


def _register(provider_id: str, path: Path, capabilities: tuple[DatasetCapability, ...]) -> None:
    from quantide.data.datasets.registry import source_hash_for

    source_hash = source_hash_for(path)
    record_check(
        provider_id=provider_id,
        version="1.0.0",
        source_hash=source_hash,
        sample_version=SAMPLE_VERSION,
        sample_digest=load_manifest().sample_digest,
        checker_version=CHECKER_VERSION,
        fingerprint=provider_fingerprint(
            source_hash=source_hash,
            capabilities=capabilities,
            sample_version=SAMPLE_VERSION,
            sample_digest=load_manifest().sample_digest,
            checker_version=CHECKER_VERSION,
        ),
        status="PASS",
        capabilities=capabilities,
        source_path=path,
    )


def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, source: str, multiplier: float = 2.0, bad_ratio: bool = False, is_st: bool = True):
    config = tmp_path / "config"
    market = tmp_path / "market"
    previous = set_app_config_dir_override(config)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(market))
    clear_preview_cache()
    provider_dir = config / "providers"
    provider_dir.mkdir(parents=True)
    read_sample("calendar").write_parquet(provider_dir / "calendar.parquet")
    read_sample("security_list").write_parquet(provider_dir / "security_list.parquet")
    daily = _daily_rows(is_st=is_st)
    old = daily
    write_daily_bars(old, market)
    if bad_ratio:
        adjusted = daily.with_columns(
            pl.when(pl.int_range(pl.len()) == 0)
            .then(pl.col("adjust") * 3.0)
            .otherwise(pl.col("adjust") * multiplier)
            .alias("adjust")
        )
    else:
        adjusted = daily.with_columns((pl.col("adjust") * multiplier).alias("adjust"))
    adjusted.write_parquet(provider_dir / "bars_1d.parquet")
    provider_id = "good_all"
    source = textwrap.dedent(source).replace("{provider_id}", provider_id)
    path = provider_dir / f"{provider_id}.py"
    path.write_text(source, encoding="utf-8")
    _register(provider_id, path, _provider_caps(source))
    return provider_dir, market, previous, provider_id


def test_preview_reports_coverage_and_factor_plan_without_writing(tmp_path, monkeypatch):
    _, market, previous, provider_id = _env(tmp_path, monkeypatch, source=_PROVIDER)
    try:
        before = read_daily_bars(market)
        preview = preview_provider(provider_id, use_cache=False)
        assert preview["status"] == "ok", preview
        assert preview["coverage"]["approved"] is True
        assert preview["factor"]["ok"] is True
        assert preview["factor"]["assets"][0]["multiplier"] == pytest.approx(2.0)
        assert preview["factor"]["assets"][0]["overlap_days"] == 473
        assert read_daily_bars(market).equals(before)
        assert load_registry().enabled == {}
    finally:
        clear_preview_cache()
        set_app_config_dir_override(previous)


def test_connect_rebases_old_factors_enables_owner_and_records_append_task(tmp_path, monkeypatch, db):
    _, market, previous, provider_id = _env(tmp_path, monkeypatch, source=_PROVIDER)
    try:
        assert db is not None
        before = read_daily_bars(market)
        record = connect_provider(provider_id, start_sync=False)
        assert record["status"] == "succeeded", record
        assert "回测无法排除 ST" in str(record["coverage"]["warning_texts"])
        factor = record["factor_rebase"]
        assert factor["assets"][0]["multiplier"] == pytest.approx(2.0)
        assert factor["assets"][0]["rewritten_rows"] == 473
        after = read_daily_bars(market)
        assert after["adjust"].to_list() == [value * 2 for value in before["adjust"].to_list()]
        assert after.drop("adjust").equals(before.drop("adjust"))
        state = load_registry()
        assert state.enabled["calendar|SH|-"] == provider_id
        assert state.enabled["security_list|SZ|-"] == provider_id
        assert state.enabled["bars:1d|SH|1d"] == provider_id
        sync = record["sync_task"]
        assert sync["provider_id"] == provider_id
        assert sync["launched"] is False
        from quantide.service.data_sync import SyncParams, data_sync_service

        task = data_sync_service.get_task(sync["task_id"])
        assert task is not None
        params = SyncParams.from_dict(task.to_params())
        assert params.provider_id == provider_id
        assert params.origin == f"provider_switch:{record['switch_id']}"
        assert params.selected_stages() == ("calendar", "stock_list", "daily_bars")
        assert latest_switch(provider_id)["switch_id"] == record["switch_id"]
    finally:
        clear_preview_cache()
        set_app_config_dir_override(previous)


def test_missing_is_st_connects_with_warning_and_allows_null(tmp_path, monkeypatch, db):
    _, market, previous, provider_id = _env(
        tmp_path, monkeypatch, source=_PROVIDER, multiplier=1.0, is_st=False
    )
    try:
        assert db is not None
        record = connect_provider(provider_id, start_sync=False)
        assert record["status"] == "succeeded", record
        assert "st_missing" in record["coverage"]["warnings"]
        assert any("回测无法排除 ST" in str(item) for item in record["coverage"]["warning_texts"])
        assert any(
            "回测无法排除 ST" in str(step.get("message"))
            for step in record["steps"]
            if step.get("name") == "preflight"
        )
        assert load_registry().enabled["bars:1d|SH|1d"] == provider_id
        after = read_daily_bars(market)
        assert after["is_st"].null_count() == after.height
    finally:
        clear_preview_cache()
        set_app_config_dir_override(previous)


def test_missing_required_calendar_blocks_before_any_write(tmp_path, monkeypatch):
    _, market, previous, provider_id = _env(tmp_path, monkeypatch, source=_MISSING_DAILY)
    try:
        before = read_daily_bars(market)
        record = connect_provider(provider_id, start_sync=False)
        assert record["status"] == "failed"
        assert "缺少必需数据集" in record["error"]
        assert load_registry().enabled == {}
        assert read_daily_bars(market).equals(before)
        assert record["sync_task"] is None
    finally:
        clear_preview_cache()
        set_app_config_dir_override(previous)


def test_non_constant_factor_ratio_rejects_and_keeps_data_and_registry(tmp_path, monkeypatch, db):
    provider_dir, market, previous, provider_id = _env(
        tmp_path, monkeypatch, source=_PROVIDER, bad_ratio=True
    )
    try:
        assert db is not None
        before = read_daily_bars(market)
        failed = connect_provider(provider_id, start_sync=False)
        assert failed["status"] == "failed"
        assert "残差" in failed["error"]
        assert failed["rolled_back"] is False
        assert load_registry().enabled == {}
        assert read_daily_bars(market).equals(before)
        assert failed["sync_task"] is None
        assert list_switches(provider_id)

        # Repair external data, then retry the failed switch by its journal id.
        daily = read_sample("bars:1d").filter(
            (pl.col("asset") == "601398.SH") & (pl.col("layer") == "recent")
        )
        adjusted = daily.with_columns((pl.col("adjust") * 2.0).alias("adjust"))
        adjusted.select(list(schema_for("bars:1d").columns)).write_parquet(
            provider_dir / "bars_1d.parquet"
        )
        clear_preview_cache()
        retried = retry_switch(str(failed["switch_id"]), start_sync=False)
        assert retried["status"] == "succeeded", retried
        assert load_registry().enabled["bars:1d|SH|1d"] == provider_id
    finally:
        clear_preview_cache()
        set_app_config_dir_override(previous)


def test_defer_marks_journal_without_enabling_anything(tmp_path, monkeypatch):
    _, _, previous, provider_id = _env(tmp_path, monkeypatch, source=_PROVIDER)
    try:
        deferred = defer_provider(provider_id)
        assert deferred["status"] == "deferred"
        assert latest_switch(provider_id)["status"] == "deferred"
        assert load_registry().enabled == {}
    finally:
        clear_preview_cache()
        set_app_config_dir_override(previous)


def test_failure_after_enable_rolls_back_registry_and_rebased_factors(tmp_path, monkeypatch, db):
    from quantide.service import provider_switch

    _, market, previous, provider_id = _env(tmp_path, monkeypatch, source=_PROVIDER)
    try:
        assert db is not None
        before = read_daily_bars(market)
        monkeypatch.setattr(
            provider_switch,
            "_start_append_sync",
            lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("db down")),
        )
        record = connect_provider(provider_id, start_sync=False)
        assert record["status"] == "failed"
        assert record["rolled_back"] is True
        assert "已回滚" in record["error"]
        assert load_registry().enabled == {}
        assert load_registry().providers[provider_id].status == "PASS"
        assert read_daily_bars(market).equals(before)
    finally:
        clear_preview_cache()
        set_app_config_dir_override(previous)


def test_cancel_old_tasks_only_stops_overlapping_different_provider(monkeypatch):
    from quantide.service import data_sync, provider_switch

    service = data_sync.data_sync_service
    calls: list[str | None] = []

    class _Task:
        def __init__(self, params: data_sync.SyncParams) -> None:
            self._params = params

        def to_params(self) -> dict:
            return self._params.to_dict()

    current: dict[str, _Task] = {
        "task": _Task(
            data_sync.SyncParams(
                dt.date(2024, 1, 2),
                dt.date(2024, 1, 3),
                stages=["daily_bars"],
                provider_id="old_provider",
            )
        )
    }
    monkeypatch.setattr(service, "get_task", lambda task_id: current["task"])
    monkeypatch.setattr(service, "cancel", lambda task_id=None: calls.append(task_id) or True)
    previous_running = service._running_task_id
    try:
        service._running_task_id = "task-1"
        result = provider_switch._cancel_overlapping_tasks("new_provider", {"bars:1d"})
        assert result["cancelled"] == "task-1"
        assert calls == ["task-1"]

        calls.clear()
        service._running_task_id = "task-1"
        result = provider_switch._cancel_overlapping_tasks("old_provider", {"bars:1d"})
        assert result["cancelled"] is None
        assert calls == []

        current["task"] = _Task(
            data_sync.SyncParams(
                dt.date(2024, 1, 2),
                dt.date(2024, 1, 3),
                stages=["daily_basic"],
                provider_id="old_provider",
            )
        )
        service._running_task_id = "task-2"
        result = provider_switch._cancel_overlapping_tasks("new_provider", {"bars:1d"})
        assert result["cancelled"] is None
        assert calls == []
    finally:
        service._running_task_id = previous_running
