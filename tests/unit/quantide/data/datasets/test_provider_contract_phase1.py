"""Phase 1 regressions: 7-method contract, continuity and atomic daily merge."""

from __future__ import annotations

import datetime as dt
import textwrap
from pathlib import Path

import polars as pl
import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.data.datasets.discovery import SkippedProviderReason, discover_providers
from quantide.data.datasets.factor_switch import factor_request_groups
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest
from quantide.data.datasets.samples import load_manifest, read_sample
from quantide.data.datasets.schema import DAILY_STORAGE_SCHEMA, schema_for
from quantide.data.datasets.store import (
    DailyWriteRefused,
    daily_bars_root,
    merge_daily_parts,
    write_daily_bars,
)
from quantide.data.datasets.wind_tunnel import Status, compose_verdict, evaluate_provider
from quantide.service import provider_preview

_BASE_METHODS = {
    "calendar": "read_calendar",
    "security_list": "read_security_list",
    "bars:1d": "read_bars_1d",
    "adj_factor": "read_adj_factor",
    "limit_price": "read_limit_price",
    "bars:30m": "read_bars_30m",
    "st_status": "read_st_status",
}


def _provider_source(
    provider_id: str,
    *,
    omit_method: str | None = None,
    omit_capability: str | None = None,
    unavailable: dict[str, str] | None = None,
) -> str:
    method_lines = []
    for dataset, method in _BASE_METHODS.items():
        if method == omit_method:
            continue
        method_lines.append(f"    def {method}(self, request):")
        method_lines.append(f'        return empty_frame("{dataset}")')
    caps = [
        f'        DatasetCapability(dataset="{dataset}", markets=("SH", "SZ")'
        + (', interval="1d"' if dataset == "bars:1d" else "")
        + "),"
        for dataset in ("calendar", "security_list", "bars:1d", "adj_factor", "limit_price")
        if dataset != omit_capability
    ]
    reasons = dict(unavailable or {})
    if "st_status" not in {
        "calendar", "security_list", "bars:1d", "adj_factor", "limit_price"
    } and "st_status" not in reasons:
        reasons.setdefault("st_status", "test: no PIT ST")
    reasons.setdefault("bars:30m", "test: no 30m bars")
    reason_lines = "".join(
        f'        "{dataset}": "{reason}",\n' for dataset, reason in reasons.items()
    )
    body = "\n".join(method_lines) if method_lines else "    pass"
    return (
        "import polars as pl\n"
        "from quantide.data.datasets.ports import (\n"
        "    DatasetCapability, DatasetRequest, ProviderPlugin,\n"
        ")\n"
        "from quantide.data.datasets.schema import empty_frame\n\n\n"
        "class _Source:\n"
        f"{body}\n\n\n"
        "PROVIDER_PLUGIN = ProviderPlugin(\n"
        f'    provider_id="{provider_id}",\n'
        "    capabilities=(\n"
        + "\n".join(caps)
        + "\n    ),\n"
        "    provider=_Source(),\n"
        "    unavailable_reasons={\n"
        + reason_lines
        + "    },\n"
        ")\n"
    )


_SINGLE_MARKET_PROVIDER = '''
import pathlib

import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin
from quantide.data.datasets.schema import empty_frame, exchange_for_market

_HERE = pathlib.Path(__file__).resolve().parent
_FILES = {
    "calendar": "calendar.parquet",
    "security_list": "security_list.parquet",
    "bars:1d": "bars_1d.parquet",
    "adj_factor": "adj_factor.parquet",
    "limit_price": "limit_price.parquet",
}


class _Source:
    def _serve(self, dataset, request):
        if dataset not in _FILES:
            return empty_frame(dataset)
        frame = pl.read_parquet(_HERE / _FILES[dataset])
        if dataset == "calendar":
            if request.markets and "exchange" in frame.columns:
                exchanges = [exchange_for_market(market) for market in request.markets]
                frame = frame.filter(pl.col("exchange").is_in(exchanges))
            return frame
        if request.markets and "asset" in frame.columns:
            suffix = frame["asset"].cast(pl.Utf8).str.to_uppercase().str.split(".").list.last()
            frame = frame.filter(suffix.is_in([market.upper() for market in request.markets]))
        if request.assets and "asset" in frame.columns:
            frame = frame.filter(pl.col("asset").is_in(list(request.assets)))
        return frame

    def read_calendar(self, request):
        return self._serve("calendar", request)

    def read_security_list(self, request):
        return self._serve("security_list", request)

    def read_bars_1d(self, request):
        return self._serve("bars:1d", request)

    def read_adj_factor(self, request):
        return self._serve("adj_factor", request)

    def read_limit_price(self, request):
        return self._serve("limit_price", request)

    def read_bars_30m(self, request):
        return empty_frame("bars:30m")

    def read_st_status(self, request):
        return empty_frame("st_status")


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="market_sh",
    version="1.0.0",
    capabilities=(
        DatasetCapability(dataset="calendar", markets=("SH",)),
        DatasetCapability(dataset="security_list", markets=("SH",)),
        DatasetCapability(dataset="bars:1d", markets=("SH",), interval="1d"),
        DatasetCapability(dataset="adj_factor", markets=("SH",)),
        DatasetCapability(dataset="limit_price", markets=("SH",)),
    ),
    provider=_Source(),
    unavailable_reasons={
        "bars:30m": "test: no 30m bars",
        "st_status": "test: no PIT ST",
    },
)
'''


