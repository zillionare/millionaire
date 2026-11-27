"""Content signature of the local closed 30-minute market a strategy replay reads.

The 30m wind-tunnel path must replay the same market the backtest reads: the
closed 30-minute bars for the strategy's own universe and window, enough
warm-up for the model, and the daily reference content (adjustment, limits and
ST) that every intraday fill joins.  This module signs exactly those tables and
refuses anything that would make a correct fill look like a strategy fault:

* only closed A-share slots (10:00, 10:30, 11:00, 11:30, 13:30, 14:00, 14:30,
  15:00) are accepted; a forming or start-stamped bar is reported, never used;
* every scored name needs every slot on every session inside the decision
  window — a missing slot is an incomplete market, not zero volume;
* daily reference rows are required for every signed minute session so the
  adjustment factor and price limits are real, never forward-filled defaults;
* nothing is synthesised, and daily bars are never substituted for missing
  minute bars.

The resulting digest uses the ``local-30m:`` prefix, so a daily verdict and a
30m verdict can never authorise each other.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path

import polars as pl

from quantide.service.local_market_context import (
    LocalMarketSignInput,
    read_local_store_source,
    sign_input_from_store,
)
from quantide.service.local_market_rules import (
    active_sessions_for_asset,
    covered_minute_universe,
    extract_row_suspension_flags,
    extract_suspensions,
    security_lifespans,
    slice_index_weight,
    suspension_key_set,
    validate_minute_rows,
)
from quantide.service.local_market_snapshot import (
    DAILY_COLUMNS,
    MINUTE_COLUMNS,
    LocalMarketFrames,
    LocalMarketIncomplete,
    _basic_rows,
    _covered_universe,
    _require_complete,
    _require_well_formed,
    _security_rows,
    _snapshot,
    _SnapshotInput,
    _typed,
    _typed_minute,
)

#: A-share 30-minute bar closes.  A forming bar never carries one of these.
MINUTE_SLOT_TIMES: tuple[dt.time, ...] = (
    dt.time(10, 0),
    dt.time(10, 30),
    dt.time(11, 0),
    dt.time(11, 30),
    dt.time(13, 30),
    dt.time(14, 0),
    dt.time(14, 30),
    dt.time(15, 0),
)


def read_local_store_minute_market(
    data_home: str | Path,
    *,
    assets: Sequence[str] | None,
    start: dt.date,
    end: dt.date,
    warmup_sessions: int = 0,
    require_index_weight: bool = False,
    index_codes: Sequence[str] | None = None,
) -> LocalMarketFrames:
    """Read and sign the local store's closed 30m market for one universe."""
    from quantide.service.local_market_snapshot import (
        _require_declared_warmup,
        _require_pre_window_bars,
    )

    store = read_local_store_source(data_home, start, end, warmup_sessions)
    _require_declared_warmup(store.context.history, warmup_sessions)
    minute = _read_minute_store(store.context.data / "bars" / "minute30", store.history_start, end)
    _require_pre_window_bars(
        minute, start=start, assets=assets, warmup_sessions=warmup_sessions, is_datetime=True
    )
    return _sign_minute(
        sign_input_from_store(
            store,
            assets=assets,
            start=start,
            end=end,
            warmup_sessions=min(len(store.context.history), max(0, warmup_sessions)),
            minute=minute,
            calendar_days=tuple(
                day for day in store.context.open_days if store.history_start <= day <= end
            ),
            require_index_weight=require_index_weight,
            index_codes=index_codes,
        )
    )


def _minute_parquet_files(minute_path: Path) -> list[str]:
    if not minute_path.is_dir():
        return []
    return sorted(str(path) for path in minute_path.rglob("*.parquet"))


def _read_minute_store(minute_path: Path, start: dt.date, end: dt.date) -> pl.DataFrame:
    files = _minute_parquet_files(minute_path)
    if not files:
        raise LocalMarketIncomplete(
            f"本地 30 分钟行情目录不存在或没有 parquet 文件：{minute_path}；"
            "30m 本地重检不会用日线或未收盘 bar 代替分钟线"
        )
    return _read_minute_bars(files, start, end)


