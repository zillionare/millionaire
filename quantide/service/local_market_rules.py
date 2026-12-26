"""Shared lifecycle, suspension, and PIT index-weight validation for local snapshots."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Collection, Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

import polars as pl

from quantide.service.local_market_context import LocalMarketIncomplete, as_date

SUSPENSION_COLUMNS: tuple[str, ...] = ("date", "asset")
INDEX_WEIGHT_COLUMNS: tuple[str, ...] = ("date", "index_code", "con_code", "weight")
_ACTIVE_POSITIVE: tuple[str, ...] = ("open", "high", "low", "close", "adjust")
_OHLC: tuple[str, ...] = ("open", "high", "low", "close")


def empty_suspensions() -> pl.DataFrame:
    """Return an empty typed suspension table."""
    return pl.DataFrame(schema={"date": pl.Date, "asset": pl.Utf8})


def empty_index_weight() -> pl.DataFrame:
    """Return an empty typed index-weight table."""
    return pl.DataFrame(
        schema={
            "date": pl.Date,
            "index_code": pl.Utf8,
            "con_code": pl.Utf8,
            "weight": pl.Float64,
        }
    )


def _optional_date(value: Any) -> dt.date | None:
    if value is None or value == "":
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    try:
        return as_date(value)
    except ValueError:
        return None


def normalize_security_list(frame: pl.DataFrame | None) -> pl.DataFrame | None:
    """Normalize optional security metadata, mapping ``ipo_date`` to ``list_date``."""
    if frame is None or frame.is_empty():
        return frame
    if "list_date" not in frame.columns and "ipo_date" in frame.columns:
        return frame.with_columns(pl.col("ipo_date").alias("list_date"))
    return frame


def security_lifespans(
    security_list: pl.DataFrame | None,
) -> dict[str, tuple[dt.date | None, dt.date | None]]:
    """Extract ``{asset: (list_date, delist_date)}`` boundaries from ``security_list``."""
    normalized = normalize_security_list(security_list)
    if normalized is None or normalized.is_empty() or "asset" not in normalized.columns:
        return {}
    cols = ["asset", *[c for c in ("list_date", "delist_date") if c in normalized.columns]]
    deduped = normalized.select(cols).unique("asset", keep="last")
    lifespans: dict[str, tuple[dt.date | None, dt.date | None]] = {}
    for row in deduped.iter_rows(named=True):
        asset = str(row.get("asset") or "").strip()
        if asset:
            lifespans[asset] = (
                _optional_date(row.get("list_date")),
                _optional_date(row.get("delist_date")),
            )
    return lifespans


def gap_in_listed_window(
    gap: Any,
    lifespans: dict[str, tuple[dt.date | None, dt.date | None]],
    start: dt.date = dt.date.min,
    end: dt.date = dt.date.max,
) -> bool:
    """Use the same listed interval as coverage. Missing metadata never clears a gap."""
    listed, delisted = lifespans.get(gap.asset, (None, None))
    first = max(start, gap.start, listed or dt.date.min)
    return first <= min(end, gap.end) and (delisted is None or first < delisted)


def listed_daily_gaps(records: Iterable[Any]) -> Iterator[Any]:
    """Ignore out-of-lifetime adjustment rows without rewriting historical evidence."""
    from quantide.data.models.stocks import stock_list

    lifespans = security_lifespans(stock_list.data)
    for record in records:
        if record.dataset != "daily_bars" or not record.asset:
            continue
        if record.reason_code != "missing_adj_factor" or gap_in_listed_window(record, lifespans):
            yield record


def active_sessions_for_asset(
    asset: str,
    sessions: tuple[dt.date, ...],
    lifespans: dict[str, tuple[dt.date | None, dt.date | None]],
) -> tuple[dt.date, ...]:
    """Filter ``sessions`` to the trading days while ``asset`` is listed."""
    list_date, delist_date = lifespans.get(asset, (None, None))
    if list_date is None and delist_date is None:
        return sessions
    return tuple(
        day
        for day in sessions
        if (list_date is None or day >= list_date) and (delist_date is None or day < delist_date)
    )


def extract_row_suspension_flags(
    frame: pl.DataFrame | None, *, is_datetime: bool = False
) -> set[tuple[dt.date, str]]:
    """Read explicit row-level ``price_status`` / ``is_suspended`` flags before typing."""
    if frame is None or frame.is_empty():
        return set()
    if "date" not in frame.columns or "asset" not in frame.columns:
        return set()
    exprs: list[pl.Expr] = []
    if "price_status" in frame.columns:
        exprs.append(pl.col("price_status").cast(pl.Utf8) == "suspended")
    if "is_suspended" in frame.columns:
        exprs.append(pl.col("is_suspended").cast(pl.Boolean).fill_null(False))
    if not exprs:
        return set()
    combined = exprs[0] if len(exprs) == 1 else (exprs[0] | exprs[1])
    date_expr = (pl.col("date").dt.date() if is_datetime else pl.col("date").cast(pl.Date)).alias(
        "date"
    )
    flagged = frame.filter(combined).select(date_expr, pl.col("asset").cast(pl.Utf8).alias("asset"))
    return {(as_date(d), str(a)) for d, a in flagged.iter_rows()}


def _read_json_suspensions(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LocalMarketIncomplete(f"本地停牌记录 {path.name} 不可读取：{exc}") from exc
    if not isinstance(payload, dict):
        raise LocalMarketIncomplete(f"本地停牌记录 {path.name} 格式无效")
    rows: list[dict[str, Any]] = []
    for asset, dates in payload.items():
        if not isinstance(dates, list):
            continue
        for raw_day in dates:
            try:
                day = as_date(raw_day)
            except ValueError as exc:
                raise LocalMarketIncomplete(
                    f"本地停牌记录 {path.name} 含非法日期 {raw_day!r}"
                ) from exc
            rows.append({"date": day, "asset": str(asset)})
    return rows


def _read_parquet_suspensions(path: Path) -> list[pl.DataFrame]:
    if not path.exists():
        return []
    try:
        raw = pl.read_parquet(path)
    except (pl.exceptions.PolarsError, OSError) as exc:
        raise LocalMarketIncomplete(f"本地停牌表 {path.name} 不可读取：{exc}") from exc
    if raw.is_empty():
        return []
    if "date" not in raw.columns or "asset" not in raw.columns:
        raise LocalMarketIncomplete(f"本地停牌表 {path.name} 缺少 date 或 asset 列")
    filtered = raw
    if "is_suspended" in filtered.columns:
        filtered = filtered.filter(pl.col("is_suspended").cast(pl.Boolean).fill_null(False))
    if "tradestatus" in filtered.columns:
        filtered = filtered.filter(pl.col("tradestatus").cast(pl.Utf8) == "0")
    if filtered.is_empty():
        return []
    return [
        filtered.select(
            pl.col("date").cast(pl.Date).alias("date"),
            pl.col("asset").cast(pl.Utf8).alias("asset"),
        )
    ]


def _read_minute_json_suspensions(path: Path) -> list[dict[str, Any]]:
    from quantide.service.minute_gaps import read_minute_suspension_manifest

    try:
        manifest = read_minute_suspension_manifest(path, raise_on_corrupt=True)
    except ValueError as exc:
        raise LocalMarketIncomplete(str(exc)) from exc
    return [
        {"date": as_date(raw_day), "asset": asset}
        for asset, dates in manifest.items()
        for raw_day in dates
    ]


def read_store_suspensions(data_dir: Path) -> pl.DataFrame:
    """Read optional explicit suspension tables/manifests without swallowing corruption."""
    frames: list[pl.DataFrame] = []
    for name in ("suspensions.parquet", "suspend.parquet"):
        frames.extend(_read_parquet_suspensions(data_dir / name))
    json_rows = _read_json_suspensions(data_dir / "bars/daily.suspensions.json")
    json_rows.extend(_read_minute_json_suspensions(data_dir / "bars/minute30.suspensions.json"))
    if json_rows:
        frames.append(
            pl.DataFrame(json_rows).with_columns(
                pl.col("date").cast(pl.Date), pl.col("asset").cast(pl.Utf8)
            )
        )
    if not frames:
        return empty_suspensions()
    return pl.concat(frames, how="vertical").unique(["date", "asset"]).sort(["asset", "date"])


def normalize_suspensions(frame: pl.DataFrame | None) -> pl.DataFrame:
    """Normalize caller-supplied suspension records into ``(date, asset)``."""
    if frame is None or frame.is_empty():
        return empty_suspensions()
    if "date" not in frame.columns or "asset" not in frame.columns:
        raise LocalMarketIncomplete("停牌表缺少必需列 date 或 asset")
    return (
        frame.select(
            pl.col("date").cast(pl.Date).alias("date"),
            pl.col("asset").cast(pl.Utf8).alias("asset"),
        )
        .unique(["date", "asset"])
        .sort(["asset", "date"])
    )


def suspension_key_set(frame: pl.DataFrame | None) -> set[tuple[dt.date, str]]:
    """Return ``{(date, asset)}`` from a typed suspension frame."""
    if frame is None or frame.is_empty():
        return set()
    return {(as_date(d), str(a)) for d, a in frame.select(["date", "asset"]).iter_rows()}


def extract_suspensions(
    daily: pl.DataFrame,
    explicit: pl.DataFrame | None,
    history_start: dt.date,
    end: dt.date,
    *,
    universe: tuple[str, ...] | None = None,
    flagged: Sequence[tuple[dt.date, str]] | set[tuple[dt.date, str]] = (),
    minute: pl.DataFrame | None = None,
) -> pl.DataFrame:
    """Assemble every explicit suspension inside ``[history_start, end]``."""
    parts: list[pl.DataFrame] = []
    scoped_daily = daily.filter((pl.col("date") >= history_start) & (pl.col("date") <= end))
    if not scoped_daily.is_empty():
        vol_zero = scoped_daily.filter(pl.col("volume") == 0.0).select(["date", "asset"])
        if not vol_zero.is_empty():
            parts.append(vol_zero)
    flag_rows = [
        {"date": day, "asset": asset} for day, asset in flagged if history_start <= day <= end
    ]
    if flag_rows:
        parts.append(
            pl.DataFrame(flag_rows).with_columns(
                pl.col("date").cast(pl.Date), pl.col("asset").cast(pl.Utf8)
            )
        )
    if explicit is not None and not explicit.is_empty():
        trimmed = normalize_suspensions(explicit).filter(
            (pl.col("date") >= history_start) & (pl.col("date") <= end)
        )
        if not trimmed.is_empty():
            parts.append(trimmed)
    if minute is not None and not minute.is_empty():
        min_days = (
            minute.filter(
                (pl.col("date").dt.date() >= history_start) & (pl.col("date").dt.date() <= end)
            )
            .group_by([pl.col("date").dt.date().alias("date"), "asset"])
            .agg((pl.col("volume") == 0.0).all().alias("all_zero"))
            .filter(pl.col("all_zero"))
            .select(["date", "asset"])
        )
        if not min_days.is_empty():
            parts.append(min_days)
    if not parts:
        return empty_suspensions()
    merged = pl.concat(parts, how="vertical").unique(["date", "asset"])
    if universe is not None:
        merged = merged.filter(pl.col("asset").is_in(list(universe)))
    return merged.sort(["asset", "date"])


def _check_finite_columns(frame: pl.DataFrame, columns: Sequence[str], label: str) -> None:
    for name in columns:
        if name not in frame.columns:
            continue
        bad = int(
            frame.select((pl.col(name).is_not_null() & ~pl.col(name).is_finite()).sum()).item()
        )
        if bad:
            raise LocalMarketIncomplete(f"{label}包含非有限值（{name}={bad}），不做填充")


def _check_positive_and_nonneg(
    frame: pl.DataFrame, positive: Sequence[str], nonneg: Sequence[str], label: str
) -> None:
    bad = {
        name: int((frame[name] <= 0).sum())
        for name in positive
        if int((frame[name] <= 0).sum()) > 0
    }
    if bad:
        detail = ", ".join(f"{name}<=0 共 {count} 行" for name, count in bad.items())
        raise LocalMarketIncomplete(f"{label}价格或复权非正，不做填充：{detail}")
    for name in nonneg:
        neg = int(frame.select((pl.col(name).is_not_null() & (pl.col(name) < 0)).sum()).item())
        if neg:
            raise LocalMarketIncomplete(f"{label}成交量/额为负（{name}<0 共 {neg} 行），不做填充")


def _check_suspended_ohlc(suspended: pl.DataFrame, label: str) -> None:
    bad_vol = int((suspended["volume"].is_null() | (suspended["volume"] != 0.0)).sum())
    if bad_vol:
        raise LocalMarketIncomplete(f"{label}停牌标记与成交量矛盾（共 {bad_vol} 行 volume!=0）")
    null_ohlc = pl.sum_horizontal(*(pl.col(col).is_null().cast(pl.Int64) for col in _OHLC))
    partial = int(suspended.filter((null_ohlc > 0) & (null_ohlc < len(_OHLC))).height)
    if partial:
        raise LocalMarketIncomplete(f"{label}停牌行 OHLC 必须全空或全正（部分为空共 {partial} 行）")
    non_null_ohlc = suspended.filter(null_ohlc == 0)
    if not non_null_ohlc.is_empty():
        _check_positive_and_nonneg(non_null_ohlc, _OHLC, (), f"{label}停牌行")
    for name in ("volume", "amount"):
        neg = int(suspended.select((pl.col(name).is_not_null() & (pl.col(name) < 0)).sum()).item())
        if neg:
            raise LocalMarketIncomplete(f"{label}停牌行成交量/额为负（{name}<0 共 {neg} 行）")


def _split_suspended_rows(
    frame: pl.DataFrame,
    susp_keys: Collection[tuple[dt.date, str]],
    *,
    is_datetime: bool = False,
) -> tuple[pl.DataFrame, pl.DataFrame]:
    if not susp_keys:
        tagged = frame.with_columns((pl.col("volume") == 0.0).alias("_is_susp"))
    else:
        susp_df = pl.DataFrame(
            [{"_sday": d, "asset": a, "_marked": True} for d, a in susp_keys]
        ).with_columns(pl.col("_sday").cast(pl.Date), pl.col("asset").cast(pl.Utf8))
        day_col = (pl.col("date").dt.date() if is_datetime else pl.col("date").cast(pl.Date)).alias(
            "_sday"
        )
        tagged = (
            frame.with_columns(day_col)
            .join(susp_df, on=["_sday", "asset"], how="left")
            .with_columns(
                (pl.col("_marked").fill_null(False) | (pl.col("volume") == 0.0)).alias("_is_susp")
            )
            .drop("_sday", "_marked")
        )
    active = tagged.filter(~pl.col("_is_susp")).drop("_is_susp")
    suspended = tagged.filter(pl.col("_is_susp")).drop("_is_susp")
    return active, suspended


def _check_active_daily_nulls_and_limits(
    active: pl.DataFrame, expected: tuple[dt.date, ...], daily_columns: tuple[str, ...]
) -> None:
    if active.is_empty():
        return
    nulls = {name: active[name].null_count() for name in daily_columns if active[name].null_count()}
    if nulls:
        detail = ", ".join(f"{name}={count}" for name, count in nulls.items())
        raise LocalMarketIncomplete(f"本地日线存在空值，不做填充：{detail}")
    _check_positive_and_nonneg(active, _ACTIVE_POSITIVE, ("volume", "amount"), "本地日线")
    win = active.filter(pl.col("date").is_in(list(expected)))
    for name in ("up_limit", "down_limit"):
        count = int((win[name] <= 0).sum())
        if count:
            raise LocalMarketIncomplete(
                f"本地日线在决策窗口内缺少涨跌停价（{name}<=0 共 {count} 行），不做填充"
            )


def _check_suspended_daily_aux(suspended: pl.DataFrame, expected: tuple[dt.date, ...]) -> None:
    if suspended.is_empty():
        return
    for name in ("is_st", "adjust"):
        cnt = int(suspended[name].null_count())
        if cnt:
            raise LocalMarketIncomplete(f"本地日线存在空值，不做填充：{name}={cnt}")
    if int((suspended["adjust"] <= 0).sum()):
        raise LocalMarketIncomplete("本地日线复权因子非正（停牌行 adjust<=0），不做填充")
    _check_suspended_ohlc(suspended, "本地日线")
    win = suspended.filter(pl.col("date").is_in(list(expected)))
    for name in ("up_limit", "down_limit"):
        neg = int(win.select((pl.col(name).is_not_null() & (pl.col(name) < 0)).sum()).item())
        if neg:
            raise LocalMarketIncomplete(f"本地日线停牌行涨跌停价为负（{name}<0 共 {neg} 行）")


def validate_daily_rows(
    frame: pl.DataFrame,
    expected: tuple[dt.date, ...],
    daily_columns: tuple[str, ...],
    *,
    flagged: Collection[tuple[dt.date, str]] = (),
    explicit_suspensions: Collection[tuple[dt.date, str]] = (),
) -> None:
    """Validate daily bars, distinguishing valid suspended rows from corrupt active data."""
    if frame.height == 0:
        raise LocalMarketIncomplete("本地日线在签名区间内没有任何行情")
    if frame.select(pl.struct(["asset", "date"]).is_duplicated().any()).item():
        raise LocalMarketIncomplete("本地日线存在重复的 (asset, date) 行")
    numeric = tuple(name for name in daily_columns if name not in {"date", "asset", "is_st"})
    _check_finite_columns(frame, numeric, "本地日线")
    active, suspended = _split_suspended_rows(frame, set(flagged) | set(explicit_suspensions))
    _check_active_daily_nulls_and_limits(active, expected, daily_columns)
    _check_suspended_daily_aux(suspended, expected)


def validate_minute_rows(
    minute: pl.DataFrame,
    minute_columns: tuple[str, ...],
    *,
    flagged: Collection[tuple[dt.date, str]] = (),
    explicit_suspensions: Collection[tuple[dt.date, str]] = (),
) -> None:
    """Validate 30m bars, keeping suspended zero-volume rows and rejecting corrupt active bars."""
    if minute.height == 0:
        raise LocalMarketIncomplete("本地 30 分钟行情在签名区间内没有任何已收盘 bar")
    if minute.select(pl.struct(["asset", "date"]).is_duplicated().any()).item():
        raise LocalMarketIncomplete("本地 30 分钟行情存在重复的 (asset, date) 行")
    _check_finite_columns(
        minute, ("open", "high", "low", "close", "volume", "amount"), "30 分钟行情"
    )
    active, suspended = _split_suspended_rows(
        minute, set(flagged) | set(explicit_suspensions), is_datetime=True
    )
    if not active.is_empty():
        nulls = {
            name: active[name].null_count() for name in minute_columns if active[name].null_count()
        }
        if nulls:
            detail = ", ".join(f"{name}={count}" for name, count in nulls.items())
            raise LocalMarketIncomplete(f"本地 30 分钟行情存在空值，不做填充：{detail}")
        _check_positive_and_nonneg(active, _OHLC, ("volume", "amount"), "本地 30 分钟")
    if not suspended.is_empty():
        _check_suspended_ohlc(suspended, "本地 30 分钟")


def _validate_raw_monthly_aux(
    asset_rows: pl.DataFrame, susp_keys: set[tuple[dt.date, str]]
) -> bool:
    raw_cols = ("date", "asset", "open", "high", "low", "close", "volume", "amount")
    active_raw, susp_raw = _split_suspended_rows(asset_rows, susp_keys)
    try:
        if not active_raw.is_empty():
            if any(active_raw[col].null_count() for col in raw_cols):
                return False
            _check_positive_and_nonneg(active_raw, _OHLC, ("volume", "amount"), "本地日线")
        if not susp_raw.is_empty():
            _check_suspended_ohlc(susp_raw, "本地日线")
    except LocalMarketIncomplete:
        return False
    return True


def _asset_is_valid_in_auto_universe(
    asset_rows: pl.DataFrame,
    asset: str,
    active_sessions: tuple[dt.date, ...],
    daily_columns: tuple[str, ...],
    susp_keys: set[tuple[dt.date, str]],
    *,
    aux_window_only: bool = False,
) -> bool:
    if not active_sessions:
        return False
    check_rows = (
        asset_rows.filter(pl.col("date").is_in(list(active_sessions)))
        if aux_window_only
        else asset_rows
    )
    try:
        validate_daily_rows(
            check_rows,
            active_sessions,
            daily_columns,
            explicit_suspensions=susp_keys,
        )
    except LocalMarketIncomplete:
        return False
    if aux_window_only and not _validate_raw_monthly_aux(asset_rows, susp_keys):
        return False
    present_bars = {as_date(day) for day in asset_rows["date"].to_list()}
    susp_days = {day for day, sym in susp_keys if sym == asset and day in active_sessions}
    return set(active_sessions).issubset(present_bars | susp_days)


def _daily_candidates(
    typed: pl.DataFrame,
    expected: tuple[dt.date, ...],
    explicit_suspensions: Collection[tuple[dt.date, str]],
) -> tuple[list[str], dict[str, pl.DataFrame]]:
    expected_set = set(expected)
    win = typed.filter(pl.col("date").is_in(list(expected)))["asset"].unique().to_list()
    candidates = sorted(
        set(win) | {asset for day, asset in explicit_suspensions if day in expected_set}
    )
    grouped = {str(keys[0]): part for keys, part in typed.group_by("asset", maintain_order=False)}
    return candidates, grouped


def _is_daily_candidate_kept(
    asset: str,
    asset_rows: pl.DataFrame | None,
    active: tuple[dt.date, ...],
    daily_columns: tuple[str, ...],
    susp_keys: set[tuple[dt.date, str]],
    explicit_set: set[tuple[dt.date, str]],
    *,
    aux_window_only: bool = False,
) -> bool:
    if asset_rows is None or asset_rows.is_empty():
        return bool(active) and all((day, asset) in explicit_set for day in active)
    return _asset_is_valid_in_auto_universe(
        asset_rows, asset, active, daily_columns, susp_keys, aux_window_only=aux_window_only
    )


def covered_daily_universe(
    typed: pl.DataFrame,
    expected: tuple[dt.date, ...],
    daily_columns: tuple[str, ...],
    *,
    security_list: pl.DataFrame | None,
    flagged: Collection[tuple[dt.date, str]] = (),
    explicit_suspensions: Collection[tuple[dt.date, str]] = (),
    aux_window_only: bool = False,
) -> tuple[str, ...]:
    """Select every asset covering its listed, non-suspended sessions inside ``expected``."""
    if not expected:
        return ()
    candidates, grouped = _daily_candidates(typed, expected, explicit_suspensions)
    lifespans = security_lifespans(security_list)
    blocked_assets: set[str] = set()
    try:
        from quantide.service.data_gaps import DataGapStore

        blocked_assets = {
            record.asset
            for record in DataGapStore().active()
            if record.dataset == "daily_bars"
            and record.asset
            and gap_in_listed_window(record, lifespans, expected[0], expected[-1])
        }
    except Exception:
        blocked_assets = set()
    explicit_set = set(explicit_suspensions)
    susp_keys = set(flagged) | explicit_set
    return tuple(
        asset
        for asset in candidates
        if asset not in blocked_assets
        if _is_daily_candidate_kept(
            asset,
            grouped.get(asset),
            active_sessions_for_asset(asset, expected, lifespans),
            daily_columns,
            susp_keys,
            explicit_set,
            aux_window_only=aux_window_only,
        )
    )


def covered_minute_universe(
    minute: pl.DataFrame,
    expected: tuple[dt.date, ...],
    slot_count: int,
    *,
    security_list: pl.DataFrame | None,
    suspension_keys: set[tuple[dt.date, str]],
) -> tuple[str, ...]:
    """Select 30m names covering all slots on their active, non-suspended sessions."""
    window = minute.filter(pl.col("date").dt.date().is_in(list(expected)))
    per_day = window.group_by(["asset", pl.col("date").dt.date().alias("day")]).agg(
        pl.len().alias("bars")
    )
    complete_days: dict[str, set[dt.date]] = {}
    for asset, day, bars in per_day.iter_rows():
        if int(bars) == slot_count:
            complete_days.setdefault(str(asset), set()).add(as_date(day))
    expected_set = set(expected)
    candidates = sorted(
        set(window["asset"].unique().to_list())
        | {asset for day, asset in suspension_keys if day in expected_set}
    )
    lifespans = security_lifespans(security_list)
    return tuple(
        asset
        for asset in candidates
        if (active := active_sessions_for_asset(asset, expected, lifespans))
        and set(active).issubset(
            complete_days.get(asset, set())
            | {day for day, sym in suspension_keys if sym == asset and day in active}
        )
    )


def _asset_bars_map(window: pl.DataFrame) -> dict[str, set[dt.date]]:
    bars_by_asset: dict[str, set[dt.date]] = {}
    for asset, day in window.select(["asset", "date"]).iter_rows():
        bars_by_asset.setdefault(str(asset), set()).add(as_date(day))
    return bars_by_asset


def _check_asset_daily_coverage(
    asset: str,
    active: tuple[dt.date, ...],
    present_bars: set[dt.date],
    suspended: set[tuple[dt.date, str]],
) -> None:
    if not active:
        raise LocalMarketIncomplete(f"证券池标的 {asset} 在签名区间内未上市或已退市")
    susp_days = {day for day, sym in suspended if sym == asset and day in active}
    present = present_bars | susp_days
    if not present:
        raise LocalMarketIncomplete(f"证券池缺少行情：{asset}")
    gaps = sorted(set(active) - present)
    if gaps:
        preview = ", ".join(day.isoformat() for day in gaps[:3])
        raise LocalMarketIncomplete(
            f"{asset} 缺少 {len(gaps)} 个交易日行情，首个为 {gaps[0].isoformat()}"
            f"（缺口：{preview}）"
        )


def require_daily_complete(
    frame: pl.DataFrame,
    universe: tuple[str, ...],
    expected: tuple[dt.date, ...],
    *,
    security_list: pl.DataFrame | None = None,
    explicit_suspensions: Collection[tuple[dt.date, str]] = (),
    flagged: Collection[tuple[dt.date, str]] = (),
) -> None:
    """Require complete daily coverage over each security's in-market, non-suspended sessions."""
    suspended = set(explicit_suspensions) | set(flagged)
    lifespans = security_lifespans(security_list)
    bars_by_asset = _asset_bars_map(frame.filter(pl.col("date").is_in(list(expected))))
    for asset in universe:
        _check_asset_daily_coverage(
            asset,
            active_sessions_for_asset(asset, expected, lifespans),
            bars_by_asset.get(asset, set()),
            suspended,
        )
    inside = frame.filter((pl.col("date") >= expected[0]) & (pl.col("date") <= expected[-1]))
    extra = sorted(set(inside["date"].to_list()) - set(expected))
    if extra:
        raise LocalMarketIncomplete(f"本地日线含有非交易日行情 {extra[0].isoformat()}")


