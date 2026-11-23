"""PIT universe modes: index membership union and deterministic sampling."""

from __future__ import annotations

import datetime as dt

import polars as pl
import pytest

from quantide.factors.universe import UniverseFilterConfig
from quantide.strategies.example import _ml_support


class _SyntheticCalendar:
    day_frames = object()

    def __init__(self, start: dt.date, end: dt.date) -> None:
        self.days = [start + dt.timedelta(days=index) for index in range((end - start).days + 1)]

    def get_trade_dates(self, start: dt.date, end: dt.date) -> tuple[dt.date, ...]:
        return tuple(day for day in self.days if start <= day <= end)


@pytest.fixture(autouse=True)
def _synthetic_calendar(monkeypatch):
    monkeypatch.setattr(
        _ml_support,
        "calendar",
        _SyntheticCalendar(dt.date(2023, 12, 1), dt.date(2025, 12, 31)),
    )
    _ml_support._INDEX_POOL_CACHE.clear()
    yield
    _ml_support._INDEX_POOL_CACHE.clear()


def _bars(day: dt.date, assets: list[str]) -> pl.DataFrame:
    rows = []
    for index, asset in enumerate(assets):
        close = 10.0 + index
        rows.append(
            {
                "date": day,
                "asset": asset,
                "open": close,
                "high": close + 0.5,
                "low": close - 0.5,
                "close": close,
                "volume": 1000.0,
                "amount": 10_000.0 + index,
                "total_mv": 1_000.0 * (index + 1),
            }
        )
    return pl.DataFrame(rows)


def _snapshot(index_code: str, day: dt.date, assets: list[str]) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "date": [day] * len(assets),
            "index_code": [index_code] * len(assets),
            "con_code": assets,
            "weight": [1.0 / len(assets)] * len(assets),
        }
    )


class _Store:
    def __init__(self, frames: list[pl.DataFrame]) -> None:
        self._frames = frames

    def constituents(self, index_code, as_of=None, include_weight=False):
        frames = [
            frame.filter(pl.col("index_code") == index_code)
            for frame in self._frames
            if "index_code" in frame.columns
        ]
        frames = [frame for frame in frames if not frame.is_empty()]
        if not frames:
            return pl.DataFrame()
        merged = pl.concat(frames)
        if as_of is not None:
            merged = merged.filter(pl.col("date") <= as_of)
        if merged.is_empty():
            return pl.DataFrame()
        latest = merged["date"].max()
        out = merged.filter(pl.col("date") == latest).sort("con_code")
        return out if include_weight else out.drop("weight")


def _install_store(monkeypatch, frames: list[pl.DataFrame]) -> None:
    store = _Store(frames)
    monkeypatch.setattr("quantide.data.get_index_weight_store", lambda: store)


def test_index_pit_unions_each_selected_index_and_dedupes(monkeypatch) -> None:
    day = dt.date(2024, 3, 4)
    _install_store(
        monkeypatch,
        [
            _snapshot("000300.SH", dt.date(2024, 2, 29), ["A.SZ", "B.SZ", "C.SZ"]),
            _snapshot("000905.SH", dt.date(2024, 3, 1), ["B.SZ", "D.SZ"]),
        ],
    )
    bars = _bars(day, ["A.SZ", "B.SZ", "C.SZ", "D.SZ", "E.SZ"])

    selected = _ml_support._filter_universe(
        bars,
        day,
        universe_size=50,
        mode="index_pit",
        index_codes=["000300.SH", "000905.SH"],
        universe_filter=UniverseFilterConfig(min_listing_days=0),
        diagnostics={},
    )

    assert selected == ["A.SZ", "B.SZ", "C.SZ", "D.SZ"]
    assert "E.SZ" not in selected


