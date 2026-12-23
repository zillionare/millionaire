"""Future-data perturbation checks for deterministic frame pipelines."""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import math
import random
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import IO, Any, cast

import polars as pl

FramePipeline = Callable[[pl.DataFrame], pl.DataFrame]
NUMERIC_DTYPES = frozenset(
    {
        pl.Int8,
        pl.Int16,
        pl.Int32,
        pl.Int64,
        pl.UInt8,
        pl.UInt16,
        pl.UInt32,
        pl.UInt64,
        pl.Float32,
        pl.Float64,
    }
)
INTEGER_DTYPES = frozenset(
    {
        pl.Int8,
        pl.Int16,
        pl.Int32,
        pl.Int64,
        pl.UInt8,
        pl.UInt16,
        pl.UInt32,
        pl.UInt64,
    }
)
_KEY_COLUMNS = frozenset({"date", "asset", "available_at"})


@dataclass(frozen=True)
class PerturbationResult:
    mode: str
    seed: int
    passed: bool
    message: str = ""
    expected_digest: str = ""
    actual_digest: str = ""
    perturbed_rows: int = 0
    changed_cells: int = 0
    compared_rows: int = 0
    effective_values: int = 0
    first_difference: dict[str, Any] = field(default_factory=dict)


class _DigestSink(io.RawIOBase):
    """Hash IPC bytes as they are written, without buffering the whole frame."""

    def __init__(self) -> None:
        self._digest = hashlib.sha256()

    def writable(self) -> bool:
        return True

    def write(self, block: Any) -> int:
        self._digest.update(block)
        return len(block)

    def hexdigest(self) -> str:
        return self._digest.hexdigest()


def frame_digest(frame: pl.DataFrame) -> str:
    """Return a content digest that ignores buffer layout, not just values.

    Two frames can compare equal (``DataFrame.equals``) yet serialize to
    different IPC bytes when one keeps a source validity bitmap or a multi-chunk
    layout — e.g. a filtered prefix of a column that had nulls later on.  The
    future-invariance check compares digests, so hashing raw bytes would report a
    spurious leak (the built-in ``m30_limit_distance`` hit exactly that). Rechunk
    into one fresh, tightly packed copy first; it is content-preserving and
    leaves genuinely different frames different.

    The copy is hashed as a stream: a 10M-row audit otherwise holds both the
    canonical frame and its complete IPC serialization in memory at once.
    """
    if frame.height:
        # ``rechunk`` does not consistently discard an all-valid validity
        # bitmap across the Arrow versions used by our supported runners. A
        # filtered prefix can therefore hash differently from an equal fresh
        # frame. Rebuild the series from values so the IPC representation is
        # canonical while preserving nulls and dtypes.
        canonical = pl.DataFrame(
            {
                name: pl.Series(name, frame[name].to_list(), dtype=frame[name].dtype)
                for name in frame.columns
            }
        )
    else:
        canonical = frame
    sink = _DigestSink()
    canonical.write_ipc(cast(IO[bytes], sink), compression="uncompressed")
    return sink.hexdigest()


def _as_datetime(value: Any, *, end_of_day: bool) -> dt.datetime:
    if isinstance(value, dt.datetime):
        return value
    moment = dt.time.max if end_of_day else dt.time.min
    return dt.datetime.combine(value, moment)


def _is_future(value: Any, cutoff: Any) -> bool:
    """Compare availability at native precision; a date cutoff covers that day."""
    if isinstance(value, dt.datetime) or isinstance(cutoff, dt.datetime):
        left = _as_datetime(value, end_of_day=False)
        right = _as_datetime(cutoff, end_of_day=not isinstance(cutoff, dt.datetime))
        if left.tzinfo is None and right.tzinfo is not None:
            left = left.replace(tzinfo=right.tzinfo)
        elif left.tzinfo is not None and right.tzinfo is None:
            right = right.replace(tzinfo=left.tzinfo)
        return bool(left > right)
    return bool(value > cutoff)


