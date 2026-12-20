"""L2 sample comparison with per-field tolerance and first-difference reporting."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import polars as pl

from quantide.data.datasets.schema import DatasetId

PRICE_ABS_TOLERANCE = 1e-9
VOLUME_ABS_TOLERANCE = 1e-9
AMOUNT_RELATIVE_TOLERANCE = 1e-6

#: Fields compared byte-for-byte; ``name``/``pinyin`` are display-only and
#: ``adjust`` is only checked for presence and sign (never compared across sources).
EXACT_FIELDS = frozenset(
    {
        "is_open",
        "is_early_close",
        "close_time",
        "list_date",
        "delist_date",
        "list_status",
        "exchange",
        "sec_type",
        "effective_date",
        "valid_from",
        "valid_to",
        "ann_date",
        "status",
        "price_status",
        "turnover_status",
        "reason",
        "change_reason",
        "successor",
        "limit_type",
        "source",
        "factor_type",
        "anchor_date",
    }
)
PRICE_FIELDS = frozenset(
    {"open", "high", "low", "close", "up_limit", "down_limit", "turnover_rate"}
)
VOLUME_FIELDS = frozenset({"volume"})
AMOUNT_FIELDS = frozenset({"amount"})
SIGN_ONLY_FIELDS = frozenset({"adjust"})
IGNORED_FIELDS = frozenset({"name", "pinyin", "case", "layer", "collected_at", "mapping_version"})

_HINTS: dict[str, str] = {
    "up_limit": "涨跌停价疑似被推算或舍入，必须使用供应商权威值",
    "down_limit": "涨跌停价疑似被推算或舍入，必须使用供应商权威值",
    "is_st": "疑似用当前名称或当前快照回填历史 ST 状态",
}

_VOLUME_UNIT_HINT = "成交量疑似单位不是手（股→手应除以 100）"
_VOLUME_MINOR_HINT = "成交量存在轻微跨源取整差异（非单位错误）"
_VOLUME_MISMATCH_HINT = "成交量与基准样本不一致"
_AMOUNT_UNIT_HINT = "成交额疑似单位不是千元（元→千元应除以 1000）"
_AMOUNT_MINOR_HINT = "成交额存在轻微跨源取整差异（非单位错误）"
_AMOUNT_MISMATCH_HINT = "成交额与基准样本不一致"


@dataclass(frozen=True)
class Difference:
    """One mismatching cell, ordered by dataset/date/asset/field."""

    dataset: DatasetId
    asset: str
    date: str
    field: str
    expected: Any
    got: Any
    case: str | None = None
    hint: str | None = None

    def sort_key(self) -> tuple[str, str, str]:
        return (self.date, self.asset, self.field)

    def as_dict(self) -> dict[str, Any]:
        return {
            "dataset": self.dataset,
            "asset": self.asset,
            "date": self.date,
            "field": self.field,
            "expected": self.expected,
            "got": self.got,
            "case": self.case,
            "hint": self.hint,
        }


def _positive_pair(expected: Any, got: Any) -> tuple[float, float] | None:
    """Return the two values only when both are finite and strictly positive."""
    if isinstance(expected, bool) or isinstance(got, bool):
        return None
    left, right = _to_float(expected), _to_float(got)
    if left is None or right is None:
        return None
    if not (math.isfinite(left) and math.isfinite(right)) or left <= 0 or right <= 0:
        return None
    return left, right


def _relative_error(left: float, right: float) -> float:
    return abs(left - right) / max(abs(left), abs(right), 1e-12)


def _volume_hint(expected: Any, got: Any) -> str:
    pair = _positive_pair(expected, got)
    if pair is None:
        return _VOLUME_MISMATCH_HINT
    left, right = pair
    ratio = right / left
    if ratio >= 10 or ratio <= 0.1:
        return _VOLUME_UNIT_HINT
    if abs(right - left) <= 0.05 or _relative_error(left, right) <= 1e-3:
        return _VOLUME_MINOR_HINT
    return _VOLUME_MISMATCH_HINT


def _amount_hint(expected: Any, got: Any) -> str:
    pair = _positive_pair(expected, got)
    if pair is None:
        return _AMOUNT_MISMATCH_HINT
    left, right = pair
    ratio = right / left
    if ratio >= 5 or ratio <= 0.2:
        return _AMOUNT_UNIT_HINT
    if _relative_error(left, right) <= 1e-3:
        return _AMOUNT_MINOR_HINT
    return _AMOUNT_MISMATCH_HINT


def _hint(field: str, expected: Any, got: Any) -> str | None:
    if field in VOLUME_FIELDS:
        return _volume_hint(expected, got)
    if field in AMOUNT_FIELDS:
        return _amount_hint(expected, got)
    base = _HINTS.get(field)
    if base:
        return base
    if isinstance(expected, float) and isinstance(got, float):
        if expected and abs(got - expected) <= 0.1:
            return "数值接近但不相等，疑似被舍入"
    return None


def _to_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _numeric_pair(expected: Any, got: Any) -> tuple[float, float] | None:
    left, right = _to_float(expected), _to_float(got)
    if left is None or right is None:
        return None
    return left, right


def _within_numeric(field: str, expected: Any, got: Any) -> bool:
    pair = _numeric_pair(expected, got)
    if pair is None:
        return bool(expected == got)
    left, right = pair
    if field in SIGN_ONLY_FIELDS:
        return (left > 0) == (right > 0)
    if field in AMOUNT_FIELDS:
        scale = max(abs(left), abs(right), 1.0)
        return abs(left - right) <= AMOUNT_RELATIVE_TOLERANCE * scale
    tolerance = PRICE_ABS_TOLERANCE if field in PRICE_FIELDS else VOLUME_ABS_TOLERANCE
    return abs(left - right) <= tolerance


def _within(field: str, expected: Any, got: Any) -> bool:
    # A sparse sample may not carry an oracle for every field/row (for example
    # the historical layer has no limit-price rows).  A missing expectation is
    # "not checked"; a missing provider value where the sample does have one is
    # still a difference.
    if expected is None:
        return True
    if got is None:
        return False
    numeric = field in SIGN_ONLY_FIELDS or field in PRICE_FIELDS
    numeric = numeric or field in VOLUME_FIELDS or field in AMOUNT_FIELDS
    if numeric:
        return _within_numeric(field, expected, got)
    return bool(expected == got)


def _time_key(column: str, value: Any) -> str:
    if isinstance(value, str):
        return value
    if hasattr(value, "isoformat"):
        return str(value.isoformat())
    return f"{column}={value}"


def _index_by_key(
    frame: pl.DataFrame, key_columns: list[str]
) -> dict[tuple[Any, ...], dict[str, Any]]:
    rows: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in frame.iter_rows(named=True):
        rows[tuple(row[column] for column in key_columns)] = row
    return rows


def compare_frames(
    dataset: DatasetId,
    expected: pl.DataFrame,
    got: pl.DataFrame,
    key_columns: list[str],
) -> list[Difference]:
    """Compare every shared key and shared field, returning sorted differences."""
    if expected.is_empty() or got.is_empty():
        return []
    expected_rows = _index_by_key(expected, key_columns)
    got_rows = _index_by_key(got, key_columns)
    shared_keys = sorted(set(expected_rows) & set(got_rows), key=lambda key: str(key))
    fields = [
        name
        for name in expected.columns
        if name in got.columns and name not in key_columns and name not in IGNORED_FIELDS
    ]
    differences: list[Difference] = []
    for key in shared_keys:
        left, right = expected_rows[key], got_rows[key]
        for field in fields:
            if _within(field, left.get(field), right.get(field)):
                continue
            differences.append(
                Difference(
                    dataset=dataset,
                    asset=str(left.get("asset", "")),
                    date=_time_key("date", left.get("date")),
                    field=field,
                    expected=left.get(field),
                    got=right.get(field),
                    case=str(left.get("case")) if left.get("case") else None,
                    hint=_hint(field, left.get(field), right.get(field)),
                )
            )
    differences.sort(key=Difference.sort_key)
    return differences


def missing_keys(
    expected: pl.DataFrame,
    got: pl.DataFrame,
    key_columns: list[str],
) -> list[tuple[Any, ...]]:
    """Return sample keys the provider did not return (coverage gaps, not mismatches)."""
    if expected.is_empty():
        return []
    left = set(_index_by_key(expected, key_columns))
    right = set(_index_by_key(got, key_columns))
    return sorted(left - right, key=str)
