"""Built-in Tushare and BaoStock providers expressed as canonical mappings.

The mapping functions take a vendor frame and return a canonical frame; they are
pure so offline tests can replay recorded fixtures through the exact production
path.  The plugins below fetch from the vendor and then call the same mappers.
"""

from __future__ import annotations

from typing import Any

import polars as pl

from quantide.data.datasets.ports import DatasetCapability, DatasetRequest
from quantide.data.datasets.schema import (
    STATUS_OK,
    STATUS_UNPUBLISHED,
    DatasetId,
    empty_frame,
)

TUSHARE_CAPABILITIES: tuple[DatasetCapability, ...] = (
    DatasetCapability(
        dataset="calendar",
        markets=("SH", "SZ", "BJ"),
        start="2005-01-04",
        rate_limit="500 req/min",
        permission="trade_cal",
    ),
    DatasetCapability(
        dataset="security_list",
        markets=("SH", "SZ", "BJ"),
        start="1990-12-19",
        permission="stock_basic",
    ),
    DatasetCapability(
        dataset="bars:1d",
        markets=("SH", "SZ", "BJ"),
        interval="1d",
        start="1990-12-19",
        units={"volume": "hand", "amount": "thousand_cny"},
        permission="daily",
    ),
    DatasetCapability(
        dataset="st_status",
        markets=("SH", "SZ", "BJ"),
        start="2016-01-01",
        permission="stock_st",
    ),
    DatasetCapability(
        dataset="limit_price",
        markets=("SH", "SZ", "BJ"),
        start="2007-01-04",
        permission="stk_limit",
    ),
    DatasetCapability(
        dataset="adj_factor",
        markets=("SH", "SZ", "BJ"),
        start="1990-12-19",
        permission="adj_factor",
    ),
)

#: BaoStock covers SH/SZ only and has no authoritative limit price.
BAOSTOCK_CAPABILITIES: tuple[DatasetCapability, ...] = (
    DatasetCapability(
        dataset="bars:30m",
        markets=("SH", "SZ"),
        interval="30m",
        start="2020-01-02",
        units={"volume": "hand", "amount": "thousand_cny"},
        rate_limit="45000 req/day",
    ),
)


def _date_expr(column: str, fmt: str = "%Y%m%d") -> pl.Expr:
    return pl.col(column).cast(pl.Utf8).str.strptime(pl.Date, fmt, strict=False)


def _float(column: str) -> pl.Expr:
    return pl.col(column).cast(pl.Float64, strict=False)


def map_tushare_calendar(frame: pl.DataFrame) -> pl.DataFrame:
    """Map ``trade_cal`` rows to the canonical calendar schema."""
    if frame.is_empty():
        return empty_frame("calendar")
    mapped = frame.with_columns(
        _date_expr("cal_date").alias("date"),
        _date_expr("pretrade_date").alias("prev_trade_date"),
        (pl.col("is_open").cast(pl.Int8, strict=False) == 1).alias("is_open"),
    ).with_columns(
        # Tushare's calendar has no early-close metadata: record it as unknown
        # rather than inventing a 15:00 close.
        pl.lit(None, dtype=pl.Utf8).alias("close_time"),
        pl.lit(None, dtype=pl.Boolean).alias("is_early_close"),
        pl.lit(None, dtype=pl.Date).alias("next_trade_date"),
    )
    return mapped.select(list(empty_frame("calendar").columns)).sort(["exchange", "date"])


def _optional(
    frame: pl.DataFrame,
    source: str,
    dtype: pl.DataType | type[pl.DataType],
    fallback: Any = None,
) -> pl.Expr:
    """Select a vendor column when present, otherwise a typed NULL literal."""
    if source in frame.columns:
        return pl.col(source)
    return pl.lit(fallback, dtype=dtype)


def map_tushare_security_list(frame: pl.DataFrame) -> pl.DataFrame:
    """Map ``stock_basic`` rows to the canonical security list schema."""
    if frame.is_empty():
        return empty_frame("security_list")
    mapped = frame.with_columns(
        pl.col("ts_code").alias("asset"),
        pl.col("ts_code").str.split(".").list.last().alias("exchange"),
        pl.lit("stock").alias("sec_type"),
        _date_expr("list_date").alias("list_date"),
        pl.when(pl.col("delist_date").is_null() | (pl.col("delist_date") == ""))
        .then(None)
        .otherwise(_date_expr("delist_date"))
        .alias("delist_date"),
        _optional(frame, "list_status", pl.Utf8, "L").alias("list_status"),
        _optional(frame, "name", pl.Utf8).alias("name"),
        _optional(frame, "cnspell", pl.Utf8).str.to_uppercase().alias("pinyin"),
    )
    return (
        mapped.select(list(empty_frame("security_list").columns))
        .unique(subset=["asset"], keep="last")
        .sort("asset")
    )