def _aligned_cutoff(series: pl.Series, cutoff: Any) -> tuple[pl.Series, Any]:
    """Align a column and cutoff on the comparison ``_is_future`` performs.

    ``_is_future`` never converts between zones: a naive side adopts the other
    side's tzinfo, so the wall time is compared as written.  Polars rejects any
    mixed naive/aware comparison, so a naive column drops the cutoff's tzinfo
    (wall clock preserved) and an aware column compares instants in UTC or,
    against a naive cutoff, its own wall clock.
    """
    dtype = series.dtype
    if dtype == pl.Date:
        return series, cutoff.date() if isinstance(cutoff, dt.datetime) else cutoff
    if not isinstance(dtype, pl.Datetime):
        return series, cutoff
    limit = cutoff if isinstance(cutoff, dt.datetime) else dt.datetime.combine(cutoff, dt.time.max)
    if dtype.time_zone is None:
        return series, limit.replace(tzinfo=None)
    if limit.tzinfo is None:
        return series.dt.replace_time_zone(None), limit
    return series.dt.convert_time_zone("UTC"), limit.astimezone(dt.UTC)


def _scalar_future_rows(series: pl.Series, cutoff: Any) -> list[int]:
    """Per-value contract for dtypes Polars cannot compare without conversion."""
    values = series.to_list()
    return [
        index
        for index, value in enumerate(values)
        if value is not None and not _is_null(value) and _is_future(value, cutoff)
    ]


def _is_null(value: Any) -> bool:
    return isinstance(value, float) and math.isnan(value)


def _future_positions(frame: pl.DataFrame, cutoff: Any, available_col: str) -> pl.Series:
    """Row indices strictly after ``cutoff`` as a UInt32 Series for scatter/gather.

    ``perturb_frame`` scatters replacements and ``_changed_cells`` gathers both
    sides at exactly these rows.  A Python index list makes Polars copy it into
    a temporary index column on every call; keeping one UInt32 Series avoids
    that rebuild for each numeric column of a multi-million-row panel.

    Date and microsecond-or-coarser naive Datetime columns take a vectorized
    comparison; tz-aware dtypes, nanosecond columns (whose Python conversion
    historically truncates to microseconds) and exotic dtypes keep the
    per-value contract so the comparison semantics stay identical.
    """
    if available_col not in frame.columns:
        raise ValueError(f"frame missing availability column: {available_col}")
    series = frame[available_col]
    dtype = series.dtype
    if dtype == pl.Date or (
        isinstance(dtype, pl.Datetime) and dtype.time_zone is None and dtype.time_unit != "ns"
    ):
        aligned, limit = _aligned_cutoff(series, cutoff)
        return cast(pl.Series, aligned.gt(limit).fill_null(False).arg_true())
    rows = _scalar_future_rows(series, cutoff)
    return pl.Series("row", rows, dtype=pl.UInt32, strict=False)


def _future_rows(frame: pl.DataFrame, cutoff: Any, available_col: str) -> list[int]:
    """Return row indices whose availability is strictly after the cutoff."""
    return [int(index) for index in _future_positions(frame, cutoff, available_col).to_list()]


def _bounds(series: pl.Series) -> tuple[float, float]:
    if series.dtype not in NUMERIC_DTYPES:
        finite = [
            float(value)
            for value in series.to_list()
            if isinstance(value, (int, float)) and math.isfinite(float(value))
        ]
        if not finite:
            return 0.0, 0.0
        return min(finite), max(finite)
    values = series.cast(pl.Float64)
    if values.len() > 0 and values.null_count() == 0 and values.is_finite().all():
        # Fast path: no null/NaN/inf, so min/max need no filtered copy.
        return (cast(float, values.min()), cast(float, values.max()))
    values = values.filter(values.is_finite())
    if values.len() == 0:
        return 0.0, 0.0
    return (
        cast(float, values.min()),
        cast(float, values.max()),
    )