def test_index_pit_intersects_with_pit_tradable_cross_section(monkeypatch) -> None:
    day = dt.date(2024, 3, 4)
    _install_store(
        monkeypatch,
        [_snapshot("000300.SH", dt.date(2024, 3, 1), ["A.SZ", "B.SZ", "SUSPENDED.SZ"])],
    )
    bars = _bars(day, ["A.SZ", "B.SZ", "SUSPENDED.SZ"]).with_columns(
        pl.when(pl.col("asset") == "SUSPENDED.SZ")
        .then(pl.lit(0.0))
        .otherwise(pl.col("volume"))
        .alias("volume")
    )

    selected = _ml_support._filter_universe(
        bars,
        day,
        universe_size=50,
        mode="index_pit",
        index_codes=["000300.SH"],
        universe_filter=UniverseFilterConfig(min_listing_days=0),
    )

    assert selected == ["A.SZ", "B.SZ"]


def test_index_pit_without_snapshots_fails_loudly(monkeypatch) -> None:
    """任一指数缺失快照时必须显式失败，不能退回市值/成交额池。"""
    day = dt.date(2024, 3, 4)
    _install_store(monkeypatch, [])
    diagnostics: dict[str, object] = {}
    bars = _bars(day, ["A.SZ", "B.SZ"])

    with pytest.raises(_ml_support.IndexPitUnavailableError) as excinfo:
        _ml_support._filter_universe(
            bars,
            day,
            universe_size=50,
            mode="index_pit",
            index_codes=["000300.SH", "000905.SH"],
            universe_filter=UniverseFilterConfig(min_listing_days=0),
            diagnostics=diagnostics,
        )

    message = str(excinfo.value)
    assert day.isoformat() in message
    assert "000300.SH" in message
    assert "000905.SH" in message
    assert diagnostics[day.isoformat()]["index_pit_unavailable"] == ["000300.SH", "000905.SH"]
    assert _ml_support._INDEX_POOL_CACHE == {}


def test_index_pit_partial_snapshot_coverage_fails_instead_of_partial_union(monkeypatch) -> None:
    """一个指数有快照、另一个只有未来快照时，不得返回部分并集。"""
    day = dt.date(2024, 3, 4)
    _install_store(
        monkeypatch,
        [
            _snapshot("000300.SH", dt.date(2024, 3, 1), ["A.SZ", "B.SZ"]),
            # 只有未来快照：PIT 语义下截至 day 不可见。
            _snapshot("000905.SH", dt.date(2024, 3, 5), ["C.SZ"]),
        ],
    )
    diagnostics: dict[str, object] = {}
    bars = _bars(day, ["A.SZ", "B.SZ", "C.SZ"])

    with pytest.raises(_ml_support.IndexPitUnavailableError) as excinfo:
        _ml_support._filter_universe(
            bars,
            day,
            universe_size=50,
            mode="index_pit",
            index_codes=["000300.SH", "000905.SH"],
            universe_filter=UniverseFilterConfig(min_listing_days=0),
            diagnostics=diagnostics,
        )

    message = str(excinfo.value)
    assert "000905.SH" in message
    assert "000300.SH" not in message
    assert diagnostics[day.isoformat()]["index_pit_unavailable"] == ["000905.SH"]
    assert _ml_support._INDEX_POOL_CACHE == {}


def test_index_pit_read_error_fails_loudly(monkeypatch) -> None:
    """成分快照读取异常同样必须失败，不能静默跳过该指数。"""
    day = dt.date(2024, 3, 4)

    class _BrokenStore:
        def constituents(self, index_code, as_of=None, include_weight=False):
            raise RuntimeError("parquet 损坏")

    monkeypatch.setattr("quantide.data.get_index_weight_store", lambda: _BrokenStore())
    bars = _bars(day, ["A.SZ"])

    with pytest.raises(_ml_support.IndexPitUnavailableError) as excinfo:
        _ml_support._filter_universe(
            bars,
            day,
            universe_size=50,
            mode="index_pit",
            index_codes=["000300.SH"],
            universe_filter=UniverseFilterConfig(min_listing_days=0),
        )

    assert "读取失败" in str(excinfo.value)
    assert "000300.SH" in str(excinfo.value)