def _discover(tmp_path: Path, provider_id: str, source: str):
    config = tmp_path / "config"
    directory = config / "providers"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{provider_id}.py").write_text(source, encoding="utf-8")
    previous = set_app_config_dir_override(config)
    try:
        return discover_providers(directory)
    finally:
        set_app_config_dir_override(previous)


def test_missing_any_of_seven_methods_is_refused(tmp_path):
    for method in ("read_bars_30m", "read_st_status", "read_adj_factor"):
        result = _discover(
            tmp_path / method, "bad_iface", _provider_source("bad_iface", omit_method=method)
        )
        assert result.providers == ()
        assert any(
            item.reason is SkippedProviderReason.INVALID_PROVIDER_INTERFACE
            for item in result.skipped
        )


def test_missing_required_dataset_capability_is_refused(tmp_path):
    result = _discover(
        tmp_path, "partial_req",
        _provider_source("partial_req", omit_capability="adj_factor"),
    )
    assert result.providers == ()
    detail = result.skipped[0].detail
    assert "缺少必需数据集" in detail and "adj_factor" in detail


def test_required_dataset_in_unavailable_reasons_is_refused(tmp_path):
    source = _provider_source(
        "bad_reason", unavailable={"adj_factor": "source lacks it"}
    )
    result = _discover(tmp_path, "bad_reason", source)
    assert result.providers == ()
    assert "必需数据集" in result.skipped[0].detail


def test_optional_unavailable_reasons_allow_empty_and_undeclared_empty_is_inconclusive(tmp_path):
    source = _provider_source(
        "optional_ok",
        unavailable={
            "bars:30m": "source does not provide 30m bars",
            "st_status": "source has no PIT ST status",
        },
    )
    result = _discover(tmp_path / "ok", "optional_ok", source)
    assert [item.provider_id for item in result.providers] == ["optional_ok"]
    loaded = result.get("optional_ok")
    assert loaded is not None

    class _Source:
        def read_st_status(self, request):
            return pl.DataFrame(schema=schema_for("st_status").columns)

    checks, _, _ = evaluate_provider(
        provider_id="optional_ok",
        capability=DatasetCapability(dataset="st_status", markets=("SH", "SZ")),
        request=DatasetRequest(dataset="st_status", markets=("SH",)),
        read=_Source().read_st_status,
        samples=load_manifest(),
        sample_frames={"st_status": read_sample("st_status")},
        unavailable_reason="source has no PIT ST status",
    )
    assert checks[0].status is Status.NOT_APPLICABLE
    assert checks[0].required is False
    assert compose_verdict(checks) is Status.PASS

    checks_missing, _, _ = evaluate_provider(
        provider_id="optional_ok",
        capability=DatasetCapability(dataset="st_status", markets=("SH", "SZ")),
        request=DatasetRequest(dataset="st_status", markets=("SH",)),
        read=lambda request: pl.DataFrame(schema=schema_for("st_status").columns),
        samples=load_manifest(),
        sample_frames={"st_status": read_sample("st_status")},
    )
    verdict = compose_verdict(checks_missing)
    assert verdict in {Status.INCONCLUSIVE, Status.FAIL}


def _adj_expected() -> pl.DataFrame:
    frame = read_sample("adj_factor")
    return frame.filter(pl.col("asset").is_not_null())