def _typed_index_weight(frame: pl.DataFrame) -> pl.DataFrame:
    missing = [name for name in INDEX_WEIGHT_COLUMNS if name not in frame.columns]
    if missing:
        raise LocalMarketIncomplete(f"指数成分表缺少必需列：{', '.join(missing)}")
    return (
        frame.select(INDEX_WEIGHT_COLUMNS)
        .with_columns(
            pl.col("date").cast(pl.Date),
            pl.col("index_code").cast(pl.Utf8),
            pl.col("con_code").cast(pl.Utf8),
            pl.col("weight").cast(pl.Float64),
        )
        .unique(subset=["date", "index_code", "con_code"], keep="last")
        .sort(["index_code", "date", "con_code"])
    )


def _read_index_weight_via_store(data_dir: Path) -> pl.DataFrame:
    index_dir = data_dir / "index_weight"
    single_file = data_dir / "index_weight.parquet"
    if not index_dir.exists() and not single_file.exists():
        return empty_index_weight()
    target = index_dir if index_dir.exists() else single_file
    if target.is_dir() and not any(target.rglob("*.parquet")):
        return empty_index_weight()
    from quantide.data.models.calendar import Calendar
    from quantide.data.stores.index_weight import IndexWeightStore

    cal = Calendar()
    cal_path = data_dir / "calendar.parquet"
    if cal_path.exists():
        cal.load(cal_path, fetch_missing=False)
    try:
        store = IndexWeightStore(target, cal)
        dates = store.snapshot_dates()
        if not dates:
            files = [
                str(p) for p in (sorted(target.rglob("*.parquet")) if target.is_dir() else [target])
            ]
            if files:
                pl.scan_parquet(files).head(1).collect()
            return empty_index_weight()
        frame = store.get(start=dates[0], end=dates[-1], eager_mode=True)
    except Exception as exc:
        raise LocalMarketIncomplete(f"本地指数成分快照不可读取：{exc}") from exc
    if frame is None or frame.is_empty():
        return empty_index_weight()
    return _typed_index_weight(frame)