def test_index_pit_retries_after_snapshots_are_synced(monkeypatch) -> None:
    """失败结果不缓存；补齐快照后同一日期可重试成功。"""
    day = dt.date(2024, 3, 4)
    frames = [_snapshot("000300.SH", dt.date(2024, 3, 1), ["A.SZ", "B.SZ"])]
    _install_store(monkeypatch, frames)
    bars = _bars(day, ["A.SZ", "B.SZ", "C.SZ"])
    config = UniverseFilterConfig(min_listing_days=0)

    with pytest.raises(_ml_support.IndexPitUnavailableError):
        _ml_support._filter_universe(
            bars,
            day,
            universe_size=50,
            mode="index_pit",
            index_codes=["000300.SH", "000905.SH"],
            universe_filter=config,
        )
    assert _ml_support._INDEX_POOL_CACHE == {}

    frames.append(_snapshot("000905.SH", dt.date(2024, 3, 1), ["C.SZ"]))
    selected = _ml_support._filter_universe(
        bars,
        day,
        universe_size=50,
        mode="index_pit",
        index_codes=["000300.SH", "000905.SH"],
        universe_filter=config,
    )

    assert selected == ["A.SZ", "B.SZ", "C.SZ"]
    assert (("000300.SH", "000905.SH"), day) in _ml_support._INDEX_POOL_CACHE


def test_index_pit_empty_cross_section_still_fails_on_missing_snapshot(monkeypatch) -> None:
    """目标日无行情也不能掩盖成分快照缺失，否则会被误报成「无信号」。"""
    day = dt.date(2024, 3, 4)
    _install_store(monkeypatch, [])
    bars = _bars(dt.date(2024, 3, 1), ["A.SZ", "B.SZ"])
    diagnostics: dict[str, object] = {}

    with pytest.raises(_ml_support.IndexPitUnavailableError, match="000300.SH"):
        _ml_support._filter_universe(
            bars,
            day,
            universe_size=50,
            mode="index_pit",
            index_codes=["000300.SH"],
            universe_filter=UniverseFilterConfig(min_listing_days=0),
            diagnostics=diagnostics,
        )

    assert diagnostics[day.isoformat()]["index_pit_unavailable"] == ["000300.SH"]


def test_random_sample_is_reproducible_across_calls_and_processes() -> None:
    day = dt.date(2024, 3, 4)
    assets = [f"{index:06d}.SZ" for index in range(1, 41)]
    bars = _bars(day, assets)
    config = UniverseFilterConfig(min_listing_days=0)

    first = _ml_support._filter_universe(
        bars, day, 10, mode="random_sample", universe_filter=config, seed=7
    )
    second = _ml_support._filter_universe(
        bars, day, 10, mode="random_sample", universe_filter=config, seed=7
    )

    assert first == second
    assert len(first) == 10
    # The rank is a pure function of ``seed`` and the asset code: no Python
    # ``hash()`` (process randomisation) and no trade date.
    rank = _ml_support._stable_universe_rank("000001.SZ", "random_sample", 7)
    assert rank == _ml_support._stable_universe_rank("000001.SZ", "random_sample", 7)
    assert rank != _ml_support._stable_universe_rank("000001.SZ", "random_sample", 8)
    assert len(rank) == 16


def test_random_sample_seed_changes_the_sample() -> None:
    day = dt.date(2024, 3, 4)
    assets = [f"{index:06d}.SZ" for index in range(1, 41)]
    bars = _bars(day, assets)
    config = UniverseFilterConfig(min_listing_days=0)

    seed_one = _ml_support._filter_universe(
        bars, day, 10, mode="random_sample", universe_filter=config, seed=1
    )
    seed_two = _ml_support._filter_universe(
        bars, day, 10, mode="random_sample", universe_filter=config, seed=2
    )

    assert seed_one != seed_two
    assert len(seed_one) == len(seed_two) == 10