def map_tushare_daily(frame: pl.DataFrame) -> pl.DataFrame:
    """Map ``daily`` rows (vol in lots, amount in kCNY) to canonical bars."""
    if frame.is_empty():
        return empty_frame("bars:1d")
    mapped = frame.with_columns(
        _date_expr("trade_date").alias("date"),
        pl.col("ts_code").alias("asset"),
        *[_float(name).alias(name) for name in ("open", "high", "low", "close")],
        _float("vol").alias("volume"),
        _float("amount").alias("amount"),
        pl.lit(None, dtype=pl.Float64).alias("adjust"),
        pl.lit(None, dtype=pl.Boolean).alias("is_st"),
        pl.lit(None, dtype=pl.Float64).alias("up_limit"),
        pl.lit(None, dtype=pl.Float64).alias("down_limit"),
    )
    return (
        mapped.select(list(empty_frame("bars:1d").columns))
        .unique(subset=["date", "asset"], keep="last")
        .sort(["date", "asset"])
    )


def map_tushare_st(frame: pl.DataFrame) -> pl.DataFrame:
    """Map ``stock_st`` rows: listed rows are ST, everything else is unknown."""
    if frame.is_empty():
        return empty_frame("st_status")
    mapped = frame.with_columns(
        _date_expr("trade_date").alias("date"),
        pl.col("ts_code").alias("asset"),
        pl.lit(True).alias("is_st"),
        pl.lit(STATUS_OK).alias("status"),
        pl.col("type_name").alias("reason")
        if "type_name" in frame.columns
        else pl.lit(None).alias("reason"),
        pl.lit(None, dtype=pl.Date).alias("effective_date"),
    )
    return (
        mapped.select(list(empty_frame("st_status").columns))
        .unique(subset=["date", "asset"], keep="last")
        .sort(["date", "asset"])
    )


def map_tushare_limit(frame: pl.DataFrame) -> pl.DataFrame:
    """Map ``stk_limit`` rows; missing values stay NULL with a reason."""
    if frame.is_empty():
        return empty_frame("limit_price")
    mapped = frame.with_columns(
        _date_expr("trade_date").alias("date"),
        pl.col("ts_code").alias("asset"),
        _float("up_limit").alias("up_limit"),
        _float("down_limit").alias("down_limit"),
        pl.lit("tushare.stk_limit").alias("source"),
    ).with_columns(
        pl.when(pl.col("up_limit").is_null() | pl.col("down_limit").is_null())
        .then(pl.lit(STATUS_UNPUBLISHED))
        .otherwise(pl.lit(STATUS_OK))
        .alias("status"),
        pl.lit(None, dtype=pl.Utf8).alias("limit_type"),
    )
    return (
        mapped.select(list(empty_frame("limit_price").columns))
        .unique(subset=["date", "asset"], keep="last")
        .sort(["date", "asset"])
    )


def map_tushare_adjust(frame: pl.DataFrame) -> pl.DataFrame:
    """Map ``adj_factor`` rows; a missing factor stays NULL, never 1.0."""
    if frame.is_empty():
        return empty_frame("adj_factor")
    mapped = frame.with_columns(
        _date_expr("trade_date").alias("date"),
        pl.col("ts_code").alias("asset"),
        _float("adj_factor").alias("adjust"),
        pl.lit("cumulative").alias("factor_type"),
        pl.lit(None, dtype=pl.Date).alias("anchor_date"),
    ).with_columns(
        pl.when(pl.col("adjust").is_null())
        .then(pl.lit(STATUS_UNPUBLISHED))
        .otherwise(pl.lit(STATUS_OK))
        .alias("status")
    )
    return (
        mapped.select(list(empty_frame("adj_factor").columns))
        .unique(subset=["date", "asset"], keep="last")
        .sort(["date", "asset"])
    )


def bao_stock_code(asset: str) -> str:
    """Convert ``600519.SH`` to BaoStock's ``sh.600519``."""
    number, suffix = asset.split(".", 1)
    return f"{suffix.lower()}.{number}"


