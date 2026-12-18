"""Factor tracking profile and snapshot tests."""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
import threading

import polars as pl
import pytest

from quantide.service import factor_tracking
from quantide.service import factor_tracking_store as store
from quantide.service.factor_runs import FactorRunStore, RunBudget, RunFence
from quantide.service.factor_tracking_summary import tracking_summary

_DAYS = [dt.date(2024, 1, 2) + dt.timedelta(days=index) for index in range(12)]

_SOURCE = {
    "source_token": [1.0, "2024-01-13"],
    "source_market_version": "market-1",
    "source_calendar_version": "calendar-1",
    "source_universe_version": "universe-1",
    "source_dependency_version": "dependency-1",
}


def _source(**overrides):
    values = dict(_SOURCE)
    values.update(overrides)
    return values


def _days(start, end):
    return tuple(day for day in _DAYS if start <= day <= end)


@pytest.fixture(autouse=True)
def isolated_tracking(monkeypatch, tmp_path):
    monkeypatch.setattr(factor_tracking, "_root", lambda: tmp_path / "factor-tracking")
    monkeypatch.setattr(factor_tracking, "_REFRESHING", set())
    monkeypatch.setattr(factor_tracking, "_PENDING_REFRESH", set())
    monkeypatch.setattr(factor_tracking, "_source_versions", lambda **_: _source())
    monkeypatch.setattr(factor_tracking, "trading_days", _days)
    monkeypatch.setattr(factor_tracking, "_latest_market_day", lambda: None)
    yield


def _panel() -> pl.DataFrame:
    days = _DAYS
    rows = []
    for asset_index in range(120):
        asset = f"{asset_index:06d}"
        for day_index, day in enumerate(days):
            factor = asset_index + day_index * 0.01
            price = 10 + asset_index * 0.1 + day_index * 0.05
            rows.append(
                {
                    "asset": asset,
                    "date": day,
                    "bias_5": factor,
                    "rs_board_5d": factor * 2,
                    "open": price,
                    "close": price * 1.001,
                }
            )
    return pl.DataFrame(rows)


def test_default_profile_and_normalization() -> None:
    profile = factor_tracking.load_profile("bias_5")
    assert profile.revision == 0
    assert profile.lookback == "3y"
    assert profile.primary_holding_days == 5
    assert profile.comparison_holding_days == (1, 3, 5)
    assert factor_tracking.normalize_holdings(3, [5, 5, 1]) == (1, 3, 5)
    with pytest.raises(ValueError):
        factor_tracking.normalize_holdings(1, [2, 3, 5, 10, 20])


def test_save_profile_increments_revision_and_reloads() -> None:
    saved = factor_tracking.save_profile(
        "bias_5",
        lookback="5y",
        primary_holding_days=10,
        comparison_holding_days=[1, 10],
        price_field="close",
        enabled=False,
    )
    assert saved.revision == 1
    loaded = factor_tracking.load_profile("bias_5")
    assert loaded == saved
    assert loaded.enabled is False
    assert factor_tracking.tracking_view("bias_5").status == "disabled"


def test_failed_badge_blocks_enabling_tracking(monkeypatch) -> None:
    """服务层必须阻止 FAIL 因子启用或重置跟踪，而不只依赖 UI 禁用。"""
    from types import SimpleNamespace

    from quantide.service import factor_audit

    monkeypatch.setattr(
        factor_audit,
        "factor_wind_tunnel_badge",
        lambda factor_id, **kwargs: SimpleNamespace(badge_status="FAIL"),
    )

    with pytest.raises(ValueError, match="FAIL"):
        factor_tracking.save_profile(
            "bias_5",
            lookback="3y",
            primary_holding_days=5,
            comparison_holding_days=[1, 3, 5],
            enabled=True,
        )
    with pytest.raises(ValueError, match="FAIL"):
        factor_tracking.reset_profile("bias_5")


