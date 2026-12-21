"""Provider connection switch: isolated preview, factor rebase, enable, rollback."""

from __future__ import annotations

import datetime as dt
import textwrap
from pathlib import Path

import polars as pl
import pytest

from tests.support.provider_fixture import adapt_provider_source, all_caps

from quantide.config.paths import set_app_config_dir_override
from quantide.data.datasets.ports import DatasetCapability
from quantide.data.datasets.registry import load_registry, record_check
from quantide.data.datasets.samples import SAMPLE_VERSION, load_manifest, read_sample
from quantide.data.datasets.schema import schema_for
from quantide.data.datasets.store import read_daily_bars, write_daily_bars
from quantide.data.datasets.wind_tunnel import CHECKER_VERSION, provider_fingerprint
from tests.support.provider_fixture import adapt_provider_source, all_caps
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
    bars = read_sample("bars:1d").filter(
        (pl.col("asset") == "601398.SH") & (pl.col("layer") == "recent")
    )
    adj = read_sample("adj_factor").filter(pl.col("asset") == "601398.SH")
    limits = read_sample("limit_price").filter(pl.col("asset") == "601398.SH")
    st = read_sample("st_status").filter(pl.col("asset") == "601398.SH")
    frame = (
        bars.join(adj.select(["date", "asset", "adjust"]), on=["date", "asset"], how="left")
        .join(limits.select(["date", "asset", "up_limit", "down_limit"]), on=["date", "asset"], how="left")
    )
    if is_st:
        frame = frame.join(st.select(["date", "asset", "is_st"]), on=["date", "asset"], how="left")
    else:
        frame = frame.with_columns(pl.lit(None, dtype=pl.Boolean).alias("is_st"))
    order = ["date", "asset", "open", "high", "low", "close", "volume", "amount",
             "adjust", "is_st", "up_limit", "down_limit"]
    return frame.select(order)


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
    for dataset in ("calendar", "security_list", "adj_factor", "limit_price", "st_status"):
        read_sample(dataset).write_parquet(
            provider_dir / f"{dataset.replace(':', '_')}.parquet"
        )
    daily = _daily_rows(is_st=is_st)
    old = daily
    write_daily_bars(old, market)
    seed_adj = read_sample("adj_factor")
    base_asset = "601398.SH"
    factor_subset = seed_adj.filter(pl.col("asset") == base_asset).with_columns(
        pl.col("adjust").alias("adjust")
    )
    if factor_subset.is_empty():
        base_asset = seed_adj["asset"][0]
        factor_subset = seed_adj.filter(pl.col("asset") == base_asset)
    if bad_ratio:
        adjusted_factors = factor_subset.with_columns(
            pl.when(pl.int_range(pl.len()) == pl.len() - 1)
            .then(0.0)
            .otherwise(pl.col("adjust") * multiplier)
            .alias("adjust")
        )
    else:
        adjusted_factors = factor_subset.with_columns(
            (pl.col("adjust") * multiplier).alias("adjust")
        )
    read_sample("adj_factor").filter(~pl.col("asset").is_in([base_asset])).write_parquet(
        provider_dir / "adj_factor.parquet"
    )
    adjusted_factors.select(read_sample("adj_factor").columns).vstack(
        read_sample("adj_factor").filter(pl.col("asset") != base_asset)
    ).write_parquet(provider_dir / "adj_factor.parquet")
    adjusted = daily.drop("adjust") if "adjust" in daily.columns else daily
    adjusted.write_parquet(provider_dir / "bars_1d.parquet")
    provider_id = "good_all"
    source = textwrap.dedent(source).replace("{provider_id}", provider_id)
    adapted = adapt_provider_source(source, provider_dir)
    if 'DatasetCapability(dataset="calendar", markets=("SH", "SZ")),' not in textwrap.dedent(source):
        adapted = adapted.replace(
            'DatasetCapability(dataset="calendar", markets=("SH", "SZ"),),', ""
        )
    source = adapted
    path = provider_dir / f"{provider_id}.py"
    path.write_text(source, encoding="utf-8")
    from tests.support.provider_fixture import all_caps

    caps = all_caps(("SH", "SZ"))
    _register(provider_id, path, caps)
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
        assert preview["factor"]["assets"][0]["overlap_days"] == 1
        assert preview["factor"]["skipped_delisted_assets"] >= 0
        assert all(item["start"] == item["end"] for item in preview["factor"]["requests"])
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
        assert any("bars:30m" in str(item) for item in record["coverage"]["warning_texts"])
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
        assert "daily_only" in record["coverage"]["warnings"]
        assert any(
            "30 分钟" in str(step.get("message"))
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
        assert "当前声明无法确认" in record["error"] or "缺少必需数据集" in record["error"]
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
        assert "非正" in failed["error"] or "有限正数" in failed["error"]
        assert failed["rolled_back"] is False
        assert load_registry().enabled == {}
        assert read_daily_bars(market).equals(before)
        assert failed["sync_task"] is None
        assert list_switches(provider_id)

        # Repair external data, then retry the failed switch by its journal id.
        factors = read_sample("adj_factor").with_columns(
            (pl.col("adjust") * 2.0).alias("adjust")
        )
        factors.select(list(schema_for("adj_factor").columns)).write_parquet(
            provider_dir / "adj_factor.parquet"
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