def _read_minute_bars(files: Sequence[str], start: dt.date, end: dt.date) -> pl.DataFrame:
    """Read only closed minute rows for the signed window plus warm-up."""
    lazy = pl.scan_parquet(list(files))
    dtype = lazy.collect_schema().get("date")
    if dtype is None:
        raise LocalMarketIncomplete("本地 30 分钟行情缺少 date 列")
    if isinstance(dtype, pl.Datetime):
        lazy = lazy.filter(pl.col("date").dt.date().is_between(start, end))
    elif dtype == pl.Date:
        lazy = lazy.filter(pl.col("date").is_between(start, end))
    else:
        raise LocalMarketIncomplete(f"本地 30 分钟行情的 date 类型不可用作 bar 收盘时刻：{dtype}")
    try:
        return lazy.collect()
    except pl.exceptions.PolarsError as exc:
        raise LocalMarketIncomplete(f"本地 30 分钟行情不可读取：{exc}") from exc


@dataclass(frozen=True)
class _ScopedMinuteMarket:
    """Validated frames and universe selected for one minute signature."""

    expected: tuple[dt.date, ...]
    history_start: dt.date
    universe: tuple[str, ...]
    daily: pl.DataFrame
    minute: pl.DataFrame
    excluded_assets: int


def sign_local_minute(
    minute: pl.DataFrame,
    daily: pl.DataFrame,
    *,
    assets: Sequence[str] | None,
    window_start: dt.date,
    end: dt.date,
    sessions: Sequence[dt.date],
    history_start: dt.date | None = None,
    warmup_sessions: int = 0,
    security_list: pl.DataFrame | None = None,
    daily_basic: pl.DataFrame | None = None,
    calendar_days: Sequence[dt.date] | None = None,
) -> LocalMarketFrames:
    """Sign closed 30m bars plus their daily reference rows for one replay."""
    source = LocalMarketSignInput(
        daily=daily,
        minute=minute,
        assets=assets,
        calendar_days=calendar_days,
        window_start=window_start,
        end=end,
        sessions=sessions,
        warmup_sessions=warmup_sessions,
        history_start=history_start,
        daily_basic=daily_basic,
        security_list=security_list,
    )
    return _sign_minute(source)


def _sign_minute(source: LocalMarketSignInput) -> LocalMarketFrames:
    scoped = _scope_minute_market(source)
    return _build_minute_frames(source, scoped)


def _scope_minute_market(source: LocalMarketSignInput) -> _ScopedMinuteMarket:
    if source.minute is None:
        raise LocalMarketIncomplete("本地 30 分钟行情在签名区间内没有任何已收盘 bar")
    window = tuple(sorted(set(source.sessions)))
    expected = _expected_window(window, source.window_start, source.end)
    history_start = source.history_start or source.window_start
    daily_flagged = extract_row_suspension_flags(source.daily, is_datetime=False)
    min_flagged = extract_row_suspension_flags(source.minute, is_datetime=True)
    explicit_susp = suspension_key_set(source.suspensions)
    daily = _typed(source.daily).filter(
        (pl.col("date") >= history_start) & (pl.col("date") <= source.end)
    )
    minute = _typed_minute(source.minute).filter(
        (pl.col("date").dt.date() >= history_start) & (pl.col("date").dt.date() <= source.end)
    )
    _require_minute_slots(minute)
    _require_minute_closed_at_now(minute, _local_now())
    _require_minute_well_formed(minute, flagged=min_flagged, explicit_suspensions=explicit_susp)
    susp_df = extract_suspensions(
        daily,
        source.suspensions,
        history_start,
        source.end,
        flagged=daily_flagged | min_flagged,
        minute=minute,
    )
    susp_keys = suspension_key_set(susp_df)
    universe = _signed_universe(
        source.assets,
        daily,
        minute,
        expected,
        security_list=source.security_list,
        suspension_keys=susp_keys,
        daily_flagged=daily_flagged,
    )
    scoped_daily = daily.filter(pl.col("asset").is_in(list(universe)))
    scoped_minute = minute.filter(pl.col("asset").is_in(list(universe)))
    _require_well_formed(
        scoped_daily, expected, flagged=daily_flagged, explicit_suspensions=susp_keys
    )
    _require_finite(
        scoped_daily,
        tuple(name for name in DAILY_COLUMNS if name not in {"date", "asset", "is_st"}),
        "30 分钟关联日线/辅助行情",
    )
    _require_complete(
        scoped_daily,
        universe,
        expected,
        security_list=source.security_list,
        explicit_suspensions=susp_keys,
        flagged=daily_flagged,
    )
    _require_daily_reference(scoped_minute, scoped_daily)
    _require_minute_complete(
        scoped_minute,
        universe,
        expected,
        tuple(source.calendar_days) if source.calendar_days is not None else expected,
        security_list=source.security_list,
        suspension_keys=susp_keys,
    )
    window_min_assets = {
        str(a)
        for a in minute.filter(pl.col("date").dt.date().is_in(list(expected)))["asset"]
        .unique()
        .to_list()
    }
    return _ScopedMinuteMarket(
        expected,
        history_start,
        universe,
        scoped_daily,
        scoped_minute,
        len(window_min_assets - set(universe)),
    )