def test_refresh_writes_snapshot_with_horizons(monkeypatch) -> None:
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda start, end: _panel())
    state = factor_tracking.refresh_factor("bias_5")

    assert state["current"] is not None
    snapshot = state["current"]
    assert factor_tracking.load_state("bias_5") == state
    assert snapshot["factor_id"] == "bias_5"
    assert snapshot["status"] == "ok"
    assert snapshot["primary_holding_days"] == 5
    assert snapshot["primary_metrics"]["rank_ic"]["n_days"] > 0
    assert set(snapshot["horizon_metrics"]) == {"1", "3", "5"}
    assert snapshot["common_cohort"]["n_days"] > 0
    assert snapshot["coverage"]["latest_symbols"] == 120
    assert snapshot["coverage"]["sufficient"] is True
    assert snapshot["data_cutoff"] == "2024-01-13"
    assert state["last_attempt"]["status"] == "succeeded"
    assert factor_tracking.tracking_view("bias_5").status == "normal"


def test_group_refresh_shares_one_panel(monkeypatch) -> None:
    calls = []

    def _load(start, end):
        calls.append((start, end))
        return _panel()

    monkeypatch.setattr(factor_tracking, "load_factor_panel", _load)
    factor_tracking._refresh_group(["bias_5", "rs_board_5d"], "3y")

    assert len(calls) == 1
    assert factor_tracking.tracking_view("bias_5").status == "normal"
    assert factor_tracking.tracking_view("rs_board_5d").status == "normal"


def test_shared_daily_labels_match_independent_studies() -> None:
    from dataclasses import replace

    from quantide.service.factor_study import _study_horizons
    from quantide.service.factor_tracking_inputs import TrackingPanel

    # Shuffled rows, a suspended asset, invalid prices, distinct nulls and ties.
    raw = (
        _panel()
        .filter(~((pl.col("asset") == "000001") & (pl.col("date") == _DAYS[4])))
        .with_columns(
            pl.when(pl.col("asset") != "000002").then(pl.col("bias_5").floor()).alias("custom"),
            pl.when(pl.col("asset") != "000003").then(pl.col("open")).alias("open"),
        )
        .sample(fraction=1, shuffle=True, seed=42)
    )
    batch = TrackingPanel(raw, _DAYS[-1], tuple(_DAYS))
    base = factor_tracking.load_profile("bias_5")
    for price in ("open", "close"):
        for factor in ("bias_5", "custom"):
            profile = replace(base, factor_id=factor, price_field=price)
            batch.prepare(profile)
            actual = batch.horizons(profile)
            expected = _study_horizons(
                factor,
                batch.start,
                batch.cutoff,
                profile.effective_holding_days,
                batch.panel,
                batch.cutoff,
                batch.days,
                price,
                None,
            )
            assert [r.as_dict() for r in actual] == [r.as_dict() for r in expected]
            if factor == "bias_5":
                shared = batch._forward(1)
            else:
                assert batch._forward(1) is shared


def _count_builds(monkeypatch) -> list[str]:
    built: list[str] = []
    original = factor_tracking._build_snapshot

    def counting(factor_id, *args, **kwargs):
        built.append(factor_id)
        return original(factor_id, *args, **kwargs)

    monkeypatch.setattr(factor_tracking, "_build_snapshot", counting)
    return built


def test_resume_group_skips_current_and_prioritizes_missing(monkeypatch) -> None:
    """An automatic retry must resume, not restart the batch from the top."""
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda start, end: _panel())
    factor_tracking.refresh_factor("bias_5")
    built = _count_builds(monkeypatch)

    factor_tracking._refresh_group(["bias_5", "rs_board_5d"], "3y", force=False)

    # ``bias_5`` is already current; only the missing factor is computed.
    assert built == ["rs_board_5d"]


def test_resume_group_computes_missing_factor_before_stale_ones(monkeypatch) -> None:
    panel = _panel().with_columns(pl.col("bias_5").alias("bias_20"))
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda start, end: panel)
    factor_tracking.refresh_factor("bias_5")
    # A stale success (older source revision) still needs a recompute.
    monkeypatch.setattr(
        factor_tracking,
        "_source_versions",
        lambda **_: _source(source_token=[2.0, "2024-01-13"], source_market_version="market-2"),
    )
    factor_tracking.refresh_factor("rs_board_5d")
    built = _count_builds(monkeypatch)

    factor_tracking._refresh_group(["rs_board_5d", "bias_5", "bias_20"], "3y", force=False)

    # The never-computed factor comes first, then the now-stale success.
    assert built == ["bias_20", "bias_5"]


