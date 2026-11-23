"""L2 sample comparison with per-field tolerance and first-difference reporting."""

from __future__ import annotations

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
    "volume": "成交量疑似单位不是手（股→手应除以 100）",
    "amount": "成交额疑似单位不是千元（元→千元应除以 1000）",
    "up_limit": "涨跌停价疑似被推算或舍入，必须使用供应商权威值",
    "down_limit": "涨跌停价疑似被推算或舍入，必须使用供应商权威值",
    "is_st": "疑似用当前名称或当前快照回填历史 ST 状态",
}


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


def _hint(field: str, expected: Any, got: Any) -> str | None:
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
    if expected is None or got is None:
        return expected is None and got is None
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
