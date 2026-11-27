"""Cross-interval consistency checks between 30-minute bars and daily bars (D-42)."""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import polars as pl

from quantide.config.paths import get_app_config_dir
from quantide.core.atomic_files import write_json
from quantide.data.datasets.coverage import LOCAL_PATHS, resolve_data_home
from quantide.data.datasets.schema import normalize_market

HALF_TICK_TOLERANCE = 0.005
INCLUSION_EPSILON = 1e-9
VOLUME_AMOUNT_REL_TOLERANCE = 0.02
CONSISTENCY_REPORT_FILENAME = "consistency_report.json"

PRICE_LABEL_HINT = (
    "首根 open / 末根 close 超出 0.5 最小价位（0.005）容差，影响 30m 标签（AC-5305/5307）"
)
CONSISTENCY_RULES: tuple[str, ...] = (
    "首根 30m open 与日线 open、末根 30m close 与日线 close 相等（容差 <= 0.005）；"
    "否则影响 30m 标签（AC-5305/5307）",
    "最高/最低仅要求包含关系：max(high_30m) <= high_1d 且 min(low_30m) >= low_1d",
    "成交量/成交额 30m 求和与日线相对误差 <= 2%；约 100 倍或 1/100 偏差提示疑似股/手单位差异",
    "一边停牌（无正常成交 bar 或 price_status=suspended/volume<=0）、另一边有成交记差异",
    "整项判定为警告级（WARN），仅作风险提醒，绝不阻断风洞、回测或策略运行",
)
_NON_TRADING_STATUSES = frozenset({"no_permission", "unpublished", "not_applicable"})
_MISMATCH_FIELDS = ("open", "close", "high", "low", "volume", "amount", "suspension")


@dataclass(frozen=True)
class ConsistencyDifference:
    """One asset-date-field discrepancy detected between 30m and daily bars."""

    asset: str
    date: str
    field: str
    expected: Any
    got: Any
    hint: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "asset": self.asset,
            "date": self.date,
            "field": self.field,
            "expected": self.expected,
            "got": self.got,
            "hint": self.hint,
        }


@dataclass(frozen=True)
class ConsistencyReport:
    """Structured summary of D-42 30m-vs-1d consistency checks."""

    status: Literal["OK", "WARN"]
    comparable_days: int
    distinct_dates: int
    field_mismatch_days: dict[str, int]
    first_differences: tuple[ConsistencyDifference, ...]
    total_differences: int
    rule_summary: str
    rules: tuple[str, ...] = CONSISTENCY_RULES
    source: str = "local"
    checked_at: str = ""

    @property
    def has_differences(self) -> bool:
        return self.total_differences > 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "comparable_days": self.comparable_days,
            "distinct_dates": self.distinct_dates,
            "field_mismatch_days": dict(self.field_mismatch_days),
            "first_differences": [item.as_dict() for item in self.first_differences],
            "total_differences": self.total_differences,
            "rule_summary": self.rule_summary,
            "rules": list(self.rules),
            "source": self.source,
            "checked_at": self.checked_at,
        }


def _finite_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _coerce_day_column(frame: pl.DataFrame) -> pl.DataFrame:
    if frame.is_empty() or "date" not in frame.columns or "asset" not in frame.columns:
        return frame
    dtype = frame.schema["date"]
    if dtype == pl.Date:
        return frame.with_columns(pl.col("date").alias("_day"))
    if isinstance(dtype, pl.Datetime):
        expr = (
            pl.col("date").dt.convert_time_zone("Asia/Shanghai").dt.date()
            if dtype.time_zone is not None
            else pl.col("date").dt.date()
        )
        return frame.with_columns(expr.alias("_day"))
    return frame.with_columns(
        pl.col("date").cast(pl.Utf8).str.slice(0, 10).str.to_date(strict=False).alias("_day")
    )


def _is_row_traded(row: dict[str, Any]) -> tuple[bool, bool]:
    """Return (is_excluded, is_suspended) for a single bar row."""
    status = str(row.get("price_status") or "").strip().lower()
    if status in _NON_TRADING_STATUSES:
        return True, False
    if status == "suspended":
        return False, True
    prices = [_finite_float(row.get(k)) for k in ("open", "high", "low", "close")]
    vol = _finite_float(row.get("volume"))
    if any(p is None or p <= 0 for p in prices) or vol is None or vol <= 0:
        return False, True
    return False, False