def test_explicit_force_group_recomputes_every_selected_factor(monkeypatch) -> None:
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda start, end: _panel())
    factor_tracking.refresh_factor("bias_5")
    built = _count_builds(monkeypatch)

    factor_tracking._refresh_group(["bias_5"], "3y", force=True)

    assert built == ["bias_5"]


def test_cancelled_batch_retry_computes_only_remaining_factors(monkeypatch) -> None:
    """Cancelling mid-batch leaves finished factors intact for the retry."""
    panel = _panel().with_columns(pl.col("bias_5").alias("bias_20"))
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda start, end: panel)
    factor_tracking.refresh_factor("bias_5")
    built = _count_builds(monkeypatch)

    checks: list[bool] = []

    def _cancel_after_first() -> bool:
        checks.append(True)
        return bool(built)

    with pytest.raises(InterruptedError):
        factor_tracking._refresh_group(
            ["bias_5", "rs_board_5d", "bias_20"], "3y", should_cancel=_cancel_after_first
        )

    # Missing factors run first (deterministic order); the cancel lands after
    # the first one, so the second missing factor never starts.
    assert built == ["bias_20"]
    assert factor_tracking.load_state("bias_20")["last_attempt"]["status"] == "succeeded"
    assert factor_tracking.load_state("rs_board_5d")["last_attempt"]["status"] == "cancelled"

    resumed = _count_builds(monkeypatch)
    factor_tracking._refresh_group(["bias_5", "rs_board_5d", "bias_20"], "3y", force=False)
    # Both completed factors stay finished; only the cancelled one retries.
    assert resumed == ["rs_board_5d"]


def test_failed_refresh_keeps_previous_snapshot(monkeypatch) -> None:
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda start, end: _panel())
    factor_tracking.refresh_factor("bias_5")
    before = factor_tracking.load_state("bias_5")["current"]

    def _fail(start, end):
        raise RuntimeError("market data unavailable")

    monkeypatch.setattr(factor_tracking, "load_factor_panel", _fail)
    state = factor_tracking.refresh_factor("bias_5")

    assert state["current"] == before
    assert state["last_attempt"]["status"] == "failed"
    assert factor_tracking.tracking_view("bias_5").status == "failed"


def test_profile_change_during_refresh_does_not_publish(monkeypatch) -> None:
    changed = False

    def _panel_then_save(start, end):
        nonlocal changed
        if not changed:
            changed = True
            factor_tracking.save_profile(
                "bias_5",
                lookback="1y",
                primary_holding_days=5,
                comparison_holding_days=[1, 3, 5],
                price_field="open",
            )
        return _panel()

    monkeypatch.setattr(factor_tracking, "load_factor_panel", _panel_then_save)
    state = factor_tracking.refresh_factor("bias_5")

    assert state["current"] is None
    assert state["last_attempt"]["status"] == "superseded"
    assert factor_tracking.load_profile("bias_5").revision == 1


def test_profile_change_keeps_latest_result_visible_for_automatic_refresh(monkeypatch) -> None:
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda start, end: _panel())
    factor_tracking.refresh_factor("bias_5")
    factor_tracking.save_profile(
        "bias_5",
        lookback="1y",
        primary_holding_days=5,
        comparison_holding_days=[1, 3, 5],
        price_field="open",
    )

    view = factor_tracking.tracking_view("bias_5")
    assert view.status == "normal"
    assert isinstance(view.current, dict)
    assert factor_tracking._config_changed(view.profile, view.current)


def test_snapshot_records_data_and_calendar_fingerprints(monkeypatch) -> None:
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda start, end: _panel())
    state = factor_tracking.refresh_factor("bias_5")

    snapshot = state["current"]
    assert snapshot["data_hash"]
    assert snapshot["universe_hash"]
    assert snapshot["calendar_version"].startswith("2024-01-02:2024-01-13:12:")
    assert snapshot["input_revision"] == 1
    assert snapshot["dependency_hash"] == "dependency-1"
    assert snapshot["source_market_version"] == "market-1"
    assert snapshot["source_calendar_version"] == "calendar-1"
    assert snapshot["source_universe_version"] == "universe-1"
    assert snapshot["panel_start"]
    assert snapshot["evaluation_start"]
    assert snapshot["source_kind"] == "tracking"
    assert snapshot["coverage"]["coverage_date"] == "2024-01-13"

    revised = _panel().with_columns(
        pl.when(pl.col("asset") == "000001")
        .then(pl.col("open") + 0.01)
        .otherwise(pl.col("open"))
        .alias("open")
    )
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda start, end: revised)
    updated = factor_tracking.refresh_factor("bias_5")["current"]
    assert updated["data_hash"] != snapshot["data_hash"]
    assert updated["idempotency_key"] != snapshot["idempotency_key"]


