"""Tushare Pro historical minute-bar fetcher (``stk_mins``)."""

from __future__ import annotations

import datetime
import re
from functools import partial
from typing import Any

import pandas as pd
import tushare as ts
from loguru import logger

from quantide.config.settings import get_timezone, get_tushare_token
from quantide.core.ports.data_fetcher import (
    STANDARD_MINUTE_BAR_COLUMNS,
    ErrorRecord,
)
from quantide.data.fetchers.budget import (
    DAILY_TRIAL_KEYWORDS,
    DataSourceErrorKind,
    SourceErrorMessage,
    classify_source_error,
    describe_source_error,
    fatal_for_batch,
    raise_if_auth_exception,
)
from quantide.data.fetchers.tushare_quota import (
    RequestPacer,
    call_with_rate_limit_retry,
)

#: Per-request calendar-day chunk size chosen to stay safely below Tushare's
#: 8000-row hard cap per ``stk_mins`` call.
_CHUNK_DAYS: dict[str, int] = {
    "5": 120,
    "15": 240,
    "30": 365,
    "60": 730,
}

_MINUTE_PACER = RequestPacer()


def _empty_minute_frame() -> pd.DataFrame:
    return pd.DataFrame(columns=STANDARD_MINUTE_BAR_COLUMNS)


#: Detect an explicit trailing offset or ``Z`` so naive values keep their wall
#: time instead of being reinterpreted as UTC by ``pd.to_datetime(utc=True)``.
_OFFSET_SUFFIX_RE = re.compile(r"(?:[+-]\d{2}:?\d{2}|[zZ])\s*$")


def _parse_trade_times(values: pd.Series[Any]) -> pd.Series[Any]:
    """Parse vendor timestamps into naive exchange-local wall time.

    ``stk_mins`` normally returns naive ``trade_time`` strings; those already
    are Shanghai wall time and must not be shifted.  Values carrying an
    explicit offset (``+08:00``, ``Z``) are converted to the configured market
    zone and their offset dropped.  Parsing the two groups separately keeps a
    mixed frame (some aware, some naive) from collapsing to NaT, so the whole
    optional minute report still yields one naive ``datetime64`` column.
    """
    flat = values.reset_index(drop=True)
    texts = flat.astype("string").fillna("")
    has_offset = texts.str.contains(_OFFSET_SUFFIX_RE, regex=True, na=False).to_numpy(dtype=bool)
    parsed = pd.Series(pd.NaT, index=flat.index, dtype="datetime64[ns]")
    if has_offset.any():
        aware = pd.to_datetime(flat[has_offset], errors="coerce", utc=True)
        local = aware.dt.tz_convert(get_timezone()).dt.tz_localize(None)
        parsed.loc[flat.index[has_offset]] = local.to_numpy()
    if (~has_offset).any():
        naive = pd.to_datetime(flat[~has_offset], errors="coerce")
        parsed.loc[flat.index[~has_offset]] = naive.to_numpy()
    parsed.index = values.index
    return parsed.astype("datetime64[ms]")


def _date_chunks(
    start: datetime.date, end: datetime.date, span_days: int
) -> list[tuple[datetime.date, datetime.date]]:
    chunks: list[tuple[datetime.date, datetime.date]] = []
    cursor = start
    while cursor <= end:
        chunk_end = min(cursor + datetime.timedelta(days=span_days - 1), end)
        chunks.append((cursor, chunk_end))
        cursor = chunk_end + datetime.timedelta(days=1)
    return chunks


_REQUIRED_PRICE_COLUMNS = ("open", "high", "low", "close")
TUSHARE_MINUTE_REQUEST_COLUMNS = (
    "ts_code",
    "trade_time",
    "open",
    "high",
    "low",
    "close",
    "vol",
    "amount",
)
TUSHARE_MINUTE_REQUIRED_COLUMNS = ("ts_code", "trade_time", "open", "high", "low", "close")
_DAILY_TRIAL_WORDS = DAILY_TRIAL_KEYWORDS


def _numeric_column(frame: pd.DataFrame, *names: str) -> pd.Series[Any]:
    for name in names:
        if name in frame.columns:
            return pd.to_numeric(frame[name], errors="coerce")
    return pd.Series(0.0, index=frame.index, dtype="float64")