def _build_minute_frames(
    source: LocalMarketSignInput,
    scoped: _ScopedMinuteMarket,
) -> LocalMarketFrames:
    signed_dates = tuple(sorted(set(scoped.daily["date"].to_list())))
    calendar_days = (
        set(source.calendar_days) if source.calendar_days is not None else set(signed_dates)
    )
    calendar = pl.DataFrame({"date": sorted(calendar_days)}, schema={"date": pl.Date}).with_columns(
        pl.lit(1, dtype=pl.Int64).alias("is_open")
    )
    slots = tuple(
        dt.datetime.combine(day, slot).isoformat()
        for day in scoped.expected
        for slot in MINUTE_SLOT_TIMES
    )
    security = _security_rows(source.security_list, scoped.universe)
    basic = _basic_rows(source.daily_basic, scoped.universe, scoped.history_start, source.end)
    suspensions_df = extract_suspensions(
        scoped.daily,
        source.suspensions,
        scoped.history_start,
        source.end,
        universe=scoped.universe,
        flagged=extract_row_suspension_flags(source.daily)
        | extract_row_suspension_flags(source.minute, is_datetime=True),
        minute=scoped.minute,
    )
    index_weight_df = slice_index_weight(
        source.index_weight,
        history_start=scoped.history_start,
        window_start=source.window_start,
        end=source.end,
        index_codes=source.index_codes,
        required=source.require_index_weight,
    )
    snapshot = _snapshot(
        _SnapshotInput(
            universe=scoped.universe,
            history_start=scoped.history_start,
            window_start=source.window_start,
            end=source.end,
            dates=signed_dates,
            daily=scoped.daily,
            calendar=calendar,
            security=security,
            basic=basic,
            warmup_sessions=int(source.warmup_sessions),
            excluded_assets=scoped.excluded_assets,
            interval="30m",
            minute=scoped.minute,
            slots=slots,
            suspensions=suspensions_df,
            index_weight=index_weight_df,
        )
    )
    return LocalMarketFrames(
        snapshot=snapshot,
        daily=scoped.daily.sort(["asset", "date"]),
        calendar=calendar,
        security_list=security,
        daily_basic=basic,
        minute=scoped.minute.sort(["asset", "date"]),
        suspensions=suspensions_df,
        index_weight=index_weight_df,
    )


def _expected_window(
    sessions: tuple[dt.date, ...], window_start: dt.date, end: dt.date
) -> tuple[dt.date, ...]:
    if not sessions:
        raise LocalMarketIncomplete("交易日历为空，无法签名本地 30 分钟行情")
    if window_start > end:
        raise LocalMarketIncomplete("区间倒置，无法签名本地 30 分钟行情")
    if sessions[0] < window_start or sessions[-1] > end:
        raise LocalMarketIncomplete("30 分钟 bar 超出签名区间")
    return sessions


def _slot_set() -> set[dt.time]:
    return set(MINUTE_SLOT_TIMES)


def _local_now() -> dt.datetime:
    """Use the configured market timezone for the existing historical-data bound."""
    from quantide.config.settings import get_timezone

    return dt.datetime.now(tz=get_timezone()).replace(tzinfo=None)