def test_reset_keeps_monotonic_revision_and_supersedes_old_runs(monkeypatch) -> None:
    profile = factor_tracking.default_profile("bias_5")
    assert profile.revision == 0
    factor_tracking.save_profile(
        "bias_5",
        lookback="5y",
        primary_holding_days=5,
        comparison_holding_days=[1, 3, 5],
        price_field="open",
    )
    reset = factor_tracking.reset_profile("bias_5")
    assert reset.revision == 2
    assert reset.lookback == profile.lookback
    assert reset.comparison_holding_days == profile.comparison_holding_days

    stale = factor_tracking.TrackingProfile(
        factor_id="bias_5",
        revision=1,
        enabled=True,
        lookback="5y",
        primary_holding_days=5,
        comparison_holding_days=(1, 3, 5),
        price_field="open",
        source="user",
    )
    snapshot = {
        "status": "ok",
        "profile_revision": 1,
        "profile_hash": factor_tracking._profile_hash(stale),
    }
    factor_tracking._begin_attempt("bias_5", "run", dt.datetime.now(dt.UTC))
    state = factor_tracking._publish_snapshot(
        "bias_5", stale, snapshot, dt.datetime.now(dt.UTC), "run", "start"
    )
    assert state["current"] is None
    assert state["last_attempt"]["status"] == "superseded"


def test_lost_run_ownership_blocks_snapshot_publication() -> None:
    profile = factor_tracking.default_profile("bias_5")
    snapshot = {
        "status": "ok",
        "profile_revision": profile.revision,
        "profile_hash": factor_tracking._profile_hash(profile),
        "data_cutoff": "2024-01-13",
        "idempotency_key": "fenced",
    }
    state = factor_tracking._publish_snapshot(
        "bias_5",
        profile,
        snapshot,
        dt.datetime.now(dt.UTC),
        "run",
        "start",
        fence=lambda: False,
    )
    assert state["current"] is None
    assert state["last_attempt"] is None


def test_revoked_owner_cannot_publish_after_fence_pause(tmp_path) -> None:
    root = tmp_path / "factor-tracking"
    store = FactorRunStore(root / "runs.sqlite")
    profile = factor_tracking.default_profile("bias_5")
    run_id = store.enqueue(
        ["bias_5"],
        lookback=profile.lookback,
        profile_revisions={"bias_5": profile.revision},
        source_revision=0,
        source_versions={},
        budget=RunBudget(),
    )[0]
    assert store.claim("old", budget=RunBudget()) is not None
    ready = threading.Event()
    resume = threading.Event()

    class PausingFence(RunFence):
        def __call__(self) -> bool:
            valid = super().__call__()
            if not ready.is_set():
                ready.set()
                resume.wait(2)
            return valid

    factor_tracking._begin_attempt("bias_5", run_id, dt.datetime.now(dt.UTC))
    fence = PausingFence(store, run_id, "old")
    snapshot = {
        "status": "ok",
        "profile_revision": profile.revision,
        "profile_hash": factor_tracking._profile_hash(profile),
        "data_cutoff": "2024-01-13",
        "idempotency_key": "racing",
    }
    published: dict[str, object] = {}

    def publish() -> None:
        state = factor_tracking._publish_snapshot(
            "bias_5",
            profile,
            snapshot,
            dt.datetime.now(dt.UTC),
            run_id,
            "start",
            fence=fence,
        )
        published["current"] = state.get("current")

    thread = threading.Thread(target=publish)
    thread.start()
    assert ready.wait(2)
    store.release_owner("old")
    assert store.claim("new", budget=RunBudget()) is not None
    resume.set()
    thread.join(3)
    assert not store.owns(run_id, "old")
    assert published["current"] is None