def normalize_tushare_minute_frame(
    frame: pd.DataFrame,
    asset: str,
    *,
    start_date: datetime.date | None = None,
    end_date: datetime.date | None = None,
) -> tuple[pd.DataFrame, SourceErrorMessage | None]:
    if frame is None or frame.empty:
        return _empty_minute_frame(), None
    out = frame.copy()
    missing_required = [col for col in TUSHARE_MINUTE_REQUIRED_COLUMNS if col not in out.columns]
    if missing_required:
        return (
            _empty_minute_frame(),
            SourceErrorMessage(
                f"stk_mins 缺少必需字段: {', '.join(missing_required)}",
                DataSourceErrorKind.INVALID_REQUEST,
            ),
        )
    out["date"] = _parse_trade_times(out["trade_time"])
    out["asset"] = out["ts_code"].fillna("").astype(str).str.strip().str.upper()
    target_asset = str(asset).strip().upper()
    if not out["asset"].eq(target_asset).all():
        return (
            _empty_minute_frame(),
            SourceErrorMessage(
                f"stk_mins 返回证券代码与请求标的 {target_asset} 不一致",
                DataSourceErrorKind.INVALID_REQUEST,
            ),
        )
    for col in _REQUIRED_PRICE_COLUMNS:
        out[col] = pd.to_numeric(out[col], errors="coerce")
    # Tushare stk_mins returns vol in shares (股) and amount in CNY (元).
    # Standard internal convention is hands (手, /100) and thousand CNY (千元, /1000).
    out["volume"] = _numeric_column(out, "vol", "volume").fillna(0.0) / 100.0
    out["amount"] = _numeric_column(out, "amount").fillna(0.0) / 1000.0
    out = out.dropna(subset=["date", "open", "high", "low", "close"])
    if start_date is not None:
        out = out[out["date"].dt.date >= start_date]
    if end_date is not None:
        out = out[out["date"].dt.date <= end_date]
    if out.empty:
        return _empty_minute_frame(), None
    out["date"] = out["date"].astype("datetime64[ms]")
    out = (
        out[STANDARD_MINUTE_BAR_COLUMNS]
        .drop_duplicates(subset=["date", "asset"], keep="last")
        .sort_values("date")
        .reset_index(drop=True)
    )
    return out, None


_normalize_tushare_minute_frame = normalize_tushare_minute_frame


def _pro_client_for_token(token: str) -> Any:
    """Build an SDK client from one exact credential snapshot (no global token)."""
    normalized = str(token or "").strip()
    if normalized:
        return ts.pro_api(token=normalized, timeout=30)
    return ts.pro_api(timeout=30)


def _resolve_pro_client(pro: Any | None) -> Any:
    """Return the given client or one built from the current stored token."""
    if pro is not None:
        return pro
    token = str(get_tushare_token() or "").strip()
    return _pro_client_for_token(token)


def _client_for_request(pro: Any | None, token_snapshot: str | None) -> Any:
    """Build the client from the caller's snapshot when one was supplied.

    The aggregator reads the token once, fingerprints it and passes it here, so
    the request and the recorded denial share one read.  An injected client or
    a replaced ``_resolve_pro_client`` still wins, keeping test/embedder hooks.
    """
    if pro is not None:
        return pro
    if token_snapshot is None:
        return _resolve_pro_client(None)
    return _pro_client_for_token(token_snapshot)


def _fetch_minute_chunk(
    pro: Any,
    asset: str,
    freq: str,
    chunk_start: datetime.date,
    chunk_end: datetime.date,
    errors: ErrorRecord,
) -> tuple[pd.DataFrame | None, bool]:
    """Fetch one date chunk, returning ``(normalized_frame, stop_batch)``."""
    try:
        raw = call_with_rate_limit_retry(
            partial(
                pro.stk_mins,
                ts_code=asset,
                freq=freq,
                start_date=f"{chunk_start.isoformat()} 09:00:00",
                end_date=f"{chunk_end.isoformat()} 15:30:00",
            ),
            pacer=_MINUTE_PACER,
            label="stk_mins",
            # A minute rejection falls back to BaoStock instead of blocking the
            # whole backfill on one-minute Tushare cooldowns.
            attempts=1,
        )
    except Exception as exc:
        if classify_source_error(exc) is DataSourceErrorKind.AUTH_ERROR:
            message = describe_source_error("stk_mins", exc)
            stop = True
        elif any(word in str(exc).casefold() for word in _DAILY_TRIAL_WORDS):
            message = SourceErrorMessage(
                "stk_mins 每日免费试用次数已达上限，未开通正式历史分钟权限",
                DataSourceErrorKind.QUOTA_EXHAUSTED,
            )
            stop = True
        else:
            message = describe_source_error("stk_mins", exc)
            stop = fatal_for_batch(exc)
        logger.warning(
            "stk_mins {} {}~{} 请求失败（{}）",
            asset,
            chunk_start,
            chunk_end,
            message.kind.value,
        )
        errors.append(["stk_mins", asset, message])
        return None, stop
    if raw is None or raw.empty:
        return None, False
    normalized, field_error = normalize_tushare_minute_frame(
        raw, asset, start_date=chunk_start, end_date=chunk_end
    )
    if field_error is not None:
        errors.append(["stk_mins", asset, field_error])
        return None, False
    return (normalized if not normalized.empty else None), False


def _collect_chunks(
    client: Any,
    asset: str,
    freq: str,
    start_date: datetime.date,
    end_date: datetime.date,
    period_str: str,
    errors: ErrorRecord,
) -> list[pd.DataFrame]:
    """Fetch every date chunk, stopping early on a batch-fatal error."""
    frames: list[pd.DataFrame] = []
    for chunk_start, chunk_end in _date_chunks(start_date, end_date, _CHUNK_DAYS[period_str]):
        chunk_frame, stop = _fetch_minute_chunk(client, asset, freq, chunk_start, chunk_end, errors)
        if chunk_frame is not None:
            frames.append(chunk_frame)
        if stop:
            break
    return frames


