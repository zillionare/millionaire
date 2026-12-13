"""FR-6004: the five built-in 30m factors are discoverable ``FactorPlugin``s.

The golden formulas stay in ``tests/ground_truth/datasets/test_minute_factors.py``;
this module pins the *wiring*: discovery, identity, ordering and the fact that
wrapping does not move the built-in 30m factors into the daily catalog or the
user-plugin namespace.
"""

from __future__ import annotations

import datetime as dt
import textwrap
from pathlib import Path

import polars as pl
import pytest

from quantide.audit.models import AuditStatus
from quantide.config.paths import set_app_config_dir_override
from quantide.factors import plugins
from quantide.factors.minute_factors import (
    MINUTE_FACTOR_IDS,
    compute_minute_features,
)
from quantide.factors.registry import (
    all_factor_ids,
    catalog_version,
    external_feature_ids,
    factor_metadata,
    factor_source_hash,
    factor_version,
    feature_groups,
)
from quantide.service.backtest_params import default_backtest_params
from quantide.service.factor_audit import factor_wind_tunnel_badge
from quantide.service.factor_wind_tunnel import run_factor_wind_tunnel

FIVE_STATES = {"PASS", "FAIL", "STALE", "INCONCLUSIVE", "UNVERIFIED"}


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch):
    previous = set_app_config_dir_override(tmp_path / "config")
    monkeypatch.setattr("quantide.config.settings.get_factor_dir", lambda: str(tmp_path))
    plugins.clear_plugin_cache()
    yield
    plugins.clear_plugin_cache()
    set_app_config_dir_override(previous)