def test_insufficient_snapshot_does_not_replace_success(monkeypatch) -> None:
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda start, end: _panel())
    factor_tracking.refresh_factor("bias_5")
    before = factor_tracking.load_state("bias_5")["current"]

    profile = factor_tracking.load_profile("bias_5")
    insufficient = {
        "status": "insufficient",
        "profile_revision": profile.revision,
        "profile_hash": factor_tracking._profile_hash(profile),
        "data_cutoff": "2024-01-13",
        "idempotency_key": "insufficient-run",
    }
    factor_tracking._begin_attempt("bias_5", "run", dt.datetime.now(dt.UTC))
    state = factor_tracking._publish_snapshot(
        "bias_5", profile, insufficient, dt.datetime.now(dt.UTC), "run", "start"
    )
    assert state["current"] == before
    assert state["last_attempt"]["status"] == "insufficient"
    view = factor_tracking.tracking_view("bias_5")
    assert view.status == "insufficient"
    assert view.current == before


def test_older_data_snapshot_cannot_replace_newer_current() -> None:
    profile = factor_tracking.default_profile("bias_5")
    newer = {
        "status": "ok",
        "profile_revision": profile.revision,
        "profile_hash": factor_tracking._profile_hash(profile),
        "data_cutoff": "2024-01-13",
        "idempotency_key": "newer",
    }
    older = {
        "status": "ok",
        "profile_revision": profile.revision,
        "profile_hash": factor_tracking._profile_hash(profile),
        "data_cutoff": "2024-01-10",
        "idempotency_key": "older",
    }
    now = dt.datetime.now(dt.UTC)
    factor_tracking._begin_attempt("bias_5", "run-new", now)
    factor_tracking._publish_snapshot("bias_5", profile, newer, now, "run-new", "start")
    factor_tracking._begin_attempt("bias_5", "run-old", now)
    state = factor_tracking._publish_snapshot("bias_5", profile, older, now, "run-old", "start")
    assert state["current"] == newer
    assert state["last_attempt"]["status"] == "superseded"


def test_revised_market_same_cutoff_marks_snapshot_stale(monkeypatch) -> None:
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda start, end: _panel())
    factor_tracking.refresh_factor("bias_5")

    monkeypatch.setattr(
        factor_tracking,
        "_source_versions",
        lambda **_: _source(source_token=[2.0, "2024-01-13"], source_market_version="market-2"),
    )
    assert factor_tracking.tracking_view("bias_5").status == "stale_data"


def test_manifest_revision_tracks_raw_sources_not_windows(monkeypatch) -> None:
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda start, end: _panel())
    factor_tracking.refresh_factor("bias_5")
    first = factor_tracking.load_state("bias_5")["current"]
    assert first["input_revision"] == 1

    factor_tracking.refresh_factor("bias_5")
    repeated = factor_tracking.load_state("bias_5")["current"]
    assert repeated["input_revision"] == 1
    assert factor_tracking._read_manifest()["revision"] == 1

    monkeypatch.setattr(
        factor_tracking,
        "_source_versions",
        lambda **_: _source(source_token=[2.0, "2024-01-13"], source_market_version="market-2"),
    )
    factor_tracking.refresh_factor("bias_5")
    second = factor_tracking.load_state("bias_5")["current"]
    assert second["input_revision"] == 2
    assert factor_tracking._read_manifest()["revision"] == 2


def test_older_input_token_cannot_replace_newer_snapshot() -> None:
    profile = factor_tracking.default_profile("bias_5")
    now = dt.datetime.now(dt.UTC)
    newer = {
        "status": "ok",
        "profile_revision": profile.revision,
        "profile_hash": factor_tracking._profile_hash(profile),
        "data_cutoff": "2024-01-13",
        "source_token": [2.0, "2024-01-13"],
        "data_hash": "new",
        "universe_hash": "u",
        "calendar_version": "c",
        "idempotency_key": "newer",
    }
    older = {
        **newer,
        "source_token": [1.0, "2024-01-13"],
        "data_hash": "old",
        "idempotency_key": "older",
    }
    factor_tracking._begin_attempt("bias_5", "run-new", now)
    factor_tracking._publish_snapshot("bias_5", profile, newer, now, "run-new", "start")
    factor_tracking._begin_attempt("bias_5", "run-old", now)
    state = factor_tracking._publish_snapshot("bias_5", profile, older, now, "run-old", "start")
    assert state["current"] == newer
    assert state["last_attempt"]["status"] == "superseded"