def _require_minute_closed_at_now(minute: pl.DataFrame, now: dt.datetime) -> None:
    """Reject current/future rows beyond the latest closed exchange slot.

    The parquet store documents that persisted rows are historical closed bars,
    but its generic append/read path does not enforce that invariant.  Therefore
    a standard ``10:30`` label alone cannot prove the 10:00–10:30 bar has closed.
    Bound today's rows by the same eight close labels and the configured market
    timezone; do not silently trim or rewrite the signed input.
    """
    today = now.date()
    closed = [slot for slot in MINUTE_SLOT_TIMES if slot <= now.time()]
    latest_closed = closed[-1] if closed else None
    today_date = pl.col("date").dt.date()
    future = today_date > pl.lit(today)
    if latest_closed is None:
        future = future | (today_date == pl.lit(today))
    else:
        latest_moment = dt.datetime.combine(today, latest_closed)
        future = future | ((today_date == pl.lit(today)) & (pl.col("date") > pl.lit(latest_moment)))
    pending = minute.filter(future).sort(["date", "asset"])
    if pending.is_empty():
        return
    row = pending.select("asset", "date").row(0)
    asset, moment = str(row[0]), row[1]
    bound = latest_closed.strftime("%H:%M") if latest_closed is not None else "今日尚无闭合槽位"
    raise LocalMarketIncomplete(
        f"本地 30 分钟 parquet 含未收盘或未来 bar：{asset} {moment.isoformat()}；"
        f"本地检查时刻 {now.isoformat()}，最多只接受到 {bound}。"
        "不截断签名数据，也不以标准时间标签推定该 bar 已闭合"
    )


def _require_finite(frame: pl.DataFrame, columns: Sequence[str], label: str) -> None:
    """Reject NaN and +/-Inf in the numeric values consumed by a 30m replay."""
    non_finite: dict[str, int] = {}
    for name in columns:
        if name not in frame.columns:
            continue
        count = int(frame.select((~pl.col(name).is_finite()).sum()).item())
        if count:
            non_finite[name] = count
    if non_finite:
        detail = ", ".join(f"{name}={count}" for name, count in non_finite.items())
        raise LocalMarketIncomplete(f"本地{label}包含非有限值（NaN 或 +/-Inf），不做填充：{detail}")


def _require_minute_slots(minute: pl.DataFrame) -> None:
    """Only the eight closed A-share slot boundaries may be signed."""
    times = set(minute["date"].dt.time().unique().to_list())
    unexpected = sorted((moment for moment in times if moment not in _slot_set()), key=str)
    if unexpected:
        shown = ", ".join(moment.isoformat() for moment in unexpected[:3])
        raise LocalMarketIncomplete(
            f"本地 30 分钟行情包含未闭合或非标准槽位：{shown}；"
            "只接受 10:00/10:30/11:00/11:30/13:30/14:00/14:30/15:00 的已收盘 bar"
        )


def _require_minute_well_formed(
    minute: pl.DataFrame,
    *,
    flagged: Collection[tuple[dt.date, str]] = (),
    explicit_suspensions: Collection[tuple[dt.date, str]] = (),
) -> None:
    """Reject defects that make a signed intraday fill untradeable."""
    validate_minute_rows(
        minute,
        MINUTE_COLUMNS,
        flagged=flagged,
        explicit_suspensions=explicit_suspensions,
    )


def _signed_universe(
    assets: Sequence[str] | None,
    daily: pl.DataFrame,
    minute: pl.DataFrame,
    expected: tuple[dt.date, ...],
    *,
    security_list: pl.DataFrame | None = None,
    suspension_keys: Collection[tuple[dt.date, str]] = (),
    daily_flagged: Collection[tuple[dt.date, str]] = (),
) -> tuple[str, ...]:
    """Return the declared universe, or names covering every active slot and session."""
    if assets is not None:
        universe = tuple(sorted(set(assets)))
        if not universe:
            raise LocalMarketIncomplete("证券池为空，无法签名本地 30 分钟行情")
        return universe
    daily_covered = set(
        _covered_universe(
            daily,
            expected,
            security_list=security_list,
            explicit_suspensions=suspension_keys,
            flagged=daily_flagged,
        )
    )
    minute_covered = set(
        _covered_minute_universe(
            minute,
            expected,
            security_list=security_list,
            suspension_keys=suspension_keys,
        )
    )
    universe = tuple(sorted(daily_covered & minute_covered))
    if not universe:
        raise LocalMarketIncomplete(
            "本地 30 分钟行情在签名区间内没有任何标的覆盖全部 8 个已收盘槽位"
        )
    return universe


