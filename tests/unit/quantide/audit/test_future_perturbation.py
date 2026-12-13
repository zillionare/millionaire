"""Future-data perturbation tests."""

from __future__ import annotations

import datetime as dt

import polars as pl

from quantide.audit.checks import future_invariance_check, ledger_invariant_check
from quantide.audit.future import (
    PerturbationResult,
    assert_future_invariance,
    cutoff_from_frame,
    frame_digest,
    perturb_frame,
)
from quantide.audit.models import AuditStatus


def _frame() -> pl.DataFrame:
    dates = [dt.date(2024, 1, day) for day in range(1, 6)]
    rows = []
    for asset in ("000001", "000002"):
        for index, day in enumerate(dates):
            rows.append(
                {
                    "asset": asset,
                    "date": day,
                    "available_at": day,
                    "x": float(index + 1),
                    "price": 10.0 + index,
                }
            )
    return pl.DataFrame(rows)


def _good_pipeline(frame: pl.DataFrame) -> pl.DataFrame:
    return frame.with_columns((pl.col("x") - pl.col("x").shift(1).over("asset")).alias("signal"))


def _bad_pipeline(frame: pl.DataFrame) -> pl.DataFrame:
    return frame.with_columns((pl.col("x") - pl.col("x").mean()).alias("signal"))


def test_frame_digest_is_stable() -> None:
    assert frame_digest(_frame()) == frame_digest(_frame())
    assert frame_digest(_frame()) != frame_digest(_frame().filter(pl.col("asset") == "000001"))


def test_frame_digest_ignores_a_retained_all_valid_bitmap() -> None:
    """Equal content must hash equally, whatever the source buffer layout.

    Filtering a column with nulls can keep the source validity bitmap even when
    the kept prefix has no nulls.  Hashing the raw IPC bytes then reports a
    difference between two logically equal frames, which the future-invariance
    check misreads as a leak (seen on the built-in ``m30_limit_distance``).
    """
    full = pl.DataFrame(
        {
            "asset": ["000001"] * 4 + ["000002"] * 4,
            "x": [1.0, None, None, None, 1.0, None, None, None],
        }
    )
    prefix = full.filter(pl.col("x").is_not_null())
    fresh = pl.DataFrame({"asset": ["000001", "000002"], "x": [1.0, 1.0]})

    assert prefix.equals(fresh)
    assert prefix["x"].to_arrow().buffers()[0] is not None
    assert frame_digest(prefix) == frame_digest(fresh)


def test_frame_digest_hashes_the_same_ipc_bytes_through_a_stream() -> None:
    """Streaming the hash must keep digests stable for persisted reports."""
    import hashlib
    import io

    frame = _frame()
    canonical = frame.gather(pl.arange(frame.height, eager=True))
    buffer = io.BytesIO()
    canonical.write_ipc(buffer, compression="uncompressed")
    assert frame_digest(frame) == hashlib.sha256(buffer.getvalue()).hexdigest()


def test_perturbation_only_changes_future_rows() -> None:
    frame = _frame()
    cutoff = dt.date(2024, 1, 3)
    perturbed = perturb_frame(frame, cutoff, "zero", positive_columns=("price",))
    before = frame.filter(pl.col("date") <= cutoff)
    after = perturbed.filter(pl.col("date") <= cutoff)
    assert before.equals(after)
    future = perturbed.filter(pl.col("date") > cutoff)
    assert future["x"].to_list() == [0.0] * future.height
    assert all(value > 0 for value in future["price"].to_list())
    assert cutoff_from_frame(frame) == dt.date(2024, 1, 5)


def test_future_perturbation_passes_independent_shift() -> None:
    results = assert_future_invariance(
        _good_pipeline,
        _frame(),
        dt.date(2024, 1, 3),
        modes=("zero", "random", "extreme"),
        seeds=(3,),
    )
    assert all(result.passed for result in results)
    assert all(result.expected_digest == result.actual_digest for result in results)


