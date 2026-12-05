"""External factor plugin discovery and computation contracts."""

from __future__ import annotations

import datetime as dt
import os
import py_compile
import tempfile
import textwrap
from pathlib import Path

import polars as pl
import pytest

from quantide.factors import plugins
from quantide.factors.registry import (
    compute_feature_panel,
    feature_groups,
    resolve_feature_selection,
)
from quantide.service.backtest_params import default_backtest_params


@pytest.fixture(autouse=True)
def _clear_plugin_cache():
    plugins.clear_plugin_cache()
    yield
    plugins.clear_plugin_cache()


def _write(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


def _valid_plugin(factor_id: str = "ai_close_open") -> str:
    return f"""
from quantide.factors.plugins import FactorPlugin

FACTOR_PLUGIN = FactorPlugin(
    factor_id="{factor_id}",
    display_name="AI close/open",
    compute=lambda panel: panel["close"] / panel["open"],
    required_columns=("open", "close"),
    formula="close / open",
    principle="demonstration plugin",
    example="close/open",
)
"""


def test_discovers_valid_plugin_and_source_hash(tmp_path: Path) -> None:
    _write(tmp_path, "ai_close_open.py", _valid_plugin())

    result = plugins.discover_factor_plugins(tmp_path)

    assert result.external_plugins[0].factor_id == "ai_close_open"
    assert result.external_plugins[0].source_hash
    assert result.skipped == ()


def test_bad_files_are_isolated_with_structured_reasons(tmp_path: Path) -> None:
    _write(tmp_path, "valid.py", _valid_plugin())
    _write(tmp_path, "syntax.py", "def broken(:\n    pass\n")
    _write(tmp_path, "missing.py", "VALUE = 1\n")
    _write(tmp_path, "builtin.py", _valid_plugin("ma20_slope"))
    _write(tmp_path, "dupe_a.py", _valid_plugin("ai_dupe"))
    _write(tmp_path, "dupe_b.py", _valid_plugin("ai_dupe"))

    result = plugins.discover_factor_plugins(tmp_path)

    assert sorted(plugin.factor_id for plugin in result.external_plugins) == [
        "ai_close_open",
        "ai_dupe",
    ]
    reasons = {Path(item.file_path).name: item.reason for item in result.skipped}
    assert reasons["syntax.py"] is plugins.SkippedFactorReason.SYNTAX_ERROR
    assert reasons["missing.py"] is plugins.SkippedFactorReason.MISSING_PLUGIN_DECLARATION
    assert reasons["builtin.py"] is plugins.SkippedFactorReason.BUILTIN_ID_CONFLICT
    assert reasons["dupe_b.py"] is plugins.SkippedFactorReason.DUPLICATE_PLUGIN_ID


def test_discovery_isolates_system_exit(tmp_path: Path) -> None:
    _write(tmp_path, "valid.py", _valid_plugin())
    _write(tmp_path, "exit.py", "raise SystemExit(7)\n")

    result = plugins.discover_factor_plugins(tmp_path)

    assert [plugin.factor_id for plugin in result.external_plugins] == ["ai_close_open"]
    skipped = {Path(item.file_path).name: item for item in result.skipped}
    assert skipped["exit.py"].reason is plugins.SkippedFactorReason.IMPORT_ERROR
    assert "SystemExit" in skipped["exit.py"].detail


def test_discovery_enforces_import_timeout(tmp_path: Path, monkeypatch) -> None:
    _write(tmp_path, "slow.py", "import time\ntime.sleep(30)\n")
    monkeypatch.setenv("QUANTIDE_FACTOR_PLUGIN_TIMEOUT", "0.5")

    result = plugins.discover_factor_plugins(tmp_path)

    assert result.external_plugins == ()
    assert result.skipped[0].reason is plugins.SkippedFactorReason.IMPORT_TIMEOUT


def test_source_checkout_directory_is_rejected() -> None:
    result = plugins.discover_factor_plugins(Path.cwd() / "quantide")

    assert result.external_plugins == ()
    assert result.skipped[0].reason is plugins.SkippedFactorReason.SOURCE_CHECKOUT_REJECTED


def test_interval_filtering_allows_coarse_to_fine_but_rejects_fine_to_coarse(
    tmp_path: Path, monkeypatch
) -> None:
    """D-40: 30m may use 1d factors; 1d may not use 30m factors."""
    _write(
        tmp_path,
        "ai_intraday.py",
        """
        from quantide.factors.plugins import FactorPlugin

        FACTOR_PLUGIN = FactorPlugin(
            factor_id="ai_intraday",
            display_name="intraday",
            compute=lambda panel: panel["close"],
            required_columns=("close",),
            bar_interval="30m",
        )
        """,
    )

    monkeypatch.setattr("quantide.config.settings.get_factor_dir", lambda: str(tmp_path))
    plugins.clear_plugin_cache()
    discovery = plugins.discover_factor_plugins(tmp_path)
    assert "ai_intraday" in feature_groups("30m")["自定义因子"]
    intraday_ids = [name for names in feature_groups("30m").values() for name in names]
    assert "ma20_slope" not in intraday_ids
    assert resolve_feature_selection(["ai_intraday"], "30m") == ["ai_intraday"]
    # Coarse -> fine is allowed: a 30m strategy may use the daily factor (D-40).
    assert resolve_feature_selection(["ma20_slope"], "30m") == ["ma20_slope"]
    # Fine -> coarse is still rejected: a 1d strategy may not use a 30m factor.
    with pytest.raises(ValueError, match="周期"):
        resolve_feature_selection(["ai_intraday"], "1d")
    assert discovery.external_plugins[0].bar_interval == "30m"


class _IntradayStrategy:
    BAR_INTERVAL = "30m"


def test_default_backtest_params_follow_strategy_interval() -> None:
    """D-40: a 30m strategy's default factor set is the built-in 30m factors."""
    from quantide.factors.minute_factors import MINUTE_FACTOR_IDS

    defaults = default_backtest_params(_IntradayStrategy)

    assert defaults["features"] == list(MINUTE_FACTOR_IDS)


def test_hfq_plugin_cannot_request_reserved_adjust_column(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "ai_bad_adjust.py",
        """
        from quantide.factors.plugins import FactorPlugin

        FACTOR_PLUGIN = FactorPlugin(
            factor_id="ai_bad_adjust",
            display_name="bad",
            compute=lambda panel: panel["adjust"],
            required_columns=("adjust",),
            price_adjustment="hfq",
            warmup_bars=0,
        )
        """,
    )
    plugin = plugins.discover_factor_plugins(tmp_path).external_plugins[0]
    panel = pl.DataFrame(
        {
            "date": [dt.date(2025, 1, 2)],
            "asset": ["600001.SH"],
            "close": [10.0],
            "adjust": [2.0],
        }
    )

    with pytest.raises(plugins.PluginContractError, match="adjust"):
        plugins.compute_plugin(panel, plugin)


def test_compute_receives_adjusted_prices_without_adjust_column(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "ai_adjust_aware.py",
        """
        from quantide.factors.plugins import FactorPlugin

        def _compute(panel):
            assert "adjust" not in panel.columns
            return panel["close"]

        FACTOR_PLUGIN = FactorPlugin(
            factor_id="ai_adjust_aware",
            display_name="adjust aware",
            compute=_compute,
            required_columns=("close",),
            price_adjustment="hfq",
            warmup_bars=0,
        )
        """,
    )
    panel = pl.DataFrame(
        {
            "date": [dt.date(2025, 1, 2)],
            "asset": ["600001.SH"],
            "close": [10.0],
            "adjust": [2.0],
        }
    )

    plugin = plugins.discover_factor_plugins(tmp_path).external_plugins[0]
    computed = plugins.compute_plugin(panel, plugin)

    assert computed["ai_adjust_aware"][0] == pytest.approx(20.0)


def test_compute_rejects_partial_dataframe_keys(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "ai_partial.py",
        """
        import polars as pl

        from quantide.factors.plugins import FactorPlugin

        FACTOR_PLUGIN = FactorPlugin(
            factor_id="ai_partial",
            display_name="partial",
            compute=lambda panel: (
                panel.select("asset", "date")
                .head(1)
                .with_columns(pl.lit(1.0).alias("ai_partial"))
            ),
            required_columns=("close",),
            warmup_bars=0,
        )
        """,
    )
    panel = pl.DataFrame(
        {
            "date": [dt.date(2025, 1, 2), dt.date(2025, 1, 3)],
            "asset": ["600001.SH", "600001.SH"],
            "close": [10.0, 11.0],
        }
    )

    plugin = plugins.discover_factor_plugins(tmp_path).external_plugins[0]
    with pytest.raises(plugins.PluginContractError, match="行数"):
        plugins.compute_plugin(panel, plugin)


def test_verified_source_bytes_beat_stale_adjacent_pyc(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "ai_pyc.py",
        """
        import polars as pl
        from quantide.factors.plugins import FactorPlugin

        FACTOR_PLUGIN = FactorPlugin(
            factor_id="ai_pyc",
            display_name="pyc",
            compute=lambda panel: panel["close"] * 1,
            required_columns=("close",),
            warmup_bars=0,
        )
        """,
    )
    py_compile.compile(str(path), doraise=True)
    before = plugins.load_factor_plugin(path)
    old_mtime = path.stat().st_mtime_ns
    path.write_text(path.read_text().replace("* 1", "* 2"), encoding="utf-8")
    os.utime(path, ns=(old_mtime, old_mtime))
    plugins.clear_plugin_cache()
    after = plugins.load_factor_plugin(path)
    frame = pl.DataFrame({"date": [dt.date(2025, 1, 2)], "asset": ["A"], "close": [10.0]})

    assert before.source_hash != after.source_hash
    assert plugins.compute_plugin(frame, after)["ai_pyc"][0] == pytest.approx(20.0)


def test_source_change_invalidates_cache_and_hash(tmp_path: Path) -> None:
    path = _write(tmp_path, "ai_close_open.py", _valid_plugin())
    first = plugins.discover_factor_plugins(tmp_path)

    _write(tmp_path, "ai_close_open.py", _valid_plugin() + "\n# changed\n")
    second = plugins.discover_factor_plugins(tmp_path)

    assert first.external_plugins[0].source_hash != second.external_plugins[0].source_hash
    assert path.exists()


def test_compute_applies_hfq_only_when_declared() -> None:
    plugin = plugins.FactorPlugin(
        factor_id="ai_close",
        display_name="AI close",
        compute=lambda panel: panel["close"],
        required_columns=("close",),
    )
    panel = pl.DataFrame(
        {
            "date": [dt.date(2025, 1, 2)],
            "asset": ["600001.SH"],
            "open": [5.0],
            "close": [10.0],
            "adjust": [2.0],
        }
    )

    computed = plugins.compute_plugin(panel, plugin)
    raw = plugins.compute_plugin(
        panel,
        plugins.FactorPlugin(
            factor_id=plugin.factor_id,
            display_name=plugin.display_name,
            compute=plugin.compute,
            required_columns=plugin.required_columns,
            price_adjustment="raw",
        ),
    )

    assert computed["ai_close"][0] == pytest.approx(20.0)
    assert raw["ai_close"][0] == pytest.approx(10.0)


def test_registry_merges_plugin_into_feature_panel(tmp_path: Path, monkeypatch) -> None:
    _write(tmp_path, "ai_close_open.py", _valid_plugin())
    monkeypatch.setattr("quantide.config.settings.get_factor_dir", lambda: str(tmp_path))
    plugins.clear_plugin_cache()
    panel = pl.DataFrame(
        {
            "date": [dt.date(2025, 1, 2)],
            "asset": ["600001.SH"],
            "open": [5.0],
            "high": [11.0],
            "low": [4.0],
            "close": [10.0],
            "volume": [100.0],
            "amount": [1000.0],
            "adjust": [1.0],
        }
    )

    result = compute_feature_panel(panel, ["ai_close_open"])

    assert "ai_close_open" in result.columns
    assert result["ai_close_open"][0] == pytest.approx(2.0)
    assert "自定义因子" in feature_groups()
    assert "ai_close_open" in default_backtest_params()["features"]


def test_compute_feature_panel_applies_adjust_once(tmp_path: Path, monkeypatch) -> None:
    _write(
        tmp_path,
        "ai_hfq_close.py",
        """
        from quantide.factors.plugins import FactorPlugin

        FACTOR_PLUGIN = FactorPlugin(
            factor_id="ai_hfq_close",
            display_name="hfq close",
            compute=lambda panel: panel["close"],
            required_columns=("close",),
            price_adjustment="hfq",
        )
        """,
    )
    _write(
        tmp_path,
        "ai_raw_close.py",
        """
        from quantide.factors.plugins import FactorPlugin

        FACTOR_PLUGIN = FactorPlugin(
            factor_id="ai_raw_close",
            display_name="raw close",
            compute=lambda panel: panel["close"],
            required_columns=("close",),
            price_adjustment="raw",
        )
        """,
    )
    monkeypatch.setattr("quantide.config.settings.get_factor_dir", lambda: str(tmp_path))
    plugins.clear_plugin_cache()
    start = dt.date(2025, 1, 2)
    rows = []
    for index in range(12):
        close = 10.0 + index
        rows.append(
            {
                "date": start + dt.timedelta(days=index),
                "asset": "600001.SH",
                "open": close - 0.5,
                "high": close + 0.5,
                "low": close - 0.8,
                "close": close,
                "volume": 1000.0,
                "amount": 10000.0,
                "adjust": 2.0,
            }
        )

    result = compute_feature_panel(pl.DataFrame(rows)).sort(["asset", "date"])

    assert result["ai_hfq_close"].to_list() == pytest.approx([row["close"] * 2.0 for row in rows])
    assert result["ai_raw_close"].to_list() == pytest.approx([row["close"] for row in rows])


def test_worker_input_frame_adjusts_hfq_once_and_keeps_raw_provenance() -> None:
    panel = pl.DataFrame(
        {
            "date": [dt.date(2025, 1, 2)],
            "asset": ["600001.SH"],
            "open": [9.0],
            "high": [11.0],
            "low": [8.0],
            "close": [10.0],
            "volume": [1000.0],
            "amount": [10000.0],
            "adjust": [2.0],
        }
    )

    projected = plugins.worker_input_frame(panel, ("close",))

    assert projected.columns == ["asset", "date", "close"]
    assert projected["close"][0] == pytest.approx(20.0)
    raw = plugins.worker_input_frame(panel, ("close",), price_adjustment="raw")
    assert raw.columns == ["asset", "date", "close", "adjust"]
    assert raw["close"][0] == pytest.approx(10.0)
    intraday = plugins.worker_input_frame(
        panel.rename({"date": "dt"}), ("close",), bar_interval="30m"
    )
    assert intraday.columns == ["asset", "dt", "close"]
    assert intraday["close"][0] == pytest.approx(20.0)


def test_worker_input_frame_ships_only_declared_columns_never_derived_ones() -> None:
    """Derived factor columns must not ride along: each input is opt-in."""
    panel = pl.DataFrame(
        {
            "date": [dt.date(2025, 1, 2)],
            "asset": ["600001.SH"],
            "open": [9.0],
            "high": [11.0],
            "low": [8.0],
            "close": [10.0],
            "volume": [1000.0],
            "amount": [10000.0],
            "adjust": [2.0],
            "custom_signal": [0.25],
            "bias_5": [0.01],
        }
    )

    projected = plugins.worker_input_frame(panel, ("close",), price_adjustment="raw")

    assert projected.columns == ["asset", "date", "close", "adjust"]
    assert "custom_signal" not in projected.columns
    assert "bias_5" not in projected.columns
    assert "amount" not in projected.columns
    assert "open" not in projected.columns


def test_worker_input_frame_keeps_explicitly_declared_extension_column() -> None:
    panel = pl.DataFrame(
        {
            "date": [dt.date(2025, 1, 2)],
            "asset": ["600001.SH"],
            "close": [10.0],
            "adjust": [2.0],
            "custom_signal": [0.25],
            "bias_5": [0.01],
        }
    )

    projected = plugins.worker_input_frame(
        panel, ("close", "custom_signal"), price_adjustment="raw"
    )

    assert projected.columns == ["asset", "date", "close", "custom_signal", "adjust"]
    assert projected["custom_signal"][0] == pytest.approx(0.25)


def test_narrowed_worker_panel_matches_full_output_and_dtypes() -> None:
    panel = pl.DataFrame(
        {
            "date": [dt.date(2025, 1, 2), dt.date(2025, 1, 3)],
            "asset": ["600001.SH", "600001.SH"],
            "open": [9.0, 9.5],
            "high": [11.0, 11.5],
            "low": [8.0, 8.5],
            "close": [10.0, 10.5],
            "volume": [1000.0, 1100.0],
            "amount": [10000.0, 11000.0],
            "adjust": [2.0, 2.0],
        }
    )
    plugin = plugins.FactorPlugin(
        factor_id="ai_hfq_close",
        display_name="AI hfq close",
        compute=lambda frame: frame["close"],
        required_columns=("close",),
    )

    full = plugins.compute_plugin(panel, plugin)
    narrowed_panel = plugins.worker_input_frame(panel, plugin.required_columns)
    narrowed = plugins.compute_plugin(narrowed_panel, plugin)

    assert full.equals(narrowed)
    assert full.schema == narrowed.schema
    assert full["ai_hfq_close"].to_list() == pytest.approx([20.0, 21.0])


def test_worker_input_frame_rejects_missing_declared_column() -> None:
    panel = pl.DataFrame({"date": [dt.date(2025, 1, 2)], "asset": ["600001.SH"]})

    with pytest.raises(plugins.PluginContractError, match="close"):
        plugins.worker_input_frame(panel, ("close",))


def test_remote_compute_sends_only_declared_columns(monkeypatch) -> None:
    from dataclasses import asdict
    from types import SimpleNamespace

    panel = pl.DataFrame(
        {
            "date": [dt.date(2025, 1, 2), dt.date(2025, 1, 3)],
            "asset": ["600001.SH", "600001.SH"],
            "open": [9.0, 9.5],
            "high": [11.0, 11.5],
            "low": [8.0, 8.5],
            "close": [10.0, 10.5],
            "volume": [1000.0, 1100.0],
            "amount": [10000.0, 11000.0],
        }
    )
    source = plugins.FactorPlugin(
        factor_id="ai_close",
        display_name="AI close",
        compute=lambda frame: frame["close"],
        required_columns=("close",),
        price_adjustment="raw",
    )
    payload = asdict(source)
    payload.pop("compute")
    loaded = plugins._plugin_from_payload(Path("worker.py"), "source-hash", payload)
    captured: dict[str, pl.DataFrame] = {}

    def fake_run_isolated(target, *args, **kwargs):  # type: ignore[no-untyped-def]
        captured["frame"] = args[-1]
        keys = captured["frame"].select(["asset", "date"])
        return SimpleNamespace(
            status="succeeded",
            value=keys.with_columns(pl.lit(1.0).alias("ai_close")),
        )

    monkeypatch.setattr("quantide.service.process_runner.run_isolated", fake_run_isolated)

    result = plugins.compute_plugin(panel, loaded)

    assert captured["frame"].columns == ["asset", "date", "close"]
    assert result.columns == ["asset", "date", "ai_close"]
    assert result["ai_close"].to_list() == [1.0, 1.0]


def test_worker_input_frame_rejects_adjust_when_hfq_applies_it() -> None:
    panel = pl.DataFrame(
        {
            "date": [dt.date(2025, 1, 2)],
            "asset": ["600001.SH"],
            "close": [10.0],
            "adjust": [2.0],
        }
    )

    with pytest.raises(plugins.PluginContractError, match="adjust"):
        plugins.worker_input_frame(panel, ("close", "adjust"))


def test_undeclared_market_column_read_points_to_required_columns() -> None:
    panel = pl.DataFrame(
        {
            "date": [dt.date(2025, 1, 2)],
            "asset": ["600001.SH"],
            "close": [10.0],
            "amount": [10_000.0],
        }
    )
    plugin = plugins.FactorPlugin(
        factor_id="ai_old_plugin",
        display_name="old plugin",
        compute=lambda frame: frame["amount"],
        required_columns=("close",),
    )

    payload = plugins.worker_input_frame(panel, plugin.required_columns)

    with pytest.raises(plugins.PluginContractError, match="required_columns"):
        plugins.compute_plugin(payload, plugin)


def test_streamed_warm_matches_cold_and_applies_hfq_once(tmp_path: Path) -> None:
    from quantide.factors import plugin_worker

    _write(
        tmp_path,
        "ai_hfq_close.py",
        """
        from quantide.factors.plugins import FactorPlugin

        FACTOR_PLUGIN = FactorPlugin(
            factor_id="ai_hfq_close",
            display_name="hfq close",
            compute=lambda panel: panel["close"],
            required_columns=("close",),
            price_adjustment="hfq",
            warmup_bars=0,
        )
        """,
    )
    plugin = plugins.discover_factor_plugins(tmp_path).external_plugins[0]
    panel = pl.DataFrame(
        {
            "date": [dt.date(2025, 1, 2), dt.date(2025, 1, 3)],
            "asset": ["600001.SH", "600001.SH"],
            "open": [9.0, 9.5],
            "high": [11.0, 11.5],
            "low": [8.0, 8.5],
            "close": [10.0, 10.5],
            "amount": [10_000.0, 11_000.0],
            "adjust": [2.0, 2.0],
        }
    )

    cold = plugins.compute_plugin(panel, plugin)
    payload = plugins.worker_input_frame(
        panel,
        plugin.required_columns,
        price_adjustment=plugin.price_adjustment,
    )
    assert payload.columns == ["asset", "date", "close"]
    with tempfile.TemporaryDirectory() as directory:
        paths = plugin_worker.spool_payloads(directory, [payload, payload])
        warm = plugin_worker.compute_streamed(plugin.source_path, plugin.source_hash, paths)

    assert warm.schema == cold.schema
    assert warm.equals(cold)
    assert warm["ai_hfq_close"].to_list() == pytest.approx([20.0, 21.0])


def test_thirty_minute_strategy_may_select_daily_factors() -> None:
    """D-40: 30m can use 1d (coarse→fine), 1M can use 1d, 1d cannot use 30m."""
    from quantide.factors.registry import allowed_factor_intervals

    assert allowed_factor_intervals("30m") == {"30m", "1d"}
    assert allowed_factor_intervals("1M") == {"1M", "1d"}
    assert allowed_factor_intervals("1d") == {"1d"}
    assert "ma20_slope" in resolve_feature_selection(None, "30m")
    assert "ma20_slope" in resolve_feature_selection(["ma20_slope"], "1M")


# ------------------------------------------------- AC-5112 plugin api_version


def _api_plugin(factor_id: str, api_version_repr: str) -> str:
    return f"""
from quantide.factors.plugins import FactorPlugin

FACTOR_PLUGIN = FactorPlugin(
    factor_id="{factor_id}",
    display_name="{factor_id}",
    compute=lambda panel: panel["close"] / panel["open"],
    required_columns=("open", "close"),
    api_version={api_version_repr},
)
"""


def test_plugin_api_version_defaults_to_one() -> None:
    """§10.1: omitting api_version is compatible (defaults to 1)."""
    from quantide.storage_versions import PLUGIN_API_VERSION

    plugin = plugins.FactorPlugin(
        factor_id="ai_default_api",
        display_name="d",
        compute=lambda panel: panel["close"],
        required_columns=("close",),
    )
    assert plugin.api_version == 1
    assert PLUGIN_API_VERSION == 1


def test_incompatible_plugin_api_version_is_quarantined(tmp_path: Path) -> None:
    """api_version > PLUGIN_API_VERSION -> INCOMPATIBLE skip; neighbours survive; bytes kept."""
    _write(tmp_path, "good.py", _api_plugin("ai_good", "1"))
    _write(tmp_path, "future.py", _api_plugin("ai_future", "999"))

    before = {p.name: p.read_bytes() for p in sorted(tmp_path.glob("*.py"))}
    result = plugins.discover_factor_plugins(tmp_path)
    after = {p.name: p.read_bytes() for p in sorted(tmp_path.glob("*.py"))}

    assert {plugin.factor_id for plugin in result.external_plugins} == {"ai_good"}
    skipped = {Path(item.file_path).name: item for item in result.skipped}
    assert skipped["future.py"].reason is plugins.SkippedFactorReason.INCOMPATIBLE
    assert "999" in skipped["future.py"].detail
    assert before == after  # user source is never rewritten


def test_plugin_api_version_type_is_strict(tmp_path: Path) -> None:
    """A non-int (or bool) api_version is invalid metadata, never coerced."""
    _write(tmp_path, "str.py", _api_plugin("ai_str", '"2"'))
    _write(tmp_path, "bool.py", _api_plugin("ai_bool", "True"))

    result = plugins.discover_factor_plugins(tmp_path)

    assert result.external_plugins == ()
    reasons = {Path(item.file_path).name: item.reason for item in result.skipped}
    assert reasons["str.py"] is plugins.SkippedFactorReason.INVALID_METADATA
    assert reasons["bool.py"] is plugins.SkippedFactorReason.INVALID_METADATA


def test_bad_api_plugin_does_not_poison_builtins_or_neighbours(tmp_path: Path) -> None:
    """One incompatible plugin leaves built-ins and a valid neighbour usable."""
    _write(tmp_path, "good.py", _api_plugin("ai_good", "1"))
    _write(tmp_path, "future.py", _api_plugin("ai_future", "999"))
    _write(tmp_path, "syntax.py", "def broken(:\n    pass\n")

    result = plugins.discover_factor_plugins(tmp_path)

    assert {plugin.factor_id for plugin in result.external_plugins} == {"ai_good"}
    assert "ma20_slope" in resolve_feature_selection(["ma20_slope"], "1d")
