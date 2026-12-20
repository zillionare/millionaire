"""L1 contract validation: columns, dtypes, keys and missing-value semantics.

The validator never mutates the frame. It returns a list of human-readable
violations so the wind tunnel can report the first one with a hint.
"""

from __future__ import annotations

from dataclasses import dataclass

import polars as pl

from quantide.data.datasets.errors import SchemaMismatchError
from quantide.data.datasets.schema import (
    STATUS_OK,
    STATUS_SUSPENDED,
    STATUS_VALUES,
    DatasetId,
    DatasetSchema,
    schema_for,
)


@dataclass(frozen=True)
class Violation:
    """One contract violation with an optional repair hint."""

    field: str
    message: str
    hint: str = ""


def _dtype_matches(actual: pl.DataType, expected: pl.DataType | type[pl.DataType]) -> bool:
    # An all-null column is legitimate for "everything unknown" (e.g. a
    # suspended bar). Polars reports it as the ``Null`` dtype; accept it and let
    # the status/consistency checks decide whether the nulls are legal.
    if actual == pl.Null:
        return True
    if expected is pl.Date:
        return actual == pl.Date
    if expected is pl.Datetime:
        return isinstance(actual, pl.Datetime)
    if isinstance(expected, pl.Datetime):
        return isinstance(actual, pl.Datetime)
    return actual == expected


def _check_columns(frame: pl.DataFrame, schema: DatasetSchema) -> list[Violation]:
    violations: list[Violation] = []
    actual = frame.collect_schema() if isinstance(frame, pl.LazyFrame) else frame.schema
    for name, expected in schema.columns.items():
        if name not in actual:
            if name in schema.optional_columns:
                continue
            violations.append(Violation(name, f"缺少标准列 {name}"))
            continue
        if not _dtype_matches(actual[name], expected):
            violations.append(
                Violation(name, f"列 {name} 的 dtype 为 {actual[name]}，期望 {expected}")
            )
    return violations


def _check_primary_key(frame: pl.DataFrame, schema: DatasetSchema) -> list[Violation]:
    key = [name for name in schema.primary_key if name in frame.columns]
    if len(key) != len(schema.primary_key):
        return []
    if frame.select(key).is_duplicated().any():
        return [Violation(",".join(key), f"主键 {schema.primary_key} 存在重复行")]
    return []


def _check_status_values(frame: pl.DataFrame, schema: DatasetSchema) -> list[Violation]:
    status_column = schema.status_column
    if status_column is None or status_column not in frame.columns:
        return []
    observed = set(frame[status_column].drop_nulls().unique().to_list())
    illegal = observed - STATUS_VALUES
    if illegal:
        return [
            Violation(
                status_column,
                f"{status_column} 出现非法取值 {sorted(illegal)}",
                hint="允许值仅 ok/suspended/no_permission/unpublished/not_applicable",
            )
        ]
    null_status = frame[status_column].null_count()
    if null_status:
        return [Violation(status_column, f"{status_column} 有 {null_status} 行为空")]
    return []


def _suspended_ok(frame: pl.DataFrame, schema: DatasetSchema) -> list[Violation]:
    """Suspended rows keep the bar but must not carry partial OHLC."""
    status_column = schema.status_column
    if status_column is None or status_column not in frame.columns:
        return []
    if schema.dataset not in {"bars:1d", "bars:30m"}:
        return []
    ohlc = [name for name in ("open", "high", "low", "close") if name in frame.columns]
    suspended = frame.filter(pl.col(status_column) == STATUS_SUSPENDED)
    if suspended.is_empty():
        return []
    filled = suspended.select(pl.sum_horizontal(pl.col(name).is_not_null() for name in ohlc))
    counts = filled.to_series().to_list()
    bad = [count for count in counts if count not in (0, len(ohlc))]
    if bad:
        return [
            Violation(
                status_column,
                "停牌行的 OHLC 必须全为空或全非空",
                hint="停牌行保留行，但不要把部分 OHLC 写成 0",
            )
        ]
    return []