def read_store_index_weight(
    data_dir: Path,
    *,
    history_start: dt.date,
    window_start: dt.date,
    end: dt.date,
    index_codes: Sequence[str] | None = None,
    required: bool = False,
) -> pl.DataFrame:
    """Read and window-slice PIT index constituents from the local store."""
    raw = _read_index_weight_via_store(data_dir)
    return slice_index_weight(
        raw,
        history_start=history_start,
        window_start=window_start,
        end=end,
        index_codes=index_codes,
        required=required,
    )


def slice_index_weight(
    frame: pl.DataFrame | None,
    *,
    history_start: dt.date,
    window_start: dt.date,
    end: dt.date,
    index_codes: Sequence[str] | None = None,
    required: bool = False,
) -> pl.DataFrame:
    """Slice ``index_weight`` to ``history_start`` PIT anchor plus ``[history_start, end]``."""
    from quantide.strategies.example._ml_universe import DEFAULT_SNAPSHOT_MAX_AGE_DAYS

    typed = (
        empty_index_weight() if frame is None or frame.is_empty() else _typed_index_weight(frame)
    )
    wanted = [str(c).strip() for c in (index_codes or ()) if str(c).strip()]
    if wanted:
        typed = typed.filter(pl.col("index_code").is_in(wanted))
    up_to_end = typed.filter(pl.col("date") <= end)
    if up_to_end.is_empty():
        if required:
            label = "、".join(wanted) if wanted else "所选指数"
            raise LocalMarketIncomplete(
                f"本地指数成分快照缺失：{window_start.isoformat()}~{end.isoformat()} "
                f"无 {label} 成分记录"
            )
        return empty_index_weight()
    keep_parts: list[pl.DataFrame] = []
    codes = wanted or sorted(up_to_end["index_code"].unique().to_list())
    for code in codes:
        selected = _slice_code_index_weight(
            up_to_end,
            code,
            history_start=history_start,
            window_start=window_start,
            end=end,
            max_age=DEFAULT_SNAPSHOT_MAX_AGE_DAYS,
            required=required,
        )
        if selected is not None:
            keep_parts.append(selected)
    if not keep_parts:
        return empty_index_weight()
    return pl.concat(keep_parts, how="vertical").sort(["index_code", "date", "con_code"])