def test_future_perturbation_fails_full_sample_leak() -> None:
    results = assert_future_invariance(
        _bad_pipeline,
        _frame(),
        dt.date(2024, 1, 3),
        modes=("zero",),
        positive_columns=("price",),
    )
    assert len(results) == 1
    assert not results[0].passed
    assert results[0].first_difference["kind"] == "future_dependency"
    assert results[0].first_difference["time"] == "2024-01-01"


def test_check_adapter_reports_pass_and_failure() -> None:
    good = future_invariance_check(
        "future",
        _good_pipeline,
        _frame(),
        dt.date(2024, 1, 3),
        modes=("zero",),
        positive_columns=("price",),
    )
    assert good.status is AuditStatus.PASS
    bad = future_invariance_check(
        "future",
        _bad_pipeline,
        _frame(),
        dt.date(2024, 1, 3),
        modes=("zero",),
        positive_columns=("price",),
    )
    assert bad.status is AuditStatus.FAIL
    assert bad.first_difference is not None
    assert bad.first_difference.kind == "future_dependency"
    empty = future_invariance_check(
        "future",
        _good_pipeline,
        _frame(),
        dt.date(2024, 1, 3),
        modes=(),
        seeds=(),
    )
    assert empty.status is AuditStatus.INCONCLUSIVE


def test_intraday_availability_compares_full_precision() -> None:
    moments = [
        dt.datetime(2024, 1, 2, 10, 0),
        dt.datetime(2024, 1, 2, 10, 30),
        dt.datetime(2024, 1, 2, 11, 0),
    ]
    frame = pl.DataFrame(
        {
            "asset": ["a"] * 3,
            "date": moments,
            "available_at": moments,
            "x": [1.0, 2.0, 3.0],
        }
    )

    def leaky(data: pl.DataFrame) -> pl.DataFrame:
        return data.with_columns((pl.col("x") - pl.col("x").mean()).alias("signal"))

    results = assert_future_invariance(
        leaky,
        frame,
        moments[1],
        modes=("zero",),
        date_col="date",
    )
    assert results[0].perturbed_rows == 1
    assert not results[0].passed


def test_clear_failure_dominates_inconclusive_perturbations() -> None:
    dates = [dt.date(2024, 1, day) for day in range(1, 4)]
    frame = pl.DataFrame(
        {
            "asset": ["a"] * 3,
            "date": dates,
            "available_at": dates,
            "x": [0.0, 0.0, 0.0],
        }
    )

    def leaky(data: pl.DataFrame) -> pl.DataFrame:
        return data.with_columns((pl.col("x") - pl.col("x").mean()).alias("signal"))

    check = future_invariance_check(
        "future",
        leaky,
        frame,
        dates[0],
        modes=("zero", "extreme"),
    )
    assert check.status is AuditStatus.FAIL
    assert check.first_difference is not None
    assert check.first_difference.column == "signal"
    assert check.details["mode"] == "extreme"


def test_failure_without_comparison_evidence_remains_inconclusive(monkeypatch) -> None:
    from quantide.audit import checks

    results = [
        PerturbationResult(
            mode="extreme",
            seed=0,
            passed=False,
            message="future rows changed pre-cutoff output",
            changed_cells=0,
        )
    ]
    monkeypatch.setattr(checks, "assert_future_invariance", lambda *args, **kwargs: results)
    check = checks.future_invariance_check(
        "future",
        _good_pipeline,
        _frame(),
        dt.date(2024, 1, 3),
    )
    assert check.status is AuditStatus.INCONCLUSIVE


def test_cutoff_without_future_rows_is_inconclusive() -> None:
    check = future_invariance_check(
        "future",
        _good_pipeline,
        _frame(),
        dt.date(2024, 1, 5),
        modes=("zero",),
    )
    assert check.status is AuditStatus.INCONCLUSIVE
    assert "no future rows" in check.message


def test_empty_pipeline_output_is_inconclusive() -> None:
    check = future_invariance_check(
        "future",
        lambda data: data.head(0),
        _frame(),
        dt.date(2024, 1, 3),
        modes=("zero",),
    )
    assert check.status is AuditStatus.INCONCLUSIVE
    assert "no comparable pre-cutoff output" in check.message