def _partial_ohlc(frame: pl.DataFrame, schema: DatasetSchema) -> list[Violation]:
    """Require all OHLC values or none on a bar (a suspended/no-trade row).

    The minimum dataset no longer carries a ``price_status`` column, so partial
    OHLC cannot be explained by a status value and is always corrupt.
    """
    if schema.dataset not in {"bars:1d", "bars:30m"}:
        return []
    ohlc = [name for name in ("open", "high", "low", "close") if name in frame.columns]
    if len(ohlc) != 4 or frame.is_empty():
        return []
    nulls = frame.select(pl.sum_horizontal(pl.col(name).is_null() for name in ohlc)).to_series()
    bad = frame.filter((nulls > 0) & (nulls < len(ohlc)))
    if bad.is_empty():
        return []
    return [
        Violation(
            ",".join(ohlc),
            "OHLC 必须全部有值或全部为空（停牌行）",
            hint="禁止写入部分为空的 bar",
        )
    ]


def _status_value_consistency(frame: pl.DataFrame, schema: DatasetSchema) -> list[Violation]:
    """`ok` requires values; every other status requires NULL."""
    status_column = schema.status_column
    if status_column is None or status_column not in frame.columns:
        return []
    values = [name for name in schema.value_columns if name in frame.columns]
    if not values:
        return []
    violations: list[Violation] = []
    ok_rows = frame.filter(pl.col(status_column) == STATUS_OK)
    if not ok_rows.is_empty():
        nulls = ok_rows.select(pl.sum_horizontal(pl.col(name).is_null() for name in values))
        if any(count for count in nulls.to_series().to_list()):
            violations.append(
                Violation(
                    status_column,
                    "status=ok 的行存在空数值列",
                    hint="未知值必须标成非 ok 状态",
                )
            )
    unknown_rows = frame.filter(
        pl.col(status_column).is_in(sorted(STATUS_VALUES - {STATUS_OK, STATUS_SUSPENDED}))
    )
    if not unknown_rows.is_empty():
        filled = unknown_rows.select(
            pl.sum_horizontal(pl.col(name).is_not_null() for name in values)
        )
        if any(count for count in filled.to_series().to_list()):
            violations.append(
                Violation(
                    status_column,
                    "status 非 ok 的行仍有数值",
                    hint="未知值必须写 NULL，不能用 0/1.0/False 代替",
                )
            )
    return violations


def _numeric_domain(frame: pl.DataFrame) -> list[Violation]:
    violations: list[Violation] = []
    for name in ("open", "high", "low", "close", "up_limit", "down_limit", "adjust"):
        if name not in frame.columns:
            continue
        column = frame[name].drop_nulls()
        if column.is_empty():
            continue
        if (column <= 0).any() and name != "down_limit":
            violations.append(Violation(name, f"{name} 存在非正值", hint="价格/因子必须为正"))
    for name in ("volume", "amount"):
        if name in frame.columns:
            column = frame[name].drop_nulls()
            if not column.is_empty() and (column < 0).any():
                violations.append(Violation(name, f"{name} 存在负值"))
    return violations


def validate_frame(dataset: DatasetId, frame: pl.DataFrame) -> list[Violation]:
    """Return every L1 contract violation; an empty list means contract-valid."""
    schema = schema_for(dataset)
    if not isinstance(frame, pl.DataFrame):
        raise SchemaMismatchError(f"{dataset} 读取结果不是 polars DataFrame")
    violations = _check_columns(frame, schema)
    if violations:
        return violations
    violations.extend(_check_primary_key(frame, schema))
    violations.extend(_check_status_values(frame, schema))
    violations.extend(_suspended_ok(frame, schema))
    violations.extend(_partial_ohlc(frame, schema))
    violations.extend(_status_value_consistency(frame, schema))
    violations.extend(_numeric_domain(frame))
    return violations