def test_old_source_fields_cannot_replace_newer_snapshot(monkeypatch) -> None:
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda start, end: _panel())
    factor_tracking.refresh_factor("bias_5")

    newer_source = _source(source_token=[2.0, "2024-01-14"], source_market_version="market-2")
    monkeypatch.setattr(factor_tracking, "_source_versions", lambda **_: newer_source)
    factor_tracking.refresh_factor("bias_5")
    newer = factor_tracking.load_state("bias_5")["current"]

    monkeypatch.setattr(factor_tracking, "_source_versions", lambda **_: _source())
    state = factor_tracking.refresh_factor("bias_5")
    assert state["current"] == newer
    assert state["last_attempt"]["status"] == "superseded"


def test_input_advance_during_refresh_queues_new_run(monkeypatch) -> None:
    sources = iter(
        [
            _source(),
            _source(source_token=[2.0, "2024-01-13"], source_market_version="market-2"),
        ]
    )
    monkeypatch.setattr(factor_tracking, "_source_versions", lambda **_: next(sources))
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda start, end: _panel())
    factor_tracking.refresh_factor("bias_5")
    assert "bias_5" in factor_tracking._PENDING_REFRESH


def test_two_lookbacks_share_one_raw_source_revision(monkeypatch) -> None:
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda start, end: _panel())
    monkeypatch.setattr(
        factor_tracking,
        "market_now",
        lambda: dt.datetime(2024, 1, 13, 18, tzinfo=dt.UTC),
    )
    factor_tracking.save_profile(
        "rs_board_5d",
        lookback="1y",
        primary_holding_days=5,
        comparison_holding_days=[1, 3, 5],
        price_field="open",
    )
    factor_tracking._refresh_group(["bias_5"], "3y")
    factor_tracking._refresh_group(["rs_board_5d"], "1y")
    assert factor_tracking.tracking_view("bias_5").status == "normal"
    assert factor_tracking.tracking_view("rs_board_5d").status == "normal"
    assert factor_tracking._read_manifest()["revision"] == 1

    factor_tracking._refresh_group(["bias_5"], "3y")
    factor_tracking._refresh_group(["rs_board_5d"], "1y")
    assert factor_tracking.tracking_view("bias_5").status == "normal"
    assert factor_tracking.tracking_view("rs_board_5d").status == "normal"
    assert factor_tracking._read_manifest()["revision"] == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("source_calendar_version", "calendar-2"),
        ("source_universe_version", "universe-2"),
        ("source_dependency_version", "dependency-2"),
    ],
)
def test_each_standalone_source_change_marks_stale(monkeypatch, field, value) -> None:
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda start, end: _panel())
    factor_tracking.refresh_factor("bias_5")
    monkeypatch.setattr(factor_tracking, "_source_versions", lambda **_: _source(**{field: value}))
    assert factor_tracking.tracking_view("bias_5").status == "stale_data"


def test_unavailable_sources_are_never_reported_normal(monkeypatch) -> None:
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda start, end: _panel())
    factor_tracking.refresh_factor("bias_5")
    unavailable = {
        "source_token": None,
        "source_market_version": None,
        "source_calendar_version": None,
        "source_universe_version": None,
        "source_dependency_version": None,
    }
    monkeypatch.setattr(factor_tracking, "_source_versions", lambda **_: unavailable)
    view = factor_tracking.tracking_view("bias_5")
    assert view.status == "source_unavailable"
    assert view.current is not None

    state = factor_tracking.refresh_factor("bias_5")
    assert state["last_attempt"]["status"] == "source_unavailable"
    assert state["current"] == view.current


def test_group_source_advance_queues_every_active_factor(monkeypatch) -> None:
    sources = iter(
        [
            _source(),
            _source(source_token=[2.0, "2024-01-13"], source_market_version="market-2"),
        ]
    )
    monkeypatch.setattr(factor_tracking, "_source_versions", lambda **_: next(sources))
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda start, end: _panel())
    factor_tracking._refresh_group(["bias_5", "rs_board_5d"], "3y")
    assert {"bias_5", "rs_board_5d"} <= factor_tracking._PENDING_REFRESH