def test_perturbation_without_input_change_is_inconclusive() -> None:
    d1, d2 = dt.date(2024, 1, 1), dt.date(2024, 1, 2)
    frame = pl.DataFrame(
        {
            "asset": ["a", "a"],
            "date": [d1, d2],
            "available_at": [d1, d2],
            "x": [0.0, 0.0],
            "price": [0.0, 0.0],
        }
    )
    check = future_invariance_check(
        "future",
        lambda data: data.with_columns((pl.col("x") + 1).alias("signal")),
        frame,
        d1,
        modes=("zero",),
        positive_columns=(),
    )
    assert check.status is AuditStatus.INCONCLUSIVE
    assert "did not change any input value" in check.message


def test_future_positions_scatter_and_gather_exactly_the_future_rows() -> None:
    """The UInt32 position path must match the list-based row contract.

    Multi-million-row panels scatter replacements and count changed cells at
    these positions; a Series index keeps that from being rebuilt per column.
    """
    from quantide.audit.future import _changed_cells, _future_positions, _future_rows

    frame = _intraday_frame()
    cutoff = dt.datetime(2024, 1, 2, 10, 0)
    rows = _future_rows(frame, cutoff, "available_at")
    positions = _future_positions(frame, cutoff, "available_at")
    assert rows == [1, 3]
    assert positions.to_list() == rows
    assert positions.dtype == pl.UInt32

    perturbed = perturb_frame(frame, cutoff, "zero")
    assert perturbed["x"].to_list() == [1.0, 0.0, 3.0, 0.0]
    assert _changed_cells(frame, perturbed, positions, ["x", "price"]) == 4
    # Scalar fallback dtypes (nanoseconds, tz-aware) still agree.
    nanoseconds = frame.with_columns(pl.col("available_at").cast(pl.Datetime("ns")))
    assert _future_positions(nanoseconds, cutoff, "available_at").to_list() == rows


def test_random_perturbation_varies_values_per_row() -> None:
    cutoff = dt.date(2024, 1, 3)
    first = perturb_frame(_frame(), cutoff, "random", seed=5)
    second = perturb_frame(_frame(), cutoff, "random", seed=5)
    future = first.filter(pl.col("date") > cutoff)
    assert len(set(future["x"].to_list())) > 1
    assert first.equals(second)


def test_future_row_detection_covers_dates_datetimes_and_nulls() -> None:
    from quantide.audit.future import _future_rows

    days = [dt.date(2024, 1, 2), dt.date(2024, 1, 3), None, dt.date(2024, 1, 4)]
    frame = pl.DataFrame({"available_at": days}, schema={"available_at": pl.Date})
    assert _future_rows(frame, dt.date(2024, 1, 3), "available_at") == [3]

    moments = [
        dt.datetime(2024, 1, 2, 10, 0),
        dt.datetime(2024, 1, 2, 10, 30),
        dt.datetime(2024, 1, 2, 11, 0),
    ]
    frame = pl.DataFrame({"available_at": moments})
    assert _future_rows(frame, moments[1], "available_at") == [2]
    # A date cutoff covers that whole trading day.
    assert _future_rows(frame, dt.date(2024, 1, 2), "available_at") == []


def _intraday_frame() -> pl.DataFrame:
    moments = [
        dt.datetime(2024, 1, 2, 10, 0),
        dt.datetime(2024, 1, 2, 10, 30),
        dt.datetime(2024, 1, 2, 11, 0),
        dt.datetime(2024, 1, 2, 13, 30),
    ]
    return pl.DataFrame(
        {
            "asset": ["a"] * 4,
            "date": moments,
            "available_at": [moments[0], moments[1], None, moments[3]],
            "x": [1.0, 2.0, 3.0, 4.0],
            "price": [10.0, 11.0, 12.0, 13.0],
        }
    )