def _replacements(
    series: pl.Series,
    mode: str,
    seed: int,
    positive: bool,
    column: str,
    count: int,
    *,
    integer: bool = False,
) -> list[Any]:
    def constant(value: float) -> list[Any]:
        return [round(value) if integer else value] * count

    low, high = _bounds(series)
    if mode == "zero":
        return constant(max(1.0, low) if positive else 0.0)
    if mode == "extreme":
        return constant(max(abs(low), abs(high), 1.0) * 10.0)
    if mode != "random":
        raise ValueError(f"unknown perturbation mode: {mode}")
    minimum = max(low, 1e-6) if positive else low
    if high <= minimum:
        return constant(max(minimum, 1.0) if positive else 0.0)
    generator = random.Random(f"{seed}:{column}")
    if integer:
        return [round(generator.uniform(minimum, high)) for _ in range(count)]
    return [generator.uniform(minimum, high) for _ in range(count)]


def _perturb_at_positions(
    frame: pl.DataFrame,
    positions: pl.Series,
    mode: str,
    seed: int,
    *,
    available_col: str,
    positive_columns: Iterable[str],
) -> pl.DataFrame:
    """Perturb exactly ``positions``; callers reuse one index Series per cutoff."""
    if positions.len() == 0:
        return frame.clone()
    positive = set(positive_columns)
    result = frame
    changed = False
    for column in frame.columns:
        dtype = frame[column].dtype
        if column == available_col or dtype not in NUMERIC_DTYPES:
            continue
        replacements = _replacements(
            frame[column],
            mode,
            seed,
            column in positive,
            column,
            positions.len(),
            integer=dtype in INTEGER_DTYPES,
        )
        scattered = frame[column].scatter(positions, pl.Series(column, replacements, dtype=dtype))
        result = result.with_columns(scattered.alias(column))
        changed = True
    return result if changed else frame.clone()


def perturb_frame(
    frame: pl.DataFrame,
    cutoff: Any,
    mode: str,
    seed: int = 0,
    *,
    available_col: str = "available_at",
    positive_columns: Iterable[str] = (),
) -> pl.DataFrame:
    """Perturb numeric future rows; identity and categorical columns stay intact."""
    positions = _future_positions(frame, cutoff, available_col)
    if positions.len() == 0:
        return frame.clone()
    return _perturb_at_positions(
        frame,
        positions,
        mode,
        seed,
        available_col=available_col,
        positive_columns=positive_columns,
    )


def _before_cutoff(frame: pl.DataFrame, date_col: str, cutoff: Any) -> pl.DataFrame:
    if date_col not in frame.columns:
        raise ValueError(f"pipeline output missing date column: {date_col}")
    series, limit = _aligned_cutoff(frame[date_col], cutoff)
    return frame.filter(series.le(limit))


def _first_difference(
    expected: pl.DataFrame, actual: pl.DataFrame, date_col: str
) -> dict[str, Any]:
    primitive = all(not dtype.is_nested() for dtype in expected.schema.values())
    # The historical to_dicts path converts datetimes to Python microseconds;
    # keep that contract for nanosecond columns instead of reporting a
    # sub-microsecond difference the old evidence could not see.
    no_sub_microsecond = all(
        not (isinstance(dtype, pl.Datetime) and dtype.time_unit == "ns")
        for dtype in expected.schema.values()
    )
    if expected.schema == actual.schema and primitive and no_sub_microsecond:
        try:
            return _first_difference_frame(expected, actual, date_col)
        except (pl.exceptions.PolarsError, TypeError):
            pass
    expected_rows = expected.to_dicts()
    actual_rows = actual.to_dicts()
    for index, (left, right) in enumerate(zip(expected_rows, actual_rows, strict=False)):
        if left != right:
            columns = sorted(
                key for key in set(left) | set(right) if left.get(key) != right.get(key)
            )
            column = columns[0] if columns else ""
            return {
                "row": index,
                "time": str(left.get(date_col, "")),
                "asset": str(left.get("asset", "")),
                "column": column,
                "expected": left.get(column),
                "actual": right.get(column),
                "kind": "future_dependency",
            }
    if expected.height != actual.height:
        return {
            "row": min(expected.height, actual.height),
            "time": "",
            "asset": "",
            "column": "",
            "expected": expected.height,
            "actual": actual.height,
            "kind": "row_count_mismatch",
        }
    return {}


