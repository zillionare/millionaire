"""Local benchmark resolution, series alignment and returns for backtests.

A backtest may declare a benchmark asset (index or stock/ETF) or leave it blank.
The benchmark lives beside the run metadata rather than inside strategy params,
so strategy logic stays independent of reporting choices and legacy runs without
an explicit benchmark are never fabricated as HS300.
"""

from __future__ import annotations

import datetime
import json
from dataclasses import dataclass

import polars as pl

from quantide.data.models.daily_bars import daily_bars
from quantide.data.models.stocks import stock_list
from quantide.data.sqlite import db
from quantide.service.maintenance import MAJOR_INDICES

INDEX_BENCHMARK_LABELS: dict[str, str] = {
    "000300.SH": "沪深300",
    "000001.SH": "上证综指",
    "000905.SH": "中证500",
    "399001.SZ": "深证成指",
    "399006.SZ": "创业板指",
    "000852.SH": "中证1000",
}

#: Core indices synced automatically when the active source supports index bars.
DEFAULT_BENCHMARK_INDICES: tuple[str, ...] = tuple(MAJOR_INDICES)


@dataclass(frozen=True)
class BenchmarkOption:
    """One selectable benchmark candidate backed by local data."""

    code: str
    label: str
    kind: str  # "index" | "security"
    available: bool


@dataclass(frozen=True)
class BenchmarkSeries:
    """Resolved local benchmark close series or an explicit unavailability notice."""

    code: str
    label: str
    kind: str
    frame: pl.DataFrame
    notice: str = ""


def normalize_benchmark(value: object) -> str:
    """Return a canonical uppercase benchmark code, or ``""`` for no benchmark."""
    text = str(value or "").strip().upper()
    if text in {"", "NONE", "NULL", "无"}:
        return ""
    return text


def benchmark_label(code: str) -> str:
    """Return a human-readable label for a benchmark code."""
    normalized = normalize_benchmark(code)
    if not normalized:
        return "不设基准"
    if normalized in INDEX_BENCHMARK_LABELS:
        return f"{INDEX_BENCHMARK_LABELS[normalized]} ({normalized})"
    try:
        if stock_list.size > 0 and "asset" in stock_list.data.columns:
            rows = stock_list.data.filter(pl.col("asset") == normalized)
            if not rows.is_empty():
                name = str(rows.row(0, named=True).get("name") or "").strip()
                if name:
                    return f"{name} ({normalized})"
    except Exception:
        pass
    return normalized


def _index_store_frame(
    code: str, start: datetime.date, end: datetime.date
) -> pl.DataFrame | None:
    try:
        from quantide.data import get_index_bars_store

        store = get_index_bars_store()
        raw = store.get([code], start, end)
        if isinstance(raw, pl.LazyFrame):
            raw = raw.collect()
        if isinstance(raw, pl.DataFrame) and not raw.is_empty():
            return _normalize_close_frame(raw)
    except Exception:
        return None
    return None


def _daily_bars_frame(
    code: str, start: datetime.date, end: datetime.date
) -> pl.DataFrame | None:
    try:
        raw = daily_bars.get_bars_in_range(start, end, assets=[code], adjust="hfq", eager_mode=True)
        if isinstance(raw, pl.LazyFrame):
            raw = raw.collect()
        if isinstance(raw, pl.DataFrame) and not raw.is_empty():
            return _normalize_close_frame(raw)
    except Exception:
        return None
    return None


def _normalize_close_frame(frame: pl.DataFrame) -> pl.DataFrame:
    if "date" not in frame.columns or "close" not in frame.columns:
        return pl.DataFrame()
    return (
        frame.select([pl.col("date").cast(pl.Date).alias("date"), pl.col("close").cast(pl.Float64)])
        .drop_nulls(["date", "close"])
        .filter(pl.col("close") > 0)
        .unique(subset=["date"], keep="last")
        .sort("date")
    )


def _index_has_local_data(code: str) -> bool:
    try:
        from quantide.data import get_index_bars_store

        store = get_index_bars_store()
        raw = store.get([code], None, None)
        if isinstance(raw, pl.LazyFrame):
            raw = raw.collect()
        return isinstance(raw, pl.DataFrame) and not raw.is_empty()
    except Exception:
        return False


def available_benchmark_options() -> list[BenchmarkOption]:
    """List core indices with local availability markers without triggering network IO."""
    options: list[BenchmarkOption] = []
    seen: set[str] = set()
    for code in (*DEFAULT_BENCHMARK_INDICES, "000852.SH"):
        if code in seen:
            continue
        seen.add(code)
        options.append(
            BenchmarkOption(
                code=code,
                label=benchmark_label(code),
                kind="index",
                available=_index_has_local_data(code),
            )
        )
    return options