def test_naive_datetimes_keep_the_wall_clock_against_an_aware_cutoff() -> None:
    """A naive session compared to ``10:00+08:00`` keeps the 10:00 wall clock."""
    from zoneinfo import ZoneInfo

    from quantide.audit.future import _future_rows

    frame = _intraday_frame()
    cutoff = dt.datetime(2024, 1, 2, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert _future_rows(frame, cutoff, "available_at") == [1, 3]

    # The reported counter-example: the cutoff row itself and a null stay put.
    probe = pl.DataFrame(
        {
            "available_at": [
                dt.datetime(2024, 1, 2, 10, 0),
                dt.datetime(2024, 1, 2, 10, 30),
                None,
            ]
        },
        schema={"available_at": pl.Datetime("us")},
    )
    assert _future_rows(probe, cutoff, "available_at") == [1]

    perturbed = perturb_frame(frame, cutoff, "zero")
    assert perturbed["x"].to_list() == [1.0, 0.0, 3.0, 0.0]
    assert perturbed["available_at"].to_list() == frame["available_at"].to_list()

    # The full audit (including the ``_before_cutoff`` prefix) must complete.
    good = future_invariance_check("future", _good_pipeline, frame, cutoff, modes=("zero",))
    assert good.status is AuditStatus.PASS
    bad = future_invariance_check("future", _bad_pipeline, frame, cutoff, modes=("zero",))
    assert bad.status is AuditStatus.FAIL
    assert bad.first_difference is not None
    assert bad.first_difference.kind == "future_dependency"


def test_date_cutoff_covers_the_whole_intraday_session() -> None:
    moments = [
        dt.datetime(2024, 1, 2, 9, 0),
        dt.datetime(2024, 1, 2, 23, 59, 59, 999999),
        dt.datetime(2024, 1, 3, 9, 0),
    ]
    frame = pl.DataFrame(
        {
            "asset": ["a"] * 3,
            "date": moments,
            "available_at": moments,
            "x": [1.0, 2.0, 3.0],
        }
    )
    perturbed = perturb_frame(frame, dt.date(2024, 1, 2), "zero")
    assert perturbed["x"].to_list() == [1.0, 2.0, 0.0]
    assert perturbed["date"].to_list() == frame["date"].to_list()


def test_aware_datetime_columns_compare_instants_and_keep_wall_clock_fallbacks() -> None:
    from zoneinfo import ZoneInfo

    from quantide.audit.future import _future_rows

    aware = _intraday_frame().with_columns(
        pl.col("date").dt.replace_time_zone("Asia/Shanghai"),
        pl.col("available_at").dt.replace_time_zone("Asia/Shanghai"),
    )
    # A naive cutoff adopts the column's zone without moving the wall clock.
    assert _future_rows(aware, dt.datetime(2024, 1, 2, 10, 0), "available_at") == [1, 3]
    # An aware cutoff in another zone compares the same instant.
    utc_cutoff = dt.datetime(2024, 1, 2, 2, 0, tzinfo=dt.UTC)
    assert _future_rows(aware, utc_cutoff, "available_at") == [1, 3]
    assert _future_rows(
        aware,
        dt.datetime(2024, 1, 2, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
        "available_at",
    ) == [1, 3]

    check = future_invariance_check("future", _good_pipeline, aware, utc_cutoff, modes=("zero",))
    assert check.status is AuditStatus.PASS

    # The prefix filter keeps the same wall clock for a naive cutoff and the
    # whole day for a date cutoff.
    from quantide.audit.future import _before_cutoff

    assert _before_cutoff(aware, "date", dt.datetime(2024, 1, 2, 10, 0)).height == 1
    assert _before_cutoff(aware, "date", dt.date(2024, 1, 2)).height == aware.height


def test_nanosecond_datetimes_keep_the_historical_microsecond_cutoff() -> None:
    from quantide.audit.future import _future_rows

    base = dt.datetime(2024, 1, 2, 10, 0)
    start = pl.Series("x", [base]).cast(pl.Datetime("ns")).dt.epoch("ns")[0]
    series = pl.Series("available_at", [start, start + 1, start + 1_000], dtype=pl.Int64).cast(
        pl.Datetime("ns")
    )
    # Python datetime conversion truncates to microseconds, so +1ns is equal to
    # the cutoff; only +1us is future.  The vector path must not change this.
    assert _future_rows(pl.DataFrame({"available_at": series}), base, "available_at") == [2]


def test_first_difference_keeps_microsecond_evidence_for_nanoseconds() -> None:
    from quantide.audit.future import _first_difference

    base = dt.datetime(2024, 1, 2, 10, 0)
    start = pl.Series("x", [base]).cast(pl.Datetime("ns")).dt.epoch("ns")[0]
    expected = pl.DataFrame(
        {
            "date": pl.Series("date", [start], dtype=pl.Int64).cast(pl.Datetime("ns")),
            "asset": ["a"],
            "x": [1.0],
        }
    )
    actual = expected.with_columns(
        pl.Series("date", [start + 1], dtype=pl.Int64).cast(pl.Datetime("ns"))
    )
    # The historical to_dicts evidence compares microseconds; a sub-microsecond
    # difference was never reported and must not start failing audits now.
    assert _first_difference(expected, actual, "date") == {}


def test_future_rows_matches_the_scalar_contract_across_datetime_precisions() -> None:
    from quantide.audit.future import _future_rows, _is_future

    cutoff = dt.date(2024, 1, 2)
    day_ns = 86_400_000_000_000
    for unit, divisor in (("ms", 1_000_000), ("us", 1_000), ("ns", 1)):
        epoch = pl.Series("x", [dt.datetime(2024, 1, 2)]).cast(pl.Datetime(unit)).dt.epoch(unit)[0]
        last = day_ns // divisor - 1
        # Midnight, the last tick of the day, and the first tick after it.
        offsets = [0, last, last + 1, last + 2]
        series = pl.Series(
            "available_at", [epoch + offset for offset in offsets], dtype=pl.Int64
        ).cast(pl.Datetime(unit))
        frame = pl.DataFrame({"available_at": series})
        expected = [
            index for index, value in enumerate(series.to_list()) if _is_future(value, cutoff)
        ]
        assert _future_rows(frame, cutoff, "available_at") == expected


def test_intraday_bar_cutoff_keeps_the_closed_bar_and_perturbs_the_next() -> None:
    bars = [dt.datetime(2024, 1, 2, 10, 0) + dt.timedelta(minutes=30 * index) for index in range(4)]
    frame = pl.DataFrame(
        {
            "asset": ["a"] * 4,
            "date": bars,
            "available_at": bars,
            "x": [1.0, 2.0, 3.0, 4.0],
        }
    ).with_columns(
        pl.col("date").cast(pl.Datetime("ms")),
        pl.col("available_at").cast(pl.Datetime("ms")),
    )
    check = future_invariance_check("future", _good_pipeline, frame, bars[0], modes=("zero",))
    assert check.status is AuditStatus.PASS
    perturbed = perturb_frame(frame, bars[0], "zero")
    assert perturbed["x"].to_list() == [1.0, 0.0, 0.0, 0.0]


def test_first_difference_reports_earliest_row_then_column() -> None:
    from quantide.audit.future import _first_difference

    d1, d2 = dt.date(2024, 1, 2), dt.date(2024, 1, 3)
    expected = pl.DataFrame({"date": [d1, d2], "asset": ["a", "b"], "x": [1.0, 2.0], "y": [10, 20]})
    actual = expected.with_columns(
        pl.when(pl.int_range(0, pl.len()) == 0).then(pl.lit(5.0)).otherwise(pl.col("x")).alias("x"),
        pl.when(pl.int_range(0, pl.len()) == 1).then(pl.lit(99)).otherwise(pl.col("y")).alias("y"),
    )
    difference = _first_difference(expected, actual, "date")
    assert difference["row"] == 0
    assert difference["time"] == str(d1)
    assert difference["asset"] == "a"
    assert difference["column"] == "x"
    assert difference["expected"] == 1.0
    assert difference["actual"] == 5.0
    assert _first_difference(expected, expected.clone(), "date") == {}

    shortened = expected.head(1)
    assert _first_difference(expected, shortened, "date")["kind"] == "row_count_mismatch"


def test_ledger_invariant_check_reports_errors() -> None:
    from quantide.audit.account import AccountLedger

    ledger = AccountLedger(100)
    passed = ledger_invariant_check("ledger", ledger)
    assert passed.status is AuditStatus.PASS
    ledger.cash = -1
    failed = ledger_invariant_check("ledger", ledger)
    assert failed.status is AuditStatus.FAIL
    assert "negative" in failed.message