def test_interrupted_attempt_with_latest_snapshot_requires_backfill(monkeypatch) -> None:
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda start, end: _panel())
    factor_tracking.refresh_factor("bias_5")
    store.record("bias_5", {"status": "interrupted"})
    assert factor_tracking._needs_backfill()


def test_stale_market_data_is_reported_without_hiding_success(monkeypatch) -> None:
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda start, end: _panel())
    factor_tracking.refresh_factor("bias_5")
    monkeypatch.setattr(factor_tracking, "_latest_market_day", lambda: dt.date(2024, 1, 15))
    view = factor_tracking.tracking_view("bias_5")
    assert view.status == "stale_data"
    assert view.current is not None


def test_recover_marks_running_attempt_as_interrupted() -> None:
    store.record("bias_5", {"status": "running", "run_id": "old"})
    factor_tracking._recover_interrupted()
    attempt = factor_tracking.load_state("bias_5")["last_attempt"]
    assert attempt["status"] == "interrupted"
    assert attempt["run_id"] == "old"


def test_tracking_service_registers_single_daily_job(monkeypatch) -> None:
    class _Scheduler:
        def __init__(self):
            self.jobs = {}
            self.removed = []

        def add_job(self, func, trigger, **kwargs):
            self.jobs[kwargs["id"]] = (func, trigger, kwargs)

        def remove_job(self, job_id):
            self.removed.append(job_id)
            self.jobs.pop(job_id, None)

    scheduler = _Scheduler()
    monkeypatch.setattr(factor_tracking, "scheduler", scheduler)
    monkeypatch.setattr(factor_tracking, "_startup_catch_up", lambda stop=None: None)
    service = factor_tracking.FactorTrackingService()
    service.start()
    service.start()
    assert list(scheduler.jobs) == ["factor_tracking_daily"]
    assert scheduler.jobs["factor_tracking_daily"][1] == "cron"
    service.stop()
    assert scheduler.removed == ["factor_tracking_daily"]


def test_concurrent_saves_produce_monotonic_revisions() -> None:
    barrier = threading.Barrier(2)
    revisions: list[int] = []

    def worker() -> None:
        barrier.wait()
        saved = factor_tracking.save_profile(
            "bias_5",
            lookback="1y",
            primary_holding_days=5,
            comparison_holding_days=[1, 3, 5],
            price_field="open",
        )
        revisions.append(saved.revision)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(revisions) == [1, 2]
    assert factor_tracking.load_profile("bias_5").revision == 2


def test_cross_process_saves_serialize_revisions(tmp_path) -> None:
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from quantide.service.factor_profiles import save_profile\n"
        "profile = save_profile(\n"
        "    Path(sys.argv[1]), 'bias_5', lookback='1y', primary_holding_days=5,\n"
        "    comparison_holding_days=[1, 3, 5], price_field='open')\n"
        "print(profile.revision)\n"
    )
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(tmp_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    outputs = [process.communicate(timeout=30) for process in processes]
    assert all(process.returncode == 0 for process in processes), outputs
    revisions = sorted(int(stdout.strip()) for stdout, _ in outputs)
    assert revisions == [1, 2]
    from quantide.service.factor_profiles import load_profile

    assert load_profile(tmp_path, "bias_5").revision == 2


def test_invalid_profile_file_falls_back_to_defaults() -> None:
    path = factor_tracking._profiles_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"bias_5": {"revision": 1}}), encoding="utf-8")
    profile = factor_tracking.load_profile("bias_5")
    assert profile == factor_tracking.default_profile("bias_5")