def fetch_tushare_minute_bars(
    asset: str,
    start_date: datetime.date | None = None,
    end_date: datetime.date | None = None,
    period: str = "30",
    count: int = 100000,
    *,
    pro: Any | None = None,
    token_snapshot: str | None = None,
) -> tuple[pd.DataFrame, ErrorRecord]:
    """Fetch historical minute bars via Tushare Pro ``stk_mins``.

    ``token_snapshot`` is the credential the caller already fingerprinted.  It
    is used to build the client so the request and the caller's denial record
    derive from one read; passing ``pro`` skips token resolution entirely.
    """
    period_str = str(period or "30").strip().lower().removesuffix("min")
    if period_str not in _CHUNK_DAYS:
        raise ValueError(f"Tushare 分钟周期仅支持 5/15/30/60，收到: {period}")
    if start_date is None or end_date is None:
        return (
            _empty_minute_frame(),
            [["stk_mins", asset, "Tushare 分钟线需要 start_date/end_date"]],
        )
    if start_date > end_date:
        return _empty_minute_frame(), []

    errors: ErrorRecord = []
    frames = _collect_chunks(
        _client_for_request(pro, token_snapshot),
        asset,
        f"{period_str}min",
        start_date,
        end_date,
        period_str,
        errors,
    )
    if not frames:
        return _empty_minute_frame(), errors
    combined = (
        pd.concat(frames, ignore_index=True)
        .drop_duplicates(subset=["date", "asset"], keep="last")
        .sort_values("date")
    )
    if count and int(count) > 0:
        combined = combined.tail(int(count))
    return combined[STANDARD_MINUTE_BAR_COLUMNS].reset_index(drop=True), errors


_REQUIRED_SUSPEND_COLUMNS = {"ts_code", "trade_date", "suspend_type", "suspend_timing"}
_EMPTY_TRADING_STATUS = ("date", "tradestatus")


def _empty_trading_status() -> pd.DataFrame:
    return pd.DataFrame(columns=list(_EMPTY_TRADING_STATUS))


def _full_day_suspensions(frame: pd.DataFrame, asset: str) -> set[datetime.date]:
    """Validate a ``suspend_d`` response before trusting any row as a full-day stop.

    Only rows for the *requested* security whose ``suspend_type`` is ``S`` and
    whose ``suspend_timing`` is empty describe a whole-day suspension.  A
    missing timing column, a different security or a resume (``R``) row is
    contradictory evidence: rather than persisting it as "no need to refetch",
    the caller gets no suspension days and the missing sessions stay pending.
    """
    target_code = str(asset).strip().upper()
    matched = frame[
        (frame["ts_code"].fillna("").astype(str).str.strip().str.upper() == target_code)
        & (frame["suspend_type"].fillna("").astype(str).str.strip().str.upper() == "S")
        & (frame["suspend_timing"].fillna("").astype(str).str.strip() == "")
    ]
    if matched.empty:
        return set()
    parsed = pd.to_datetime(matched["trade_date"], format="%Y%m%d", errors="coerce").dropna()
    return set(parsed.dt.date)


def fetch_tushare_trading_status(
    asset: str,
    start_date: datetime.date,
    end_date: datetime.date,
    *,
    pro: Any | None = None,
) -> pd.DataFrame:
    """Return explicit full-day suspension rows (``date``, ``tradestatus``) from ``suspend_d``.

    Evidence is positive only: a response that lacks the timing column, names a
    different security, or carries a resume/partial row yields an empty frame so
    the missing sessions are retried instead of being persisted as suspended.
    """
    client = _resolve_pro_client(pro)
    try:
        frame = call_with_rate_limit_retry(
            partial(
                client.suspend_d,
                ts_code=asset,
                start_date=start_date.strftime("%Y%m%d"),
                end_date=end_date.strftime("%Y%m%d"),
                suspend_type="S",
                fields="ts_code,trade_date,suspend_timing,suspend_type",
            ),
            pacer=_MINUTE_PACER,
            label="suspend_d",
        )
    except Exception as exc:
        raise_if_auth_exception("suspend_d", exc)
        return _empty_trading_status()

    if frame is None or frame.empty or not _REQUIRED_SUSPEND_COLUMNS.issubset(frame.columns):
        return _empty_trading_status()
    dates = sorted(
        day for day in _full_day_suspensions(frame, asset) if start_date <= day <= end_date
    )
    rows = [{"date": day, "tradestatus": "0"} for day in dates]
    return pd.DataFrame(rows, columns=list(_EMPTY_TRADING_STATUS))


__all__ = [
    "TUSHARE_MINUTE_REQUEST_COLUMNS",
    "TUSHARE_MINUTE_REQUIRED_COLUMNS",
    "fetch_tushare_minute_bars",
    "fetch_tushare_trading_status",
    "normalize_tushare_minute_frame",
]