def _slice_code_index_weight(
    up_to_end: pl.DataFrame,
    code: str,
    *,
    history_start: dt.date,
    window_start: dt.date,
    end: dt.date,
    max_age: int,
    required: bool,
) -> pl.DataFrame | None:
    per_code = up_to_end.filter(pl.col("index_code") == code)
    if per_code.is_empty():
        if required:
            raise LocalMarketIncomplete(
                f"本地指数成分快照缺失：指数 {code} 截至 {end.isoformat()} 无快照"
            )
        return None
    code_dates = sorted({as_date(d) for d in per_code["date"].to_list()})
    pre = [d for d in code_dates if d < history_start]
    selected_dates = [d for d in code_dates if history_start <= d <= end]
    if pre:
        selected_dates.insert(0, pre[-1])
    if required:
        _validate_required_index_coverage(
            code, code_dates, window_start=window_start, end=end, max_age=max_age
        )
    if not selected_dates:
        return None
    return per_code.filter(pl.col("date").is_in(selected_dates))


def _validate_required_index_coverage(
    code: str,
    dates: list[dt.date],
    *,
    window_start: dt.date,
    end: dt.date,
    max_age: int,
) -> None:
    le_start = [d for d in dates if d <= window_start]
    if not le_start:
        raise LocalMarketIncomplete(
            f"本地指数成分快照缺失：{code} 在 {window_start.isoformat()} 前没有可用快照"
        )
    latest_at_start = le_start[-1]
    if (window_start - latest_at_start).days > max_age:
        raise LocalMarketIncomplete(
            f"本地指数成分快照已过期：{code} 最近快照 {latest_at_start.isoformat()} "
            f"距 {window_start.isoformat()} 超过 {max_age} 天"
        )
    latest_at_end = [d for d in dates if d <= end][-1]
    if (end - latest_at_end).days > max_age:
        raise LocalMarketIncomplete(
            f"本地指数成分快照已过期：{code} 最近快照 {latest_at_end.isoformat()} "
            f"距 {end.isoformat()} 超过 {max_age} 天"
        )