def _summarize_daily(daily: pl.DataFrame) -> dict[tuple[str, dt.date], dict[str, Any]]:
    frame = _coerce_day_column(daily)
    if frame.is_empty() or "_day" not in frame.columns:
        return {}
    summary: dict[tuple[str, dt.date], dict[str, Any]] = {}
    for row in frame.filter(pl.col("_day").is_not_null()).to_dicts():
        day = row["_day"]
        asset = str(row.get("asset") or "").strip()
        if not asset or not isinstance(day, dt.date):
            continue
        excluded, suspended = _is_row_traded(row)
        if excluded:
            continue
        summary[(asset, day)] = {
            "suspended": suspended,
            "open": _finite_float(row.get("open")),
            "high": _finite_float(row.get("high")),
            "low": _finite_float(row.get("low")),
            "close": _finite_float(row.get("close")),
            "volume": _finite_float(row.get("volume")),
            "amount": _finite_float(row.get("amount")),
        }
    return summary


def _aggregate_day_minute30(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    states = [(_is_row_traded(r), r) for r in rows]
    if all(excl for (excl, _), _ in states):
        return None
    active = [r for (excl, susp), r in states if not excl and not susp]
    if not active:
        return {"suspended": True}
    vols = [v for r in rows if (v := _finite_float(r.get("volume"))) is not None and v >= 0]
    amts = [a for r in rows if (a := _finite_float(r.get("amount"))) is not None and a >= 0]
    highs = [h for r in active if (h := _finite_float(r.get("high"))) is not None]
    lows = [low for r in active if (low := _finite_float(r.get("low"))) is not None]
    return {
        "suspended": False,
        "open": _finite_float(active[0].get("open")),
        "close": _finite_float(active[-1].get("close")),
        "high": max(highs) if highs else None,
        "low": min(lows) if lows else None,
        "volume": sum(vols) if vols else None,
        "amount": sum(amts) if amts else None,
    }


def _summarize_minute30(minute: pl.DataFrame) -> dict[tuple[str, dt.date], dict[str, Any]]:
    frame = _coerce_day_column(minute)
    if frame.is_empty() or "_day" not in frame.columns:
        return {}
    grouped: dict[tuple[str, dt.date], list[dict[str, Any]]] = {}
    for row in frame.filter(pl.col("_day").is_not_null()).sort(["asset", "date"]).to_dicts():
        day = row["_day"]
        asset = str(row.get("asset") or "").strip()
        if asset and isinstance(day, dt.date):
            grouped.setdefault((asset, day), []).append(row)
    summary: dict[tuple[str, dt.date], dict[str, Any]] = {}
    for key, rows in grouped.items():
        aggregated = _aggregate_day_minute30(rows)
        if aggregated is not None:
            summary[key] = aggregated
    return summary


def _diff(
    asset: str, day_iso: str, field: str, expected: Any, got: Any, hint: str
) -> ConsistencyDifference:
    return ConsistencyDifference(
        asset=asset, date=day_iso, field=field, expected=expected, got=got, hint=hint
    )


def _check_price_bounds(
    asset: str, day_iso: str, d_row: dict[str, Any], m_row: dict[str, Any]
) -> list[ConsistencyDifference]:
    diffs: list[ConsistencyDifference] = []
    for field in ("open", "close"):
        d_val, m_val = d_row.get(field), m_row.get(field)
        if d_val is not None and m_val is not None:
            if abs(m_val - d_val) > HALF_TICK_TOLERANCE + INCLUSION_EPSILON:
                diffs.append(
                    _diff(asset, day_iso, field, round(d_val, 6), round(m_val, 6), PRICE_LABEL_HINT)
                )
    d_high, m_high = d_row.get("high"), m_row.get("high")
    if d_high is not None and m_high is not None and m_high > d_high + INCLUSION_EPSILON:
        diffs.append(
            _diff(
                asset,
                day_iso,
                "high",
                round(d_high, 6),
                round(m_high, 6),
                f"30m 最高价 {m_high:.4f} 超出日线最高价 {d_high:.4f}",
            )
        )
    d_low, m_low = d_row.get("low"), m_row.get("low")
    if d_low is not None and m_low is not None and m_low < d_low - INCLUSION_EPSILON:
        diffs.append(
            _diff(
                asset,
                day_iso,
                "low",
                round(d_low, 6),
                round(m_low, 6),
                f"30m 最低价 {m_low:.4f} 低于日线最低价 {d_low:.4f}",
            )
        )
    return diffs


def _volume_amount_hint(field: str, expected: float, got: float, rel_err: float) -> str:
    label = "成交量" if field == "volume" else "成交额"
    if expected > 0 and got > 0:
        ratio = got / expected
        if 50.0 <= ratio <= 200.0 or 0.005 <= ratio <= 0.02:
            if field == "volume":
                return (
                    f"疑似股/手单位差异：30m {label}汇总与日线相差约 {ratio:.1f} 倍"
                    "（约定：成交量单位为手 = 股/100）"
                )
            return f"疑似单位量级差异：30m {label}汇总与日线相差约 {ratio:.1f} 倍"
    return f"30m {label}汇总与日线相对误差 {rel_err:.2%} 超过 2% 容差"


def _check_flow_totals(
    asset: str, day_iso: str, d_row: dict[str, Any], m_row: dict[str, Any]
) -> list[ConsistencyDifference]:
    diffs: list[ConsistencyDifference] = []
    for field in ("volume", "amount"):
        d_val, m_val = d_row.get(field), m_row.get(field)
        if d_val is None or m_val is None:
            continue
        if d_val <= 0:
            if m_val > INCLUSION_EPSILON:
                diffs.append(
                    _diff(
                        asset,
                        day_iso,
                        field,
                        round(d_val, 6),
                        round(m_val, 6),
                        f"日线 {field} 为 0 但 30m 汇总为 {m_val:.4f}",
                    )
                )
            continue
        rel_err = abs(m_val - d_val) / d_val
        if rel_err > VOLUME_AMOUNT_REL_TOLERANCE + INCLUSION_EPSILON:
            diffs.append(
                _diff(
                    asset,
                    day_iso,
                    field,
                    round(d_val, 6),
                    round(m_val, 6),
                    _volume_amount_hint(field, d_val, m_val, rel_err),
                )
            )
    return diffs


def _compare_pair(
    asset: str, day: dt.date, d_row: dict[str, Any], m_row: dict[str, Any]
) -> list[ConsistencyDifference]:
    day_iso = day.isoformat()
    d_susp = bool(d_row.get("suspended"))
    m_susp = bool(m_row.get("suspended"))
    if d_susp != m_susp:
        expected = "suspended" if d_susp else "traded"
        got = "suspended" if m_susp else "traded"
        hint = "一边停牌（无正常成交 bar）而另一边有正常成交，请核实跨源停牌口径"
        return [_diff(asset, day_iso, "suspension", expected, got, hint)]
    if d_susp and m_susp:
        return []
    return _check_price_bounds(asset, day_iso, d_row, m_row) + _check_flow_totals(
        asset, day_iso, d_row, m_row
    )


def _build_rule_summary(comparable: int, distinct_dates: int, diff_count: int) -> str:
    tail = "无差异（OK）" if diff_count == 0 else f"发现 {diff_count} 处差异（WARN，仅提醒不阻断）"
    return f"可比样本日 {comparable} 对（{distinct_dates} 个交易日）；{tail}"


def check_minute_daily_consistency(
    daily: pl.DataFrame,
    minute: pl.DataFrame,
    *,
    source: str = "local",
    limit: int = 20,
) -> ConsistencyReport:
    """Compare aligned 30m bars against daily bars using D-42 tolerances."""
    d_map = _summarize_daily(daily)
    m_map = _summarize_minute30(minute)
    keys = sorted(set(d_map) & set(m_map), key=lambda item: (item[1], item[0]))
    counts: dict[str, int] = {field: 0 for field in _MISMATCH_FIELDS}
    all_diffs: list[ConsistencyDifference] = []
    for asset, day in keys:
        for item in _compare_pair(asset, day, d_map[(asset, day)], m_map[(asset, day)]):
            counts[item.field] += 1
            all_diffs.append(item)
    all_diffs.sort(key=lambda item: (item.date, item.asset, item.field))
    status: Literal["OK", "WARN"] = "WARN" if all_diffs else "OK"
    distinct_dates = len({day for _, day in keys})
    return ConsistencyReport(
        status=status,
        comparable_days=len(keys),
        distinct_dates=distinct_dates,
        field_mismatch_days=counts,
        first_differences=tuple(all_diffs[: max(1, limit)]),
        total_differences=len(all_diffs),
        rule_summary=_build_rule_summary(len(keys), distinct_dates, len(all_diffs)),
        source=source,
        checked_at=dt.datetime.now(dt.UTC).isoformat(),
    )


def _read_parquet_dir(root: Path) -> pl.DataFrame:
    if not root.exists():
        return pl.DataFrame()
    files = sorted(root.rglob("*.parquet")) if root.is_dir() else [root]
    frames: list[pl.DataFrame] = []
    for path in files:
        try:
            frame = pl.read_parquet(path)
        except Exception:
            continue
        if not frame.is_empty():
            frames.append(frame)
    return pl.concat(frames, how="diagonal_relaxed") if frames else pl.DataFrame()


def _filter_frame(
    frame: pl.DataFrame,
    *,
    start: dt.date | None = None,
    end: dt.date | None = None,
    markets: tuple[str, ...] = (),
) -> pl.DataFrame:
    if frame.is_empty():
        return frame
    dated = _coerce_day_column(frame)
    if "_day" not in dated.columns:
        return frame
    if start is not None:
        dated = dated.filter(pl.col("_day") >= start)
    if end is not None:
        dated = dated.filter(pl.col("_day") <= end)
    if markets:
        normalized = [normalize_market(m) for m in markets]
        dated = dated.filter(
            pl.col("asset").str.split(".").list.last().str.to_uppercase().is_in(normalized)
        )
    return dated.drop("_day")


def check_local_minute_daily_consistency(
    home: str | Path | None = None,
    *,
    source: str = "local",
    start: dt.date | None = None,
    end: dt.date | None = None,
    markets: tuple[str, ...] = (),
) -> ConsistencyReport | None:
    """Compare locally persisted 1d and 30m bars if both stores have rows."""
    resolved = resolve_data_home(home)
    daily = _filter_frame(
        _read_parquet_dir(resolved / LOCAL_PATHS["bars:1d"]),
        start=start,
        end=end,
        markets=markets,
    )
    minute = _filter_frame(
        _read_parquet_dir(resolved / LOCAL_PATHS["bars:30m"]),
        start=start,
        end=end,
        markets=markets,
    )
    if daily.is_empty() or minute.is_empty():
        return None
    report = check_minute_daily_consistency(daily, minute, source=source)
    return report if report.comparable_days > 0 else None


def consistency_report_path() -> Path:
    """Return the persisted D-42 report path inside the active config directory."""
    return get_app_config_dir() / CONSISTENCY_REPORT_FILENAME


def save_consistency_report(report: ConsistencyReport) -> Path:
    """Persist the latest D-42 consistency report atomically."""
    target = consistency_report_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    write_json(target, report.as_dict())
    return target


def load_consistency_report() -> dict[str, Any] | None:
    """Load the persisted D-42 consistency report, or None if missing/corrupt."""
    import json

    target = consistency_report_path()
    if not target.is_file():
        return None
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def run_and_persist_local_consistency(
    *,
    source: str,
    home: str | Path | None = None,
    start: dt.date | None = None,
    end: dt.date | None = None,
    markets: tuple[str, ...] = (),
) -> ConsistencyReport | None:
    """Evaluate local 30m-vs-1d consistency and save consistency_report.json when comparable."""
    report = check_local_minute_daily_consistency(
        home,
        source=source,
        start=start,
        end=end,
        markets=markets,
    )
    if report is not None:
        save_consistency_report(report)
    return report


__all__ = [
    "CONSISTENCY_REPORT_FILENAME",
    "CONSISTENCY_RULES",
    "ConsistencyDifference",
    "ConsistencyReport",
    "HALF_TICK_TOLERANCE",
    "PRICE_LABEL_HINT",
    "check_local_minute_daily_consistency",
    "check_minute_daily_consistency",
    "consistency_report_path",
    "load_consistency_report",
    "run_and_persist_local_consistency",
    "save_consistency_report",
]