def _covered_minute_universe(
    minute: pl.DataFrame,
    expected: tuple[dt.date, ...],
    *,
    security_list: pl.DataFrame | None = None,
    suspension_keys: Collection[tuple[dt.date, str]] = (),
) -> tuple[str, ...]:
    return covered_minute_universe(
        minute,
        expected,
        len(MINUTE_SLOT_TIMES),
        security_list=security_list,
        suspension_keys=set(suspension_keys),
    )


def _require_daily_reference(minute: pl.DataFrame, daily: pl.DataFrame) -> None:
    """Every signed intraday bar needs its real adjustment/limit/ST daily row."""
    minute_keys = set(
        zip(
            minute["asset"].to_list(),
            minute["date"].dt.date().to_list(),
            strict=True,
        )
    )
    daily_keys = set(zip(daily["asset"].to_list(), daily["date"].to_list(), strict=True))
    missing = sorted(minute_keys - daily_keys)
    if missing:
        asset, day = missing[0]
        raise LocalMarketIncomplete(
            f"{asset} 在 {day.isoformat()} 有 30 分钟 bar 但缺少日线复权/涨跌停/ST "
            "参考行情；不做填充，也不改用日线价格"
        )


def _check_asset_minute_slots(
    asset: str,
    present: set[tuple[dt.date, dt.time]],
    active: tuple[dt.date, ...],
    windows: set[dt.date],
    suspension_keys: set[tuple[dt.date, str]],
) -> None:
    for day in active:
        if (day, asset) in suspension_keys and not any(d == day for d, _ in present):
            continue
        for slot in MINUTE_SLOT_TIMES:
            if (day, slot) not in present:
                raise LocalMarketIncomplete(
                    f"{asset} 缺少 30 分钟已收盘 bar：{day.isoformat()} {slot.strftime('%H:%M')}"
                )
    extra = sorted(
        moment for day, moment in present if day in windows and moment not in _slot_set()
    )
    if extra:
        raise LocalMarketIncomplete(
            f"{asset} 的 30 分钟 bar 不是已收盘槽位：{extra[0].isoformat()}"
        )


def _require_minute_complete(
    minute: pl.DataFrame,
    universe: tuple[str, ...],
    expected: tuple[dt.date, ...],
    calendar_days: tuple[dt.date, ...],
    *,
    security_list: pl.DataFrame | None = None,
    suspension_keys: Collection[tuple[dt.date, str]] = (),
) -> None:
    """Every name needs all eight closed slots on every active, non-suspended session."""
    seen = set(calendar_days)
    outside = sorted({day for day in minute["date"].dt.date().unique() if day not in seen})
    if outside:
        raise LocalMarketIncomplete(
            f"本地 30 分钟行情含有非交易日或区间外 bar：{outside[0].isoformat()}"
        )
    have: dict[str, set[tuple[dt.date, dt.time]]] = {}
    for asset, moment in zip(minute["asset"].to_list(), minute["date"].to_list(), strict=True):
        have.setdefault(str(asset), set()).add((moment.date(), moment.time()))
    lifespans = security_lifespans(security_list)
    windows = set(expected)
    susp_set = set(suspension_keys)
    for asset in universe:
        active = active_sessions_for_asset(asset, expected, lifespans)
        if not active:
            raise LocalMarketIncomplete(f"证券池标的 {asset} 在 30 分钟签名区间内未上市或已退市")
        _check_asset_minute_slots(asset, have.get(asset, set()), active, windows, susp_set)


__all__ = [
    "MINUTE_SLOT_TIMES",
    "read_local_store_minute_market",
    "sign_local_minute",
]