def index_weight_requirements(
    strategy_cls: Any, config: dict[str, Any] | None, assets: Sequence[str] | None
) -> tuple[bool, tuple[str, ...] | None]:
    """Return ``(required, index_codes)`` when the strategy selects via ``index_pit``."""
    if assets is not None:
        return False, None
    defaults = getattr(strategy_cls, "PARAMS", {}) or {}
    eff = {**defaults, **(config or {})} if isinstance(defaults, dict) else dict(config or {})
    if str(eff.get("universe_mode") or "").strip() != "index_pit":
        return False, None
    from quantide.strategies.example._ml_universe import _index_codes

    return True, tuple(_index_codes(eff.get("index_pool_codes")))


def typed_minute_bars(
    frame: pl.DataFrame | None,
    minute_columns: tuple[str, ...],
    minute_float_columns: tuple[str, ...],
) -> pl.DataFrame:
    """Cast a closed 30m frame to the replay schema, refusing a missing bar time."""
    if frame is None or frame.is_empty():
        raise LocalMarketIncomplete("本地 30 分钟行情在签名区间内没有任何已收盘 bar")
    missing = [name for name in minute_columns if name not in frame.columns]
    if missing:
        raise LocalMarketIncomplete(f"本地 30 分钟行情缺少必需列：{', '.join(missing)}")
    dtype = frame.schema["date"]
    if not isinstance(dtype, pl.Datetime):
        raise LocalMarketIncomplete(
            "本地 30 分钟行情的 date 必须是 bar 收盘时刻（Datetime），"
            f"当前为 {dtype}，不能用日线或日期代替"
        )
    try:
        typed = frame.select(minute_columns)
        if dtype.time_zone is not None:
            from quantide.config.settings import get_timezone

            tz_name = str(get_timezone())
            typed = typed.with_columns(
                pl.col("date").dt.convert_time_zone(tz_name).dt.replace_time_zone(None)
            )
        return typed.with_columns(
            pl.col("date").cast(pl.Datetime("ms")),
            pl.col("asset").cast(pl.Utf8),
            *(pl.col(name).cast(pl.Float64) for name in minute_float_columns),
        )
    except pl.exceptions.PolarsError as exc:
        raise LocalMarketIncomplete(f"本地 30 分钟行情列类型不可解析：{exc}") from exc