def _adj_checks(got: pl.DataFrame):
    expected = _adj_expected()
    capability = DatasetCapability(dataset="adj_factor", markets=("SH", "SZ", "BJ"))
    return evaluate_provider(
        provider_id="probe_adj",
        capability=capability,
        request=DatasetRequest(dataset="adj_factor", markets=("SH", "SZ", "BJ")),
        read=lambda request: got,
        samples=load_manifest(),
        sample_frames={"adj_factor": expected},
    )


def test_adj_factor_continuity_accepts_cumulative_multiple_and_rejects_bad_shapes():
    expected = _adj_expected()
    good = expected.with_columns((pl.col("adjust") * 2.5).alias("adjust"))
    checks, _, first = _adj_checks(good)
    assert first is None
    assert compose_verdict(checks) is Status.PASS

    # Single-event factor: only the first day scaled, breaking multiplicative ratios.
    event = expected.with_columns(
        pl.when(pl.int_range(pl.len()) == 0)
        .then(pl.col("adjust") * 2.0)
        .otherwise(pl.col("adjust"))
        .alias("adjust")
    )
    checks, _, first = _adj_checks(event)
    assert first is not None
    assert first.field == "adjust"
    assert "乘性" in (first.hint or "")
    assert compose_verdict(checks) is Status.FAIL

    inverse = expected.with_columns((1.0 / pl.col("adjust")).alias("adjust"))
    checks, _, first = _adj_checks(inverse)
    assert first is not None
    assert compose_verdict(checks) is Status.FAIL
    assert "非累计乘性" in (first.hint or "")


def test_preview_5636_assets_coverage_bounded_and_factor_only_adj_grouped(tmp_path, monkeypatch):
    from quantide.service import provider_preview as preview_module
    dates = [dt.date(2024, 1, 2), dt.date(2024, 1, 3)]
    assets = [f"{index:06d}.SH" for index in range(5636)]
    old_rows = [
        {"date": day, "asset": asset, "adjust": 1.0}
        for asset in assets
        for day in (dates if asset.endswith("0.SH") else dates[:1])
    ]
    old_daily = pl.DataFrame(old_rows)
    old_daily = old_daily.with_columns(pl.col("date").cast(pl.Date))
    security_list = pl.DataFrame(
        {
            "asset": assets,
            "delist_date": [dt.date(2024, 1, 2) if index < 100 else None for index in range(5636)],
            "list_status": ["D" if index < 100 else "L" for index in range(5636)],
        }
    )
    monkeypatch.setattr(
        preview_module,
        "_local_security_list",
        lambda _home: security_list,
    )

    coverage_requests: list[DatasetRequest] = []
    factor_requests: list[DatasetRequest] = []

    class _Ports:
        def read(self, request):
            if request.dataset == "adj_factor":
                factor_requests.append(request)
            else:
                coverage_requests.append(request)
            return schema_for(request.dataset).empty()

    class _FakeProvider:
        provider_id = "bulk"
        capabilities = tuple(
            DatasetCapability(
                dataset=dataset,
                markets=("SH",),
                interval="1d" if dataset == "bars:1d" else None,
            )
            for dataset in ("calendar", "security_list", "bars:1d", "adj_factor", "limit_price")
        )
        unavailable_reasons = {
            "bars:30m": "no 30m",
            "st_status": "no PIT ST",
        }

        def unavailable_reason(self, dataset):
            return self.unavailable_reasons.get(dataset)

        def ports(self):
            return _Ports()

    provider = _FakeProvider()
    from quantide.service import provider_preview as preview_module

    from quantide.service import provider_preview as preview_module

    monkeypatch.setattr(
        preview_module,
        "_local_security_list",
        lambda _home: security_list,
    )
    coverage, requests = preview_module._assess_coverage(provider)
    assert coverage["required"] == [
        "calendar",
        "security_list",
        "bars:1d",
        "adj_factor",
        "limit_price",
    ]
    for request in requests:
        assert len(request["assets"]) <= 20
    assert not any(len(request["assets"]) > 100 for request in requests)
    assert all(request.dataset != "adj_factor" for request in coverage_requests)

    groups = factor_request_groups(
        old_daily,
        delisted_assets={asset for asset in assets[:100]},
    )
    assert len(groups) == 2
    assert sum(len(assets_group) for _, assets_group in groups) == 5536
    assert all(len(assets_group) <= 5536 for _, assets_group in groups)

    factor_requests.clear()
    factor = preview_module._assess_factor(provider, str(tmp_path), old_daily, None)
    assert factor["skipped_delisted_assets"] == 100
    assert len(factor["assets"]) == 0
    assert len(factor_requests) == 12
    assert all(request.dataset == "adj_factor" for request in factor_requests)
    assert all(request.start == request.end for request in factor_requests)
    assert sum(len(request.assets) for request in factor_requests) == 5536
    assert all(len(request.assets) <= 500 for request in factor_requests)
    assert not any(request.dataset in {"bars:1d", "limit_price", "st_status"} for request in factor_requests)


