"""Vendor calls behind the built-in providers, with classified errors.

Every failure is mapped onto the shared provider error taxonomy so "no
permission" never looks like "no data" and a throttle is not a schema bug.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, Any

import polars as pl

from quantide.data.datasets.errors import (
    EmptyResponseError,
    InvalidCredentialError,
    NetworkError,
    NoPermissionError,
    RateLimitedError,
    SchemaMismatchError,
)
from quantide.data.datasets.ports import DatasetRequest

if TYPE_CHECKING:
    from quantide.data.fetchers.baostock_minute import BaostockMinuteFetcher

_PERMISSION_MARKERS = ("没有接口", "权限", "积分", "not authorized", "permission")
_CREDENTIAL_MARKERS = ("token", "密钥", "无效", "invalid")
_RATE_MARKERS = ("频率", "每分钟", "最多访问", "rate", "too many")


def classify_vendor_error(exc: BaseException) -> Exception:
    """Map a vendor exception onto the provider error taxonomy."""
    text = str(exc).lower()
    if any(marker.lower() in text for marker in _PERMISSION_MARKERS):
        return NoPermissionError(str(exc))
    if any(marker in text for marker in _CREDENTIAL_MARKERS):
        return InvalidCredentialError(str(exc))
    if any(marker.lower() in text for marker in _RATE_MARKERS):
        return RateLimitedError(str(exc))
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return NetworkError(str(exc))
    return SchemaMismatchError(f"{type(exc).__name__}: {exc}")


def _pro() -> Any:
    import tushare as ts

    from quantide.config.settings import get_tushare_token

    token = str(get_tushare_token() or "").strip()
    if not token:
        raise InvalidCredentialError("未配置 Tushare token")
    return ts.pro_api(token=token)


def _per_asset(assets: tuple[str, ...], call: Callable[[str], Any]) -> pl.DataFrame:
    """Call a per-asset vendor endpoint and stack the frames."""
    frames = []
    for asset in assets:
        frame = _guard(partial(call, asset))
        if not frame.is_empty():
            frames.append(frame)
    return pl.concat(frames, how="diagonal_relaxed") if frames else pl.DataFrame()


def _per_trade_date(
    start: str,
    end: str,
    call: Callable[[str], Any],
) -> pl.DataFrame:
    """Call a full-market endpoint one bounded calendar day at a time."""
    frames = []
    current = dt.date.fromisoformat(start)
    last = dt.date.fromisoformat(end)
    while current <= last:
        frame = _guard(partial(call, current.strftime("%Y%m%d")))
        if not frame.is_empty():
            frames.append(frame)
        current += dt.timedelta(days=1)
    return pl.concat(frames, how="diagonal_relaxed") if frames else pl.DataFrame()


def _range(request: DatasetRequest) -> tuple[str, str]:
    start = (request.start or "1990-12-19").replace("-", "")
    end = (request.end or dt.date.today().isoformat()).replace("-", "")
    return start, end


def _bounded_range(request: DatasetRequest, dataset: str) -> tuple[str, str]:
    """Require explicit bounds before issuing a full-market historical read."""
    if not request.start or not request.end:
        raise SchemaMismatchError(f"{dataset} 全市场读取需要明确 start 和 end")
    return _range(request)


def _guard(call: Callable[[], Any]) -> pl.DataFrame:
    try:
        frame = call()
    except Exception as exc:  # vendor raises bare Exception
        raise classify_vendor_error(exc) from exc
    if frame is None:
        raise EmptyResponseError("供应商返回空响应")
    converted: pl.DataFrame = pl.from_pandas(frame.reset_index(drop=True))
    return converted


def fetch_tushare_calendar(request: DatasetRequest) -> pl.DataFrame:
    """Fetch ``trade_cal`` for every requested exchange."""
    from quantide.data.datasets.schema import exchange_for_market

    pro = _pro()
    start, end = _range(request)
    markets = request.markets or ("SH", "SZ", "BJ")

    def call(exchange: str) -> Any:
        return pro.trade_cal(exchange=exchange, start_date=start, end_date=end)

    return _per_asset(tuple(exchange_for_market(market) for market in markets), call)


def fetch_tushare_security_list(request: DatasetRequest) -> pl.DataFrame:
    """Fetch every listing status so delisted names stay visible."""
    pro = _pro()

    def call(status: str) -> Any:
        return pro.stock_basic(
            list_status=status,
            exchange="",
            fields="ts_code,name,cnspell,list_date,delist_date",
        )

    frames = [
        _guard(partial(call, status)).with_columns(pl.lit(status).alias("list_status"))
        for status in ("L", "D", "P")
    ]
    combined = pl.concat(frames, how="diagonal_relaxed")
    if request.markets:
        combined = combined.filter(
            pl.col("ts_code").str.split(".").list.last().is_in(list(request.markets))
        )
    return combined


def fetch_tushare_bars(request: DatasetRequest) -> pl.DataFrame:
    """Fetch ``daily`` bars for the requested assets and window."""
    pro = _pro()
    assets = tuple(request.assets or ())
    if not assets:
        start, end = _bounded_range(request, "bars:1d")
        return _per_trade_date(
            start,
            end,
            lambda day: pro.daily(trade_date=day),
        )
    start, end = _range(request)
    return _per_asset(
        assets, lambda asset: pro.daily(ts_code=asset, start_date=start, end_date=end)
    )


def fetch_tushare_st(request: DatasetRequest) -> pl.DataFrame:
    """Fetch ``stock_st`` for the requested dates."""
    pro = _pro()
    return _per_asset(tuple(_dates(request)), lambda day: pro.stock_st(trade_date=day))


def fetch_tushare_limit(request: DatasetRequest) -> pl.DataFrame:
    """Fetch ``stk_limit`` for the requested assets and window."""
    pro = _pro()
    assets = tuple(request.assets or ())
    if not assets:
        start, end = _bounded_range(request, "limit_price")
        return _per_trade_date(
            start,
            end,
            lambda day: pro.stk_limit(trade_date=day),
        )
    start, end = _range(request)
    return _per_asset(
        assets, lambda asset: pro.stk_limit(ts_code=asset, start_date=start, end_date=end)
    )


def fetch_tushare_adjust(request: DatasetRequest) -> pl.DataFrame:
    """Fetch ``adj_factor`` for the requested assets and window."""
    pro = _pro()
    assets = tuple(request.assets or ())
    if not assets:
        start, end = _bounded_range(request, "adj_factor")
        return _per_trade_date(
            start,
            end,
            lambda day: pro.adj_factor(trade_date=day),
        )
    start, end = _range(request)
    return _per_asset(
        assets, lambda asset: pro.adj_factor(ts_code=asset, start_date=start, end_date=end)
    )


def _dates(request: DatasetRequest) -> list[str]:
    start = request.start or dt.date.today().isoformat()
    end = request.end or start
    first = dt.date.fromisoformat(start)
    last = dt.date.fromisoformat(end)
    days = []
    current = first
    while current <= last:
        days.append(current.strftime("%Y%m%d"))
        current += dt.timedelta(days=1)
    return days


def fetch_baostock_minute(
    request: DatasetRequest, *, asset: str, fetcher: BaostockMinuteFetcher | None = None
) -> pl.DataFrame:
    """Use the same socket, pacing and quota as background downloads."""
    from quantide.core.market_time import market_today
    from quantide.data.fetchers.baostock_minute import BaostockMinuteFetcher, BaostockThrottledError

    source = fetcher or BaostockMinuteFetcher()
    try:
        rows = source.fetch_minute_bars(
            asset,
            dt.date.fromisoformat(request.start or "2020-01-02"),
            dt.date.fromisoformat(request.end) if request.end else market_today(),
        )
    except BaostockThrottledError as exc:
        if any(marker in str(exc) for marker in ("黑名单", "预算", "频率")):
            raise RateLimitedError(str(exc)) from exc
        if "网络" in str(exc):
            raise NetworkError(str(exc)) from exc
        raise classify_vendor_error(exc) from exc
    if rows.empty:
        raise EmptyResponseError("BaoStock 未返回 30 分钟数据")
    return pl.from_pandas(
        rows[["date", "time", "open", "high", "low", "close", "volume", "amount"]]
    )