def security_rows(
    frame: pl.DataFrame | None, universe: tuple[str, ...], security_columns: tuple[str, ...]
) -> pl.DataFrame:
    """Extract and sort security metadata rows for ``universe``."""
    normalized = normalize_security_list(frame)
    if normalized is None or normalized.is_empty() or "asset" not in normalized.columns:
        return pl.DataFrame({"asset": list(universe)}, schema={"asset": pl.Utf8})
    columns = [name for name in security_columns if name in normalized.columns]
    rows = normalized.select(columns).unique("asset", keep="last")
    return rows.filter(pl.col("asset").is_in(list(universe))).sort("asset")


def basic_rows(
    frame: pl.DataFrame | None,
    universe: tuple[str, ...],
    start: dt.date,
    end: dt.date,
    basic_columns: tuple[str, ...],
) -> pl.DataFrame:
    """Slice optional daily basic metrics to ``universe`` and ``[start, end]``."""
    columns = [name for name in basic_columns if frame is not None and name in frame.columns]
    if frame is None or frame.is_empty() or len(columns) < len(basic_columns):
        return pl.DataFrame(
            schema={
                "date": pl.Date,
                "asset": pl.Utf8,
                "total_mv": pl.Float64,
                "circ_mv": pl.Float64,
            }
        )
    typed = frame.select(columns).with_columns(
        pl.col("date").cast(pl.Date),
        pl.col("asset").cast(pl.Utf8),
        pl.col("total_mv").cast(pl.Float64),
        pl.col("circ_mv").cast(pl.Float64),
    )
    return typed.filter(
        pl.col("asset").is_in(list(universe)) & (pl.col("date") >= start) & (pl.col("date") <= end)
    ).sort(["asset", "date"])