def test_single_market_provider_preview_scopes_factor_requests_and_plan(tmp_path):
    config = tmp_path / "config"
    home = tmp_path / "market"
    providers = config / "providers"
    providers.mkdir(parents=True)
    read_sample("calendar").write_parquet(providers / "calendar.parquet")
    read_sample("security_list").write_parquet(providers / "security_list.parquet")
    read_sample("bars:1d").write_parquet(providers / "bars_1d.parquet")
    read_sample("adj_factor").with_columns((pl.col("adjust") * 2.0).alias("adjust")).write_parquet(
        providers / "adj_factor.parquet"
    )
    read_sample("limit_price").write_parquet(providers / "limit_price.parquet")
    (providers / "market_sh.py").write_text(_SINGLE_MARKET_PROVIDER, encoding="utf-8")

    assets = ["600519.SH", "000001.SZ"]
    bars = read_sample("bars:1d").filter(pl.col("asset").is_in(assets))
    adjust = read_sample("adj_factor").filter(pl.col("asset").is_in(assets))
    limits = read_sample("limit_price").filter(pl.col("asset").is_in(assets))
    local = (
        bars.join(adjust.select(["date", "asset", "adjust"]), on=["date", "asset"], how="inner")
        .join(
            limits.select(["date", "asset", "up_limit", "down_limit"]),
            on=["date", "asset"],
            how="inner",
        )
        .with_columns(pl.lit(False).alias("is_st"))
        .select(
            [
                "date",
                "asset",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "amount",
                "adjust",
                "is_st",
                "up_limit",
                "down_limit",
            ]
        )
    )
    assert set(local["asset"].unique().to_list()) == set(assets)
    write_daily_bars(local, home)

    previous = set_app_config_dir_override(config)
    try:
        outcome = provider_preview.run_provider_preview(
            "market_sh", directory=providers, data_home=home, timeout=60.0
        )
    finally:
        set_app_config_dir_override(previous)
    assert outcome.ok, outcome.error
    result = outcome.value
    assert result is not None and result["status"] == "ok", result
    coverage = result["coverage"]
    assert coverage["approved"] is True, coverage
    assert "daily_only" in coverage["warnings"]
    assert "st_missing" in coverage["warnings"]

    factor = result["factor"]
    assert factor["ok"] is True, factor
    assert factor["errors"] == []
    requested_assets = [
        asset for request in factor["requests"] for asset in request["assets"]
    ]
    assert requested_assets and all(asset.endswith(".SH") for asset in requested_assets)
    assert all(request["markets"] == ["SH"] for request in factor["requests"])
    assert all(request["start"] == request["end"] for request in factor["requests"])
    plan_assets = {item["asset"] for item in factor["assets"]}
    assert plan_assets == {"600519.SH"}
    assert all(
        item["multiplier"] == pytest.approx(2.0) for item in factor["assets"]
    )


def _optional_preview_provider(optional: str, frames: dict[str, pl.DataFrame]):
    from quantide.data.datasets.schema import OPTIONAL_DATASETS

    class _Ports:
        def read(self, request):
            if request.dataset in frames:
                return frames[request.dataset]
            return read_sample(request.dataset)

    class _Provider:
        provider_id = "optional_preview"
        capabilities = tuple(
            DatasetCapability(
                dataset=dataset,
                markets=("SH",),
                interval="1d" if dataset == "bars:1d" else (
                    "30m" if dataset == "bars:30m" else None
                ),
            )
            for dataset in (
                "calendar",
                "security_list",
                "bars:1d",
                "adj_factor",
                "limit_price",
                optional,
            )
        )
        unavailable_reasons = {
            dataset: f"no {dataset}" for dataset in OPTIONAL_DATASETS if dataset != optional
        }

        def unavailable_reason(self, dataset):
            return self.unavailable_reasons.get(dataset)

        def ports(self):
            return _Ports()

    return _Provider()