def map_baostock_minute(frame: pl.DataFrame, *, asset: str, interval: str = "30m") -> pl.DataFrame:
    """Map BaoStock 30m rows: volume shares -> lots, amount CNY -> kCNY."""
    dataset: DatasetId = "bars:30m" if interval == "30m" else "bars:1d"
    if frame.is_empty():
        return empty_frame(dataset)
    # BaoStock's ``time`` is YYYYMMDDHHMMSSsss; the trailing milliseconds are
    # zero for 30m bars, so the first 14 digits carry the close timestamp.
    stamp = (
        pl.col("time")
        .cast(pl.Utf8)
        .str.slice(0, 14)
        .str.strptime(pl.Datetime("us"), "%Y%m%d%H%M%S", strict=False)
    )
    mapped = frame.with_columns(
        stamp.dt.replace_time_zone("Asia/Shanghai").alias("date"),
        pl.lit(asset).alias("asset"),
        *[_float(name).alias(name) for name in ("open", "high", "low", "close")],
        (_float("volume") / 100.0).alias("volume"),
        (_float("amount") / 1000.0).alias("amount"),
    )
    return (
        mapped.select(list(empty_frame(dataset).columns))
        .unique(subset=["date"], keep="last")
        .sort("date")
    )


class TushareProvider:
    """Built-in Tushare adapter exposing the seven dataset methods."""

    def read_calendar(self, request: DatasetRequest) -> pl.DataFrame:
        from quantide.data.datasets.builtin_fetch import fetch_tushare_calendar

        return map_tushare_calendar(fetch_tushare_calendar(request))

    def read_security_list(self, request: DatasetRequest) -> pl.DataFrame:
        from quantide.data.datasets.builtin_fetch import fetch_tushare_security_list

        return map_tushare_security_list(fetch_tushare_security_list(request))

    def read_bars_1d(self, request: DatasetRequest) -> pl.DataFrame:
        from quantide.data.datasets.builtin_fetch import fetch_tushare_bars

        return map_tushare_daily(fetch_tushare_bars(request))

    def read_adj_factor(self, request: DatasetRequest) -> pl.DataFrame:
        from quantide.data.datasets.builtin_fetch import fetch_tushare_adjust

        return map_tushare_adjust(fetch_tushare_adjust(request))

    def read_limit_price(self, request: DatasetRequest) -> pl.DataFrame:
        from quantide.data.datasets.builtin_fetch import fetch_tushare_limit

        return map_tushare_limit(fetch_tushare_limit(request))

    def read_bars_30m(self, request: DatasetRequest) -> pl.DataFrame:
        del request
        return empty_frame("bars:30m")

    def read_st_status(self, request: DatasetRequest) -> pl.DataFrame:
        from quantide.data.datasets.builtin_fetch import fetch_tushare_st

        return map_tushare_st(fetch_tushare_st(request))


class BaoStockProvider:
    """Built-in BaoStock adapter exposing the seven dataset methods."""

    def _not_provided(self, dataset: DatasetId) -> pl.DataFrame:
        return empty_frame(dataset)

    def read_calendar(self, request: DatasetRequest) -> pl.DataFrame:
        del request
        return self._not_provided("calendar")

    def read_security_list(self, request: DatasetRequest) -> pl.DataFrame:
        del request
        return self._not_provided("security_list")

    def read_bars_1d(self, request: DatasetRequest) -> pl.DataFrame:
        del request
        return self._not_provided("bars:1d")

    def read_adj_factor(self, request: DatasetRequest) -> pl.DataFrame:
        del request
        return self._not_provided("adj_factor")

    def read_limit_price(self, request: DatasetRequest) -> pl.DataFrame:
        del request
        return self._not_provided("limit_price")

    def read_bars_30m(self, request: DatasetRequest) -> pl.DataFrame:
        from quantide.data.datasets.builtin_fetch import fetch_baostock_minute
        from quantide.data.fetchers.baostock_minute import BaostockMinuteFetcher
        from quantide.data.fetchers.baostock_session import baostock_batch

        source = BaostockMinuteFetcher()
        with baostock_batch():
            frames = [
                map_baostock_minute(
                    fetch_baostock_minute(request, asset=asset, fetcher=source), asset=asset
                )
                for asset in request.assets
            ]
        return pl.concat(frames, how="diagonal_relaxed") if frames else empty_frame("bars:30m")

    def read_st_status(self, request: DatasetRequest) -> pl.DataFrame:
        del request
        return self._not_provided("st_status")


TUSHARE_PROVIDER = TushareProvider()
BAOSTOCK_PROVIDER = BaoStockProvider()