def _first_difference_frame(
    expected: pl.DataFrame, actual: pl.DataFrame, date_col: str
) -> dict[str, Any]:
    """Vectorized first-difference scan for equal primitive schemas."""
    limit = min(expected.height, actual.height)
    first: tuple[int, str] | None = None
    for column in sorted(expected.columns):
        left = expected[column].head(limit)
        right = actual[column].head(limit)
        different = (left != right) | (left.is_null() != right.is_null())
        if left.dtype in (pl.Float32, pl.Float64):
            # Python compares NaN as unequal even against itself.
            different = different | (left.is_nan() & right.is_nan())
        hits = different.fill_null(False).arg_true()
        if hits.len() == 0:
            continue
        index = int(hits[0])
        if first is None or index < first[0]:
            first = (index, column)
    if first is not None:
        index, column = first
        left_row = expected.row(index, named=True) if index < expected.height else {}
        right_row = actual.row(index, named=True) if index < actual.height else {}
        return {
            "row": index,
            "time": str(left_row.get(date_col, "")),
            "asset": str(left_row.get("asset", "")),
            "column": column,
            "expected": left_row.get(column),
            "actual": right_row.get(column),
            "kind": "future_dependency",
        }
    if expected.height != actual.height:
        return {
            "row": limit,
            "time": "",
            "asset": "",
            "column": "",
            "expected": expected.height,
            "actual": actual.height,
            "kind": "row_count_mismatch",
        }
    return {}


def _numeric_columns(frame: pl.DataFrame, available_col: str) -> list[str]:
    return [
        column
        for column in frame.columns
        if column != available_col and frame[column].dtype in NUMERIC_DTYPES
    ]


def _changed_cells(
    original: pl.DataFrame,
    perturbed: pl.DataFrame,
    indices: pl.Series,
    columns: list[str],
) -> int:
    changed = 0
    for column in columns:
        before = original[column][indices]
        after = perturbed[column][indices]
        different = (before != after) | (before.is_null() != after.is_null())
        changed += int(different.fill_null(False).sum())
    return changed


def effective_values(frame: pl.DataFrame) -> int:
    """Count finite numeric values in pipeline output outside identity columns."""
    total = 0
    for column in frame.columns:
        if column in _KEY_COLUMNS or frame[column].dtype not in NUMERIC_DTYPES:
            continue
        total += int(frame[column].is_finite().sum())
    return total


@dataclass(frozen=True)
class _RunOptions:
    pipeline: FramePipeline
    baseline: pl.DataFrame
    cutoff: Any
    expected_digest: str
    date_col: str
    available_col: str
    positive_columns: tuple[str, ...]


def _output_result(
    perturbed: pl.DataFrame,
    options: _RunOptions,
) -> tuple[pl.DataFrame, str]:
    output = _before_cutoff(options.pipeline(perturbed), options.date_col, options.cutoff)
    return output, frame_digest(output)


def _run_perturbation(
    frame: pl.DataFrame,
    mode: str,
    seed: int,
    options: _RunOptions,
) -> PerturbationResult:
    positions = _future_positions(frame, options.cutoff, options.available_col)
    compared_rows = options.baseline.height
    evidence = effective_values(options.baseline)
    if positions.len() == 0:
        return PerturbationResult(
            mode=mode,
            seed=seed,
            passed=False,
            message="no future rows to perturb at this cutoff",
            expected_digest=options.expected_digest,
            actual_digest=options.expected_digest,
            perturbed_rows=0,
            compared_rows=compared_rows,
            effective_values=evidence,
        )
    perturbed = _perturb_at_positions(
        frame,
        positions,
        mode,
        seed,
        available_col=options.available_col,
        positive_columns=options.positive_columns,
    )
    changed = _changed_cells(
        frame,
        perturbed,
        positions,
        _numeric_columns(frame, options.available_col),
    )
    if not changed:
        return PerturbationResult(
            mode=mode,
            seed=seed,
            passed=False,
            message="perturbation did not change any input value",
            expected_digest=options.expected_digest,
            actual_digest=options.expected_digest,
            perturbed_rows=positions.len(),
            changed_cells=0,
            compared_rows=compared_rows,
            effective_values=evidence,
        )
    output, actual_digest = _output_result(perturbed, options)
    passed = actual_digest == options.expected_digest
    return PerturbationResult(
        mode=mode,
        seed=seed,
        passed=passed,
        message="" if passed else "future rows changed pre-cutoff output",
        expected_digest=options.expected_digest,
        actual_digest=actual_digest,
        perturbed_rows=positions.len(),
        changed_cells=changed,
        compared_rows=compared_rows,
        effective_values=evidence,
        first_difference=(
            {} if passed else _first_difference(options.baseline, output, options.date_col)
        ),
    )