def _write(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


def _user_plugin(factor_id: str = "ai_user_factor", interval: str = "1d") -> str:
    return f"""
    from quantide.factors.plugins import FactorPlugin

    FACTOR_PLUGIN = FactorPlugin(
        factor_id="{factor_id}",
        display_name="user factor",
        compute=lambda panel: panel["close"],
        required_columns=("close",),
        bar_interval="{interval}",
    )
    """


def _bars_30m() -> pl.DataFrame:
    rows = []
    start = dt.datetime(2024, 1, 2, 10, 0)
    for day in range(2):
        for slot in range(3):
            moment = start + dt.timedelta(days=day, minutes=30 * slot)
            rows.append(
                {
                    "dt": moment,
                    "asset": "A",
                    "open": 10.0 + day + slot * 0.1,
                    "close": 10.1 + day + slot * 0.1,
                    "volume": 100.0 + slot,
                    "amount": 1000.0 + slot,
                    "up_limit": 11.0,
                }
            )
    return pl.DataFrame(rows).with_columns(pl.col("dt").cast(pl.Datetime("ms")))


def test_empty_factor_dir_still_discovers_the_five_builtins(tmp_path: Path) -> None:
    """AC-6005: discovery is the entry point, not an on-disk plugin file."""
    discovery = plugins.discover_factor_plugins(tmp_path)

    assert [plugin.factor_id for plugin in discovery.builtin_plugins] == list(MINUTE_FACTOR_IDS)
    assert discovery.skipped == ()
    assert discovery.factor_dir == str(tmp_path)


def test_builtin_plugins_expose_30m_identity_and_a_stable_fingerprint() -> None:
    discovery = plugins.discover_factor_plugins()

    assert [plugin.factor_id for plugin in discovery.builtin_plugins] == list(MINUTE_FACTOR_IDS)
    ids = [plugin.factor_id for plugin in discovery.plugins]
    assert len(ids) == len(set(ids))
    for plugin in discovery.builtin_plugins:
        assert plugin.bar_interval == "30m"
        assert plugin.builtin is True
        assert plugin.source_hash
        # The catalog fingerprint is the plugin fingerprint, so a stale audit
        # record is detectable per factor.
        assert factor_version(plugin.factor_id) == plugin.source_hash
        # D-48: framework factors never enter a user-side source fingerprint.
        assert factor_source_hash(plugin.factor_id) == ""
        assert plugin.factor_id not in external_feature_ids(None, "30m")
    assert len({plugin.source_hash for plugin in discovery.builtin_plugins}) == 5


def test_builtin_plugin_compute_matches_the_builtin_factor_path() -> None:
    """The wrapper reuses the golden compute functions instead of a copy."""
    frame = _bars_30m()
    expected = compute_minute_features(
        frame.rename({"dt": "date"}).with_columns(pl.col("date").dt.cast_time_unit("ms"))
    )
    discovery = plugins.discover_factor_plugins()

    for factor_id in MINUTE_FACTOR_IDS:
        plugin = discovery.by_id(factor_id)
        assert plugin is not None
        computed = plugins.compute_plugin(frame, plugin)
        assert computed.columns == ["asset", "dt", factor_id]
        assert computed[factor_id].to_list() == pytest.approx(
            expected[factor_id].to_list(), nan_ok=True
        )


def test_user_plugin_is_discovered_after_the_builtins(tmp_path: Path) -> None:
    _write(tmp_path, "ai_user_factor.py", _user_plugin())

    discovery = plugins.discover_factor_plugins(tmp_path)

    ids = [plugin.factor_id for plugin in discovery.plugins]
    assert ids[: len(MINUTE_FACTOR_IDS)] == list(MINUTE_FACTOR_IDS)
    assert ids[-1] == "ai_user_factor"
    user = discovery.by_id("ai_user_factor")
    assert user is not None and user.builtin is False
    assert factor_source_hash("ai_user_factor") == user.source_hash


def test_user_file_cannot_shadow_a_builtin_factor_id(tmp_path: Path) -> None:
    _write(tmp_path, "shadow.py", _user_plugin("m30_open_return", interval="30m"))

    discovery = plugins.discover_factor_plugins(tmp_path)

    ids = [plugin.factor_id for plugin in discovery.plugins]
    assert ids == list(MINUTE_FACTOR_IDS)
    skipped = {Path(item.file_path).name: item for item in discovery.skipped}
    assert skipped["shadow.py"].reason is plugins.SkippedFactorReason.BUILTIN_ID_CONFLICT
    assert skipped["shadow.py"].factor_id == "m30_open_return"


def test_broken_user_file_does_not_hide_the_builtins(tmp_path: Path) -> None:
    _write(tmp_path, "syntax.py", "def broken(:\n    pass\n")

    discovery = plugins.discover_factor_plugins(tmp_path)

    assert [plugin.factor_id for plugin in discovery.builtin_plugins] == list(MINUTE_FACTOR_IDS)
    assert [item.reason for item in discovery.skipped] == [plugins.SkippedFactorReason.SYNTAX_ERROR]


def test_rejected_source_checkout_still_reports_the_builtins() -> None:
    discovery = plugins.discover_factor_plugins(Path.cwd() / "quantide")

    assert [plugin.factor_id for plugin in discovery.builtin_plugins] == list(MINUTE_FACTOR_IDS)
    assert discovery.skipped[0].reason is plugins.SkippedFactorReason.SOURCE_CHECKOUT_REJECTED


def test_daily_catalog_and_default_features_are_unchanged() -> None:
    """FR-6004 must not move the five 30m factors into the 1d default set."""
    daily = all_factor_ids()
    assert daily == list(all_factor_ids("1d"))
    assert default_backtest_params()["features"] == daily
    assert not set(MINUTE_FACTOR_IDS) & set(daily)
    assert not set(MINUTE_FACTOR_IDS) & set(factor_metadata())
    assert not set(MINUTE_FACTOR_IDS) & set(feature_groups())
    assert catalog_version()


def test_30m_catalog_lists_each_builtin_exactly_once() -> None:
    groups = feature_groups("30m")
    listed = [name for names in groups.values() for name in names]
    assert listed.count("m30_open_return") == 1
    assert set(MINUTE_FACTOR_IDS) <= set(listed)
    assert set(MINUTE_FACTOR_IDS) <= set(all_factor_ids("30m"))
    assert set(MINUTE_FACTOR_IDS) <= set(factor_metadata("30m"))


def test_badge_is_callable_for_every_builtin() -> None:
    """AC-6005 entry point: the badge lookup must not raise for these IDs."""
    for factor_id in MINUTE_FACTOR_IDS:
        badge = factor_wind_tunnel_badge(factor_id)
        assert badge.badge_status in FIVE_STATES
        assert badge.source_hash == factor_version(factor_id)


def _wind_tunnel_bars_30m() -> pl.DataFrame:
    rows = []
    from quantide.service.local_minute_snapshot import MINUTE_SLOT_TIMES

    for day in range(12):
        for slot, time in enumerate(MINUTE_SLOT_TIMES):
            moment = dt.datetime.combine(dt.date(2024, 1, 2) + dt.timedelta(days=day), time)
            for asset in range(4):
                close = 10.0 + asset + day * 0.1 + slot * 0.01
                rows.append(
                    {
                        "dt": moment,
                        "asset": f"{asset:06d}.SZ",
                        "open": close - 0.03,
                        "high": close + 0.1,
                        "low": close - 0.1,
                        "close": close,
                        "volume": 1000.0 + slot,
                        "amount": (1000.0 + slot) * close / 10,
                        "up_limit": close * 1.1,
                    }
                )
    return (
        pl.DataFrame(rows).sort(["asset", "dt"]).with_columns(pl.col("dt").cast(pl.Datetime("ms")))
    )


@pytest.mark.parametrize("factor_id", MINUTE_FACTOR_IDS)
def test_30m_wind_tunnel_never_fails_a_builtin(factor_id: str) -> None:
    """A real 30m run must not report FAIL for a correct built-in factor.

    ``FAIL`` here is not cosmetic: ``resolve_feature_selection`` blocks every
    factor whose badge is ``FAIL``, so a false failure would make the built-ins
    unusable in a 30m preset.  The digest bug that used to trip
    ``plugin.future_invariance`` on ``m30_limit_distance`` is the regression this
    pins down.
    """
    frame = _wind_tunnel_bars_30m()
    result = run_factor_wind_tunnel(factor_id, frame=frame, save=False)
    assert result.report.status is AuditStatus.PASS, result.report.checks
    required = {c.check_id for c in result.report.checks if c.required}
    assert required == {
        "plugin.contract",
        "plugin.cross_section_isolation",
        "plugin.deterministic",
        "plugin.future_invariance",
    }
    future = next(c for c in result.report.checks if c.check_id == "plugin.future_invariance")
    assert future.details["executed_branches"] == ["cold", "warm"]
    assert len(future.details["cutoffs"]) >= 3


def test_builtin_replay_requires_identity_and_worker_source_hash():
    from dataclasses import replace
    from quantide.audit.plugin_factor import _replay_plugin
    from quantide.factors.minute_factors import MINUTE_FACTOR_PLUGINS
    from quantide.factors.plugin_worker import _load_verified

    original = MINUTE_FACTOR_PLUGINS[0]
    copy = replace(original)
    assert _replay_plugin(copy) is copy
    locator = _replay_plugin(original).source_path
    assert _load_verified(locator, original.source_hash) is original
    for key, fingerprint in ((locator, "bad"), (locator, ""), ("builtin:unknown", "bad")):
        with pytest.raises(plugins.PluginContractError):
            _load_verified(key, fingerprint)