def test_tracking_summary_keeps_overview_fields_only() -> None:
    current = {
        "status": "ok",
        "data_cutoff": "2024-01-13",
        "computed_at": "2024-01-14T09:00:00",
        "profile_revision": 0,
        "profile_hash": "hash-1",
        "factor_version": "factor-1",
        "statistics_version": "stats-1",
        "input_revision": 3,
        **_source(),
        "primary_metrics": {
            "holding_days": 5,
            "rank_ic": {
                "mean": 0.12,
                "t_naive": 2.4,
                "n_days": 120,
                "daily_ic": [1, 2, 3],
            },
            "deciles": {
                "d1_mean_common": 0.01,
                "d10_mean_common": 0.03,
                "d1_minus_d10": -0.02,
                "buckets": [{"bucket": 1, "mean_forward": 0.01}],
            },
            "diagnostics": {"as_of_date": "2024-01-12", "n_rows": 999},
        },
        "common_cohort": {"daily": [1, 2, 3]},
    }
    with store.transaction() as db:
        store.publish(db, "bias_5", current)
        store.write_attempt(db, "bias_5", {"status": "succeeded"})

    view = tracking_summary(
        "bias_5",
        source=_source(),
        latest_day=dt.date(2024, 1, 13),
        revision=3,
    )

    assert view.current is not None
    assert view.current["primary_metrics"]["rank_ic"] == {
        "mean": 0.12,
        "t_naive": 2.4,
        "n_days": 120,
    }
    assert view.current["primary_metrics"]["diagnostics"] == {"as_of_date": "2024-01-12"}
    assert "common_cohort" not in view.current
    assert set(view.current["primary_metrics"]) == {
        "holding_days",
        "rank_ic",
        "deciles",
        "diagnostics",
    }
    assert view.status == "normal"
    assert factor_tracking.load_state("bias_5")["current"] == current
    assert not (factor_tracking._root() / "summaries").exists()
    assert not (factor_tracking._root() / "snapshots").exists()


def test_daily_history_and_rolling_evaluations(monkeypatch) -> None:
    root = factor_tracking._root()
    legacy = root / "snapshots" / "bias_5.json.bak"
    legacy.parent.mkdir(parents=True)
    legacy.write_text('{"current":{"status":"ok"}}', encoding="utf-8")
    assert factor_tracking.load_state("bias_5")["current"] is None
    raw = _panel()
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda *_: raw)
    first = factor_tracking.refresh_factor("bias_5")["current"]
    factor_tracking.refresh_factor("bias_5")
    with store.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM tracking_evaluations").fetchone()[0] == 3
        for holding, metrics in first["horizon_metrics"].items():
            rows = db.execute(
                "SELECT signal_date, rank_ic, rank_samples FROM tracking_daily "
                "JOIN tracking_series USING(series_id) WHERE holding_days=? ORDER BY signal_date",
                (holding,),
            )
            assert [tuple(r) for r in rows] == [
                (p["date"], p["ic"], p["n_samples"]) for p in metrics["daily_ic"]
            ]
        assert db.execute("SELECT COUNT(*) FROM factor_runs").fetchone()[0] == 0
    assert legacy.read_text(encoding="utf-8") == '{"current":{"status":"ok"}}'
    assert list(legacy.parent.iterdir()) == [legacy]
    monkeypatch.setattr(factor_tracking, "factor_version", lambda _: "another-version")
    monkeypatch.setattr(
        "quantide.service.factor_tracking_inputs.factor_version", lambda _: "another-version"
    )
    factor_tracking.refresh_factor("bias_5")
    with store.transaction() as db:
        summaries = list(db.execute("SELECT summary FROM tracking_evaluations"))
        assert len(summaries) == 6
        assert all('"daily_ic"' not in row[0] and '"assets"' not in row[0] for row in summaries)


def test_late_attempt_and_failed_commit_leave_success_untouched(monkeypatch) -> None:
    monkeypatch.setattr(factor_tracking, "load_factor_panel", lambda *_: _panel())
    now = dt.datetime.now(dt.UTC)
    factor_tracking._begin_attempt("bias_5", "old", now)
    latest = factor_tracking.refresh_factor("bias_5")
    store.record("bias_5", {"status": "failed", "run_id": "old"})
    assert factor_tracking.load_state("bias_5") == latest
    with store.transaction() as db:
        db.execute("""CREATE TRIGGER reject_publish BEFORE INSERT ON tracking_current
                    BEGIN SELECT RAISE(ABORT, 'test rollback'); END""")
    monkeypatch.setattr(
        factor_tracking, "_source_versions", lambda **_: _source(source_market_version="revised")
    )
    state = factor_tracking.refresh_factor("bias_5")
    assert state["last_attempt"]["status"] == "failed"
    assert state["current"] == latest["current"]
    with store.transaction() as db:
        keys = {r[0] for r in db.execute("SELECT idempotency_key FROM tracking_evaluations")}
        assert keys == {latest["current"]["idempotency_key"]}