def test_preview_does_not_drop_declared_optional_empty_or_failed_frames():
    from quantide.data.datasets.provider_coverage import blocking_text

    bars_30m = read_sample("bars:30m")
    st_status = read_sample("st_status")
    cases = [
        ("bars:30m", read_sample("bars:30m").head(0)),
        ("bars:30m", {"_error": "RuntimeError: upstream timeout"}),
        ("st_status", st_status.head(0)),
        ("st_status", st_status.drop("is_st")),
    ]
    for optional, frame in cases:
        frames = {optional: frame}
        if isinstance(frame, dict):
            class _RaisingPorts:
                def read(self, request):
                    if request.dataset == optional:
                        raise RuntimeError("upstream timeout")
                    return read_sample(request.dataset)

            provider = _optional_preview_provider(optional, {})
            provider.ports = lambda: _RaisingPorts()
        else:
            provider = _optional_preview_provider(optional, frames)
        coverage, _ = provider_preview._assess_coverage(provider)
        assert coverage["approved"] is False, (optional, frame, coverage)
        assert optional in blocking_text(coverage)
        assert "unavailable_reasons" in blocking_text(coverage)

    valid_frames = {"bars:30m": bars_30m, "st_status": st_status}
    for optional in ("bars:30m", "st_status"):
        provider = _optional_preview_provider(optional, {optional: valid_frames[optional]})
        coverage, _ = provider_preview._assess_coverage(provider)
        assert coverage["approved"] is True, (optional, coverage)


def test_coverage_window_clamps_provider_range_to_sample_bounds():
    sample_start, sample_end = provider_preview._manifest_window("bars:1d")
    wide = DatasetCapability(
        dataset="bars:1d",
        markets=("SH",),
        interval="1d",
        start="2010-01-01",
        end="2026-12-31",
    )
    assert provider_preview._coverage_window(wide, "bars:1d") == (sample_start, sample_end)
    request = provider_preview._coverage_request("bars:1d", wide)
    assert (request.start, request.end) == (sample_start, sample_end)

    partial = DatasetCapability(
        dataset="bars:1d",
        markets=("SH",),
        interval="1d",
        start="2024-06-01",
        end="2025-01-31",
    )
    assert provider_preview._coverage_window(partial, "bars:1d") == (
        "2024-06-01",
        "2025-01-31",
    )
    disjoint = DatasetCapability(
        dataset="bars:1d",
        markets=("SH",),
        interval="1d",
        start="1990-01-01",
        end="1991-12-31",
    )
    assert provider_preview._coverage_window(disjoint, "bars:1d") == (
        "1990-01-01",
        "1991-12-31",
    )


def test_preview_market_filter_covers_limit_price_and_st_status():
    for dataset in ("limit_price", "st_status"):
        frame = read_sample(dataset)
        filtered = provider_preview._filter_preview_markets(frame, dataset, ("SH",))
        assert not filtered.is_empty()
        assert all(asset.endswith(".SH") for asset in filtered["asset"].to_list())


def test_atomic_daily_merge_fixed_12_columns_and_reject_missing_adjust(tmp_path):
    bars = read_sample("bars:1d").filter(pl.col("sec_type") == "stock")
    adjust = read_sample("adj_factor")
    limit = read_sample("limit_price")
    st = read_sample("st_status")
    # limit sample starts later than bars; use overlapping bar rows.
    keys = limit.filter(
        (pl.col("up_limit") > 0) & (pl.col("down_limit") > 0)
    ).select(["date", "asset"]).unique()
    bars = bars.join(keys, on=["date", "asset"], how="semi")
    adjust = adjust.join(keys, on=["date", "asset"], how="semi")
    merged = merge_daily_parts(bars, adjust, limit, st)
    assert list(merged.columns) == list(DAILY_STORAGE_SCHEMA)
    assert merged["adjust"].null_count() == 0
    assert (merged["adjust"] > 0).all()
    assert merged["up_limit"].null_count() == 0
    assert merged["down_limit"].null_count() == 0

    broken = adjust.with_columns(pl.lit(None, dtype=pl.Float64).alias("adjust"))
    with pytest.raises(DailyWriteRefused, match="adjust"):
        merge_daily_parts(bars, broken, limit, st)

    home = tmp_path / "market"
    written = write_daily_bars(merged, home)
    assert written == merged.height
    files = sorted(daily_bars_root(home).rglob("*.parquet"))
    assert files
    for path in files:
        assert list(pl.read_parquet(path).columns) == list(DAILY_STORAGE_SCHEMA)