def test_random_sample_keeps_holdings_first() -> None:
    day = dt.date(2024, 3, 4)
    assets = [f"{index:06d}.SZ" for index in range(1, 41)]
    bars = _bars(day, assets)

    selected = _ml_support._filter_universe(
        bars,
        day,
        3,
        mode="random_sample",
        holdings=["000039.SZ"],
        universe_filter=UniverseFilterConfig(min_listing_days=0),
        seed=3,
    )

    assert "000039.SZ" in selected
    assert len(selected) == 3


def test_unknown_universe_mode_is_rejected() -> None:
    from quantide.strategies.example.ml_momentum_reversal import MLMomentumReversalStrategy

    with pytest.raises(ValueError, match="不支持的股票池模式"):
        MLMomentumReversalStrategy(broker=object(), config={"universe_mode": "magic"})


def test_panel_cache_key_tracks_universe_seed() -> None:
    """Two seeds select different samples, so they must not share a panel cache."""
    from quantide.strategies.example.ml_momentum_reversal import MLMomentumReversalStrategy

    day = dt.date(2024, 3, 4)
    first = MLMomentumReversalStrategy(
        broker=object(), config={"universe_seed": 1, "universe_mode": "random_sample"}
    )
    second = MLMomentumReversalStrategy(
        broker=object(), config={"universe_seed": 2, "universe_mode": "random_sample"}
    )

    assert first._panel_cache_key(day) != second._panel_cache_key(day)
    assert first._panel_cache_key(day) == first._panel_cache_key(day)


def test_index_pit_ignores_pool_size_and_returns_full_union(monkeypatch) -> None:
    """`index_pit` 使用所选指数合并后的全量成分，不按股票池大小截断。"""
    day = dt.date(2024, 3, 4)
    _install_store(
        monkeypatch,
        [
            _snapshot("000300.SH", dt.date(2024, 3, 1), ["A.SZ", "B.SZ", "C.SZ"]),
            _snapshot("000905.SH", dt.date(2024, 3, 1), ["D.SZ", "E.SZ"]),
        ],
    )
    bars = _bars(day, ["A.SZ", "B.SZ", "C.SZ", "D.SZ", "E.SZ", "F.SZ"])

    selected = _ml_support._filter_universe(
        bars,
        day,
        universe_size=2,
        mode="index_pit",
        index_codes=["000300.SH", "000905.SH"],
        universe_filter=UniverseFilterConfig(min_listing_days=0),
        seed=999,
    )

    assert selected == ["A.SZ", "B.SZ", "C.SZ", "D.SZ", "E.SZ"]


def test_random_sample_honours_pool_size_and_seed(monkeypatch) -> None:
    day = dt.date(2024, 3, 4)
    bars = _bars(day, [f"{index:06d}.SZ" for index in range(1, 41)])

    selected = _ml_support._filter_universe(
        bars,
        day,
        universe_size=7,
        mode="random_sample",
        universe_filter=UniverseFilterConfig(min_listing_days=0),
        seed=11,
    )

    assert len(selected) == 7
    assert selected == _ml_support._filter_universe(
        bars,
        day,
        universe_size=7,
        mode="random_sample",
        universe_filter=UniverseFilterConfig(min_listing_days=0),
        seed=11,
    )


def test_market_cap_trim_truncates_to_pool_size(monkeypatch) -> None:
    day = dt.date(2024, 3, 4)
    bars = _bars(day, [f"{index:06d}.SZ" for index in range(1, 21)])

    selected = _ml_support._filter_universe(
        bars,
        day,
        universe_size=5,
        mode="market_cap_trim",
        universe_filter=UniverseFilterConfig(min_listing_days=0),
    )

    assert len(selected) == 5


def test_liquidity_is_not_a_supported_mode() -> None:
    assert _ml_support.UNIVERSE_MODES == {
        "index_pit",
        "random_sample",
        "market_cap_trim",
    }


