"""Overlap-based multiplicative rebasing of historical daily adjust factors."""

from __future__ import annotations

import datetime as dt

import polars as pl
import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.data.datasets.factor_switch import (
    FactorSwitchError,
    apply_multipliers,
    build_factor_plan,
)
from quantide.data.datasets.store import (
    read_daily_bars,
    rebase_daily_adjust,
    restore_daily_backups,
    write_daily_bars,
)


def _bars(rows: list[tuple[dt.date, str, float | None]], *, close: float = 10.0) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "date": [row[0] for row in rows],
            "asset": [row[1] for row in rows],
            "open": [close] * len(rows),
            "high": [close] * len(rows),
            "low": [close] * len(rows),
            "close": [close] * len(rows),
            "volume": [100.0] * len(rows),
            "amount": [1000.0] * len(rows),
            "adjust": [row[2] for row in rows],
            "is_st": [False] * len(rows),
            "up_limit": [close * 1.1] * len(rows),
            "down_limit": [close * 0.9] * len(rows),
        }
    )


D1, D2, D3 = dt.date(2024, 1, 2), dt.date(2024, 1, 3), dt.date(2024, 1, 4)


def test_plan_uses_last_overlap_point_and_rewrites_only_adjust():
    old = _bars([(D1, "A", 1.0), (D2, "A", 1.5), (D3, "A", 2.0), (D1, "B", 3.0), (D2, "B", 3.0)])
    new = {
        "A": 4.0,
        "B": 9.0,
    }
    plan = build_factor_plan(old, new)
    assert plan.ok is True
    assert plan.multipliers == {"A": pytest.approx(2.0), "B": pytest.approx(3.0)}
    assert {item.asset: item.last_overlap for item in plan.assets} == {
        "A": D3.isoformat(),
        "B": D2.isoformat(),
    }
    assert plan.skipped_delisted_assets == 0

    rewritten, counts = apply_multipliers(old, plan.multipliers)
    assert counts == {"A": 3, "B": 2}
    assert rewritten["adjust"].to_list() == [2.0, 3.0, 4.0, 9.0, 9.0]
    assert rewritten.drop("adjust").equals(old.drop("adjust"))


def test_plan_skips_delisted_assets_and_groups_requests_by_last_day():
    from quantide.data.datasets.factor_switch import factor_request_groups

    old = _bars([(D1, "A", 1.0), (D2, "A", 1.0), (D3, "B", 2.0)])
    plan = build_factor_plan(old, {"A": 2.0}, delisted_assets={"B"})
    assert plan.ok is True
    assert plan.skipped_delisted_assets == 1
    assert plan.multipliers == {"A": pytest.approx(2.0)}
    assert factor_request_groups(old, delisted_assets={"B"}) == (
        (D2.isoformat(), ("A",)),
    )


def test_plan_requires_last_point_for_every_in_market_asset():
    old = _bars([(D1, "A", 1.0), (D1, "B", 1.0)])
    new = {"A": 2.0}
    plan = build_factor_plan(old, new)
    assert plan.ok is False
    assert plan.missing_overlap_assets == ("B",)


def test_plan_rejects_non_positive_factor():
    old = _bars([(D1, "A", 1.0)])
    with pytest.raises(FactorSwitchError, match="非正|有限正数"):
        build_factor_plan(old, {"A": 0.0})
    with pytest.raises(FactorSwitchError, match="非正|有限正数"):
        build_factor_plan(old, {"A": -1.0})


def test_store_rebase_rewrites_atomically_with_backup_and_restore(tmp_path):
    config = tmp_path / "config"
    market = tmp_path / "market"
    previous = set_app_config_dir_override(config)
    try:
        old = _bars([(D1, "A", 1.0), (D2, "A", 1.5), (D1, "B", 3.0)])
        write_daily_bars(old, market)
        before = read_daily_bars(market)
        backup_dir = tmp_path / "backup"
        result = rebase_daily_adjust({"A": 2.0, "B": 3.0}, market, backup_dir=backup_dir)
        assert result["rewritten_rows"] == {"A": 2, "B": 1}
        assert result["touched_files"] == 1
        after = read_daily_bars(market)
        assert after["adjust"].to_list() == [2.0, 9.0, 3.0]
        assert after.drop("adjust").equals(before.drop("adjust"))
        assert restore_daily_backups(result["backups"]) == 1
        restored = read_daily_bars(market)
        assert restored["adjust"].to_list() == [1.0, 3.0, 1.5]
    finally:
        set_app_config_dir_override(previous)


def test_monthly_preview_matches_full_history_with_overlaps_and_late_nulls(tmp_path):
    from quantide.data.datasets.factor_history import factor_history
    from quantide.data.datasets.store import daily_bars_root
    from quantide.service.provider_preview import _factor_summary, _FactorState, _local_summary

    root = daily_bars_root(tmp_path)
    root.mkdir(parents=True)
    feb = dt.date(2024, 2, 1)
    mar = dt.date(2024, 3, 1)
    _bars([(D1, "A", 1.0), (D2, "A", 1.5), (feb, "A", 2.0), (mar, "B", 3.0)]).write_parquet(
        root / "a.parquet"
    )
    _bars([(D1, "A", 1.1), (feb, "A", None), (D1, "B", 2.0)]).write_parquet(root / "b.parquet")
    expected = read_daily_bars(tmp_path)
    snapshot = factor_history(tmp_path)
    assert snapshot.height == 2
    assert _local_summary(snapshot) == _local_summary(expected)
    state = _FactorState(ports=None, factor_rows=[(D2, "A", 3.0), (mar, "B", 6.0)])
    evidence = _factor_summary(snapshot, None, state, delisted_assets=set())
    assert evidence["ok"] and evidence["rewritten_rows"] == 4
    assert evidence == _factor_summary(expected, None, state, delisted_assets=set())


def test_bad_factor_before_the_overlap_day_still_blocks_switch(tmp_path):
    from types import SimpleNamespace

    from quantide.data.datasets.factor_history import factor_history
    from quantide.data.datasets.store import daily_bars_root
    from quantide.service.provider_preview import _assess_factor

    root = daily_bars_root(tmp_path)
    root.mkdir(parents=True)
    _bars([(D1, "A", 0.0), (D2, "A", 1.0)]).write_parquet(root / "legacy.parquet")
    provider = SimpleNamespace(capabilities=())
    report = _assess_factor(provider, str(tmp_path), factor_history(tmp_path), None)
    assert not report["ok"]
    assert "非正" in report["error"]