def _run_prefix_truncation(
    frame: pl.DataFrame,
    options: _RunOptions,
) -> PerturbationResult:
    """Recompute with unavailable rows removed, catching non-numeric leaks.

    Numeric perturbation is useful for proving that price changes after the
    cutoff do not matter, but it leaves dates, categories, row counts and
    availability metadata intact.  A prefix run is the complementary causal
    check: the pipeline must produce the same pre-cutoff result when every row
    unavailable at the cutoff is removed entirely.
    """
    positions = _future_positions(frame, options.cutoff, options.available_col)
    compared_rows = options.baseline.height
    evidence = effective_values(options.baseline)
    if positions.len() == 0:
        return PerturbationResult(
            mode="prefix",
            seed=0,
            passed=False,
            message="no future rows to remove at this cutoff",
            expected_digest=options.expected_digest,
            actual_digest=options.expected_digest,
            compared_rows=compared_rows,
            effective_values=evidence,
        )
    future = {int(index) for index in positions.to_list()}
    keep = [index for index in range(frame.height) if index not in future]
    prefix = frame.head(0) if not keep else frame[keep]
    output, actual_digest = _output_result(prefix, options)
    # IPC digests can retain different validity-buffer layouts after deleting
    # rows even when Polars considers the frames equal.  Prefix comparison is
    # about logical values and schema, so use the frame equality contract here.
    passed = options.baseline.equals(output)
    if passed:
        actual_digest = options.expected_digest
    return PerturbationResult(
        mode="prefix",
        seed=0,
        passed=passed,
        message="" if passed else "removing future rows changed pre-cutoff output",
        expected_digest=options.expected_digest,
        actual_digest=actual_digest,
        perturbed_rows=positions.len(),
        changed_cells=positions.len(),
        compared_rows=compared_rows,
        effective_values=evidence,
        first_difference=(
            {} if passed else _first_difference(options.baseline, output, options.date_col)
        ),
    )


def assert_future_invariance(
    pipeline: FramePipeline,
    frame: pl.DataFrame,
    cutoff: Any,
    *,
    modes: tuple[str, ...] = ("random", "zero", "extreme"),
    seeds: tuple[int, ...] = (0,),
    date_col: str = "date",
    available_col: str = "available_at",
    positive_columns: Iterable[str] = (),
    include_prefix: bool = False,
) -> list[PerturbationResult]:
    baseline = _before_cutoff(pipeline(frame), date_col, cutoff)
    options = _RunOptions(
        pipeline=pipeline,
        baseline=baseline,
        cutoff=cutoff,
        expected_digest=frame_digest(baseline),
        date_col=date_col,
        available_col=available_col,
        positive_columns=tuple(positive_columns),
    )
    results = [_run_perturbation(frame, mode, seed, options) for mode in modes for seed in seeds]
    if include_prefix:
        results.append(_run_prefix_truncation(frame, options))
    return results


def cutoff_from_frame(frame: pl.DataFrame, date_col: str = "date") -> Any:
    if date_col not in frame.columns or frame.is_empty():
        raise ValueError("frame has no dates")
    return frame[date_col].max()