def portfolio_benchmark(portfolio_id: str) -> str:
    """Read the benchmark persisted for one backtest run (empty when unset)."""
    try:
        from quantide.service.strategy_runtime import strategy_runtime_manager

        run = strategy_runtime_manager.get_backtest_run_or_resolve(portfolio_id)
        if run is not None and run.benchmark:
            return normalize_benchmark(run.benchmark)
    except Exception:
        pass
    try:
        portfolio = db.get_portfolio(portfolio_id)
    except Exception:
        portfolio = None
    info = getattr(portfolio, "info", "") if portfolio is not None else ""
    if not info:
        return ""
    try:
        parsed = json.loads(info)
    except (TypeError, ValueError):
        return ""
    if not isinstance(parsed, dict):
        return ""
    if "benchmark" in parsed:
        return normalize_benchmark(parsed.get("benchmark"))
    config = parsed.get("config")
    if isinstance(config, dict) and "benchmark" in config:
        return normalize_benchmark(config.get("benchmark"))
    return ""


def load_benchmark_series(
    code: str, start: datetime.date, end: datetime.date
) -> BenchmarkSeries:
    """Resolve one benchmark's local close series strictly from local stores."""
    normalized = normalize_benchmark(code)
    if not normalized:
        return BenchmarkSeries("", "不设基准", "none", pl.DataFrame())
    label = benchmark_label(normalized)
    if normalized in INDEX_BENCHMARK_LABELS:
        frame = _index_store_frame(normalized, start, end)
        if frame is not None and not frame.is_empty():
            return BenchmarkSeries(normalized, label, "index", frame)
        # Compatibility fallback for unit fixtures that place index bars in daily_bars.
        fallback = _daily_bars_frame(normalized, start, end)
        if fallback is not None and not fallback.is_empty():
            return BenchmarkSeries(normalized, label, "index", fallback)
        return BenchmarkSeries(
            normalized,
            label,
            "index",
            pl.DataFrame(),
            notice=f"基准 {label} 在 {start} 至 {end} 缺少本地指数行情，基准曲线与超额指标未计算。",
        )
    index_frame = _index_store_frame(normalized, start, end)
    if index_frame is not None and not index_frame.is_empty():
        return BenchmarkSeries(normalized, label, "index", index_frame)
    sec_frame = _daily_bars_frame(normalized, start, end)
    if sec_frame is not None and not sec_frame.is_empty():
        return BenchmarkSeries(normalized, label, "security", sec_frame)
    return BenchmarkSeries(
        normalized,
        label,
        "security",
        pl.DataFrame(),
        notice=f"基准 {label} 在 {start} 至 {end} 缺少本地日线行情，基准曲线与超额指标未计算。",
    )


def benchmark_returns_frame(
    code: str, start: datetime.date, end: datetime.date
) -> tuple[pl.DataFrame | None, str]:
    """Build daily benchmark returns on local data; never fabricate zero returns."""
    resolved = load_benchmark_series(code, start, end)
    if not resolved.code:
        return None, ""
    if resolved.frame.is_empty():
        return None, resolved.notice
    dates = resolved.frame["date"].to_list()
    if len(dates) < 2:
        return (
            None,
            f"基准 {resolved.label} 在回测区间样本不足（少于 2 个交易日），超额指标未计算。",
        )
    returns = (
        resolved.frame.select(
            pl.col("date").alias("dt"),
            (pl.col("close") / pl.col("close").shift(1) - 1.0).alias("returns"),
        )
        .drop_nulls("returns")
        .filter(pl.col("returns").is_finite())
    )
    if returns.is_empty():
        return None, f"基准 {resolved.label} 无法计算有效收益率，超额指标未计算。"
    notice = ""
    if dates[0] > start or dates[-1] < end:
        notice = (
            f"基准 {resolved.label} 本地数据仅覆盖 {dates[0]} 至 {dates[-1]}，"
            "按共同交易日计算对照指标。"
        )
    return returns, notice


def validate_benchmark_selection(
    code: str, start: datetime.date, end: datetime.date
) -> str:
    """Validate an explicit benchmark against local stores before launching a backtest."""
    normalized = normalize_benchmark(code)
    if not normalized:
        return ""
    resolved = load_benchmark_series(normalized, start, end)
    if resolved.frame.is_empty():
        raise ValueError(
            f"所选比较基准 {resolved.label} 在 {start} 至 {end} 无本地行情数据；"
            "请先同步对应数据，或改为“不设基准”。"
        )
    if resolved.frame.height < 2:
        raise ValueError(
            f"所选比较基准 {resolved.label} 在 {start} 至 {end} 仅有 1 个交易日数据，"
            "无法计算基准收益；请调整区间或改为“不设基准”。"
        )
    return normalized


__all__ = [
    "BenchmarkOption",
    "BenchmarkSeries",
    "DEFAULT_BENCHMARK_INDICES",
    "INDEX_BENCHMARK_LABELS",
    "available_benchmark_options",
    "benchmark_label",
    "benchmark_returns_frame",
    "load_benchmark_series",
    "normalize_benchmark",
    "portfolio_benchmark",
    "validate_benchmark_selection",
]