def test_index_pit_ignores_legacy_max_universe_size_cap(monkeypatch) -> None:
    """A legacy ``max_universe_size`` must not pre-truncate the index union."""
    day = dt.date(2024, 3, 4)
    _install_store(
        monkeypatch,
        [_snapshot("000300.SH", dt.date(2024, 3, 1), ["A.SZ", "B.SZ", "C.SZ", "F.SZ"])],
    )
    # F.SZ has the smallest traded amount, i.e. it is ranked last by the size cap.
    bars = _bars(day, ["A.SZ", "B.SZ", "C.SZ", "D.SZ", "E.SZ", "F.SZ"])

    selected = _ml_support._filter_universe(
        bars,
        day,
        universe_size=50,
        mode="index_pit",
        index_codes=["000300.SH"],
        universe_filter=UniverseFilterConfig(min_listing_days=0, max_universe_size=3),
    )

    assert "F.SZ" in selected


def test_random_sample_ignores_legacy_max_universe_size_cap(monkeypatch) -> None:
    """Sampling must draw from the whole tradable cross-section, not the top 3."""
    day = dt.date(2024, 3, 4)
    assets = [f"{index:06d}.SZ" for index in range(1, 41)]
    bars = _bars(day, assets)

    selected = _ml_support._filter_universe(
        bars,
        day,
        universe_size=10,
        mode="random_sample",
        universe_filter=UniverseFilterConfig(min_listing_days=0, max_universe_size=3),
        seed=11,
    )

    assert len(selected) == 10
    # Only the three largest-amount names would survive the old cap.
    assert not set(selected) <= {"000038.SZ", "000039.SZ", "000040.SZ"}


def test_market_cap_trim_still_honours_max_universe_size(monkeypatch) -> None:
    """The cap stays active for the mode that actually relies on it."""
    day = dt.date(2024, 3, 4)
    assets = [f"{index:06d}.SZ" for index in range(1, 21)]
    bars = _bars(day, assets)

    selected = _ml_support._filter_universe(
        bars,
        day,
        universe_size=10,
        mode="market_cap_trim",
        universe_filter=UniverseFilterConfig(min_listing_days=0, max_universe_size=5),
    )

    assert len(selected) <= 5


def test_index_pit_rejects_a_stale_constituent_snapshot(monkeypatch) -> None:
    """A year-old snapshot is not a valid point-in-time constituent list."""
    day = dt.date(2025, 3, 4)
    _install_store(
        monkeypatch,
        [_snapshot("000300.SH", dt.date(2024, 3, 1), ["A.SZ", "B.SZ"])],
    )
    diagnostics: dict[str, object] = {}
    bars = _bars(day, ["A.SZ", "B.SZ"])

    with pytest.raises(_ml_support.IndexPitUnavailableError) as excinfo:
        _ml_support._filter_universe(
            bars,
            day,
            universe_size=50,
            mode="index_pit",
            index_codes=["000300.SH"],
            universe_filter=UniverseFilterConfig(min_listing_days=0),
            diagnostics=diagnostics,
        )

    assert "过期" in str(excinfo.value)
    assert diagnostics[day.isoformat()]["index_pit_unavailable"] == ["000300.SH"]
    assert diagnostics[day.isoformat()]["index_snapshot_dates"] == {
        "000300.SH": "2024-03-01"
    }
    assert "过期" in str(diagnostics[day.isoformat()]["index_pit_reasons"]["000300.SH"])


def test_index_pit_accepts_a_snapshot_within_the_freshness_bound(monkeypatch) -> None:
    day = dt.date(2024, 3, 4)
    _install_store(
        monkeypatch,
        [_snapshot("000300.SH", dt.date(2024, 1, 15), ["A.SZ", "B.SZ"])],
    )
    diagnostics: dict[str, object] = {}
    bars = _bars(day, ["A.SZ", "B.SZ"])

    selected = _ml_support._filter_universe(
        bars,
        day,
        universe_size=50,
        mode="index_pit",
        index_codes=["000300.SH"],
        universe_filter=UniverseFilterConfig(min_listing_days=0),
        diagnostics=diagnostics,
    )

    assert selected == ["A.SZ", "B.SZ"]
    assert diagnostics[day.isoformat()]["index_snapshot_dates"]["000300.SH"] == "2024-01-15"