def test_atomic_merge_without_st_keeps_null_and_missing_adjust_never_written(tmp_path):
    from quantide.data.models.daily_bars import DailyBars

    bars = read_sample("bars:1d").filter(pl.col("sec_type") == "stock")
    adjust = read_sample("adj_factor")
    limit = read_sample("limit_price")
    keys = limit.filter(
        (pl.col("up_limit") > 0) & (pl.col("down_limit") > 0)
    ).select(["date", "asset"]).unique()
    bars = bars.join(keys, on=["date", "asset"], how="semi")
    adjust = adjust.join(keys, on=["date", "asset"], how="semi")
    merged = merge_daily_parts(bars, adjust, limit, None)
    assert merged["is_st"].null_count() == merged.height

    home = tmp_path / "market"
    write_daily_bars(merged, home)
    calendar_path = home / "data" / "calendar.parquet"
    calendar_path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"date": sorted(set(bars["date"].to_list()))}).with_columns(
        pl.col("date").cast(pl.Date), pl.lit(1).alias("is_open")
    ).write_parquet(calendar_path)

    reader = DailyBars()
    reader.connect(daily_bars_root(home), calendar_path, fetch_missing=False)
    frame = reader.get_bars_in_range(dt.date(2016, 1, 1), dt.date(2026, 12, 31), adjust=None)
    assert list(frame.columns) == list(DAILY_STORAGE_SCHEMA)
    assert frame["adjust"].null_count() == 0
    assert frame["is_st"].null_count() == frame.height

    bad = merged.with_columns(pl.lit(None, dtype=pl.Float64).alias("adjust"))
    other_home = tmp_path / "other"
    with pytest.raises(DailyWriteRefused):
        write_daily_bars(bad, other_home)
    assert not list(daily_bars_root(other_home).rglob("*.parquet"))


def test_unavailable_30m_does_not_replace_existing_enabled_minute_source(tmp_path):
    from quantide.data.datasets.registry import enable_provider, record_check
    from quantide.service import provider_switch
    from quantide.service.provider_switch import _target_keys

    config = tmp_path / "config"
    previous = set_app_config_dir_override(config)
    try:
        old_caps = (DatasetCapability(dataset="bars:30m", markets=("SH",), interval="30m"),)
        record_check(
            provider_id="old30m",
            version="1.0.0",
            source_hash="hash",
            sample_version="v3",
            sample_digest="digest",
            checker_version="c",
            fingerprint="fp",
            status="PASS",
            capabilities=old_caps,
        )
        enable_provider("old30m", dataset="bars:30m", market="SH", interval="30m")
        from quantide.data.datasets.ports import ProviderPlugin
        from quantide.data.datasets.schema import empty_frame

        class _No30m:
            def read_calendar(self, request):
                return empty_frame("calendar")

            def read_security_list(self, request):
                return empty_frame("security_list")

            def read_bars_1d(self, request):
                return empty_frame("bars:1d")

            def read_adj_factor(self, request):
                return empty_frame("adj_factor")

            def read_limit_price(self, request):
                return empty_frame("limit_price")

            def read_bars_30m(self, request):
                return empty_frame("bars:30m")

            def read_st_status(self, request):
                return empty_frame("st_status")

        caps = tuple(
            DatasetCapability(
                dataset=dataset,
                markets=("SH",),
                interval="1d" if dataset == "bars:1d" else (
                    "30m" if dataset == "bars:30m" else None
                ),
            )
            for dataset in ("calendar", "security_list", "bars:1d", "adj_factor", "limit_price")
        )
        plugin = ProviderPlugin(
            provider_id="new_source",
            capabilities=caps,
            provider=_No30m(),
            unavailable_reasons={
                "bars:30m": "source does not provide 30m bars",
                "st_status": "source has no PIT ST",
            },
        )
        from quantide.data.datasets.registry import RegistryState

        loaded = type("Loaded", (), {})()
        loaded.capabilities = plugin.capabilities
        loaded.provider_id = plugin.provider_id
        loaded.unavailable_reasons = plugin.unavailable_reasons
        keys = _target_keys(plugin.capabilities)
        assert not any(key.startswith("bars:30m|") for key in keys)
        state = RegistryState()
        params, start, end, stages = provider_switch._build_append_params(
            plugin.capabilities, "sw1", "new_source", {}, None, None
        )
        assert "minute_bars" not in stages and params.include_minute is False
        assert provider_switch._target_keys(old_caps) == ["bars:30m|SH|30m"]
    finally:
        set_app_config_dir_override(previous)
