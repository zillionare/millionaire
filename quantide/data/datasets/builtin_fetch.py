"""Vendor calls behind the built-in providers, with classified errors.

Every failure is mapped onto the shared provider error taxonomy so "no
permission" never looks like "no data" and a throttle is not a schema bug.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from functools import partial
from typing import Any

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
    ts.set_token(token)
    return ts.pro_api()


def _per_asset(assets: tuple[str, ...], call: Callable[[str], Any]) -> pl.DataFrame:
    """Call a per-asset vendor endpoint and stack the frames."""
    frames = [_guard(partial(call, asset)) for asset in assets]
    return pl.concat(frames, how="diagonal_relaxed") if frames else pl.DataFrame()


def _require_assets(request: DatasetRequest, dataset: str) -> tuple[str, ...]:
    assets = tuple(request.assets or ())
    if not assets:
        raise SchemaMismatchError(f"{dataset} 需要显式 assets，避免全市场抓取")
    return assets


def _range(request: DatasetRequest) -> tuple[str, str]:
    start = (request.start or "1990-12-19").replace("-", "")
    end = (request.end or dt.date.today().isoformat()).replace("-", "")
    return start, end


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
    start, end = _range(request)
    assets = _require_assets(request, "bars:1d")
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
    start, end = _range(request)
    assets = _require_assets(request, "limit_price")
    return _per_asset(
        assets, lambda asset: pro.stk_limit(ts_code=asset, start_date=start, end_date=end)
    )


def fetch_tushare_adjust(request: DatasetRequest) -> pl.DataFrame:
    """Fetch ``adj_factor`` for the requested assets and window."""
    pro = _pro()
    start, end = _range(request)
    assets = _require_assets(request, "adj_factor")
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


def fetch_baostock_minute(request: DatasetRequest, *, asset: str) -> pl.DataFrame:
    """Fetch 30-minute bars from BaoStock for one asset."""
    import baostock as bs

    from quantide.data.datasets.builtin import bao_stock_code

    login = bs.login()
    if login.error_code != "0":
        raise classify_vendor_error(Exception(login.error_msg))
    rows: list[list[str]] = []
    fields = "date,time,open,high,low,close,volume,amount"
    try:
        result = bs.query_history_k_data_plus(
            bao_stock_code(asset),
            fields,
            start_date=request.start or "2020-01-02",
            end_date=request.end or dt.date.today().isoformat(),
            frequency="30",
            adjustflag="3",
        )
        if result.error_code != "0":
            raise classify_vendor_error(Exception(result.error_msg))
        while result.next():
            rows.append(result.get_row_data())
    finally:
        bs.logout()
    if not rows:
        raise EmptyResponseError("BaoStock 未返回 30 分钟数据")
    return pl.DataFrame(rows, schema=fields.split(","), orient="row")
