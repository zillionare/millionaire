"""Tushare 数据获取

提供从 Tushare 获取股票数据的功能。
"""

import datetime
from collections.abc import Callable, Iterable
from functools import partial
from typing import Any, cast

import pandas as pd
import tushare as ts
from loguru import logger

from quantide.config.settings import get_tushare_token
from quantide.core.bar_schema import STANDARD_INDEX_BAR_COLUMNS
from quantide.core.message import msg_hub
from quantide.core.ports.data_fetcher import ErrorRecord
from quantide.data.fetchers.budget import (
    NoQuotaBudget,
    describe_source_error,
    empty_source_message,
    fatal_for_batch,
)
from quantide.data.fetchers.tushare_history import canonical_history, check_adjustments
from quantide.data.fetchers.tushare_quota import (
    RequestPacer,
    call_with_rate_limit_retry,
)

_TUSHARE_BUDGET = NoQuotaBudget("tushare")

#: One process-wide pacer shared by every per-date Tushare endpoint.  Each
#: interface has its own quota, so a single conservative rate stays valid for
#: all of them while keeping multi-year backfills below the published ceiling.
_PACER = RequestPacer()


def _ensure_tushare_token() -> str:
    token = str(get_tushare_token() or "").strip()
    if not token:
        from quantide.data.datasets.errors import InvalidCredentialError

        raise InvalidCredentialError("未配置 Tushare token")
    return token


def _record_failure(
    errors: ErrorRecord,
    func_name: str,
    identifier: str | datetime.date,
    error: BaseException,
) -> bool:
    """Record a safe summary and report whether the batch should stop."""
    message = describe_source_error(func_name, error)
    logger.warning("{} {} 请求失败（{}）", func_name, identifier, message.kind.value)
    errors.append([func_name, identifier, message])
    return fatal_for_batch(error)


def _record_empty(errors: ErrorRecord, func_name: str, identifier: str | datetime.date) -> None:
    errors.append([func_name, identifier, empty_source_message(func_name, identifier)])


def _fetch_st_date(
    pro: Any,
    date: datetime.date,
    errors: ErrorRecord,
) -> tuple[pd.DataFrame, bool]:
    """Fetch one ST date, returning the frame and whether to stop the batch."""
    try:
        frame = call_with_rate_limit_retry(
            partial(
                pro.stock_st,
                trade_date=date.strftime("%Y%m%d"),
                fields="trade_date,ts_code,name,type,type_name",
            ),
            pacer=_PACER,
            label="stock_st",
        )
    except Exception as exc:
        return pd.DataFrame(), _record_failure(errors, "stock_st", date, exc)
    if frame is None or len(frame) == 0:
        _record_empty(errors, "stock_st", date)
        return pd.DataFrame(), False
    return frame, False


class TushareDataFetcher:
    """符合标准端口的数据源适配器."""

    source_name = "tushare"

    def budget(self) -> NoQuotaBudget:
        return _TUSHARE_BUDGET

    def fetch_calendar(self, epoch: datetime.date) -> pd.DataFrame:
        return fetch_calendar(epoch)

    def fetch_stock_list(self) -> pd.DataFrame | None:
        return fetch_stock_list()

    def fetch_adjust_factor(
        self, dates: Iterable[datetime.date] | datetime.date
    ) -> tuple[pd.DataFrame, ErrorRecord]:
        return fetch_adjust_factor(dates)

    def fetch_bars(
        self, dates: Iterable[datetime.date] | datetime.date
    ) -> tuple[pd.DataFrame, ErrorRecord]:
        return fetch_bars(dates)

    def fetch_limit_price(
        self, dates: Iterable[datetime.date] | datetime.date
    ) -> tuple[pd.DataFrame, ErrorRecord]:
        return fetch_limit_price(dates)

    def fetch_st_info(
        self, dates: Iterable[datetime.date] | datetime.date
    ) -> tuple[pd.DataFrame, ErrorRecord]:
        return fetch_st_info(dates)

    def fetch_bars_ext(
        self,
        dates: Iterable[datetime.date] | datetime.date,
        phase_callback: Callable[[str], None] | None = None,
    ) -> tuple[pd.DataFrame, ErrorRecord]:
        return fetch_bars_ext(dates, phase_callback=phase_callback)

    def fetch_daily_basic(
        self,
        dates: Iterable[datetime.date] | datetime.date,
    ) -> tuple[pd.DataFrame, ErrorRecord]:
        return fetch_daily_basic(dates)

    def fetch_index_bars(
        self,
        index_codes: Iterable[str] | str,
        start_date: datetime.date,
        end_date: datetime.date,
    ) -> tuple[pd.DataFrame, ErrorRecord]:
        return fetch_index_bars(index_codes, start_date, end_date)

    def fetch_index_weights(
        self,
        index_codes: Iterable[str] | str,
        snapshot_dates: Iterable[datetime.date],
    ) -> tuple[pd.DataFrame, ErrorRecord]:
        return fetch_index_weights(index_codes, snapshot_dates)

    def fetch_minute_bars(
        self,
        asset: str,
        start_date: datetime.date | None = None,
        end_date: datetime.date | None = None,
        period: str = "30",
        count: int = 100000,
        *,
        token_snapshot: str | None = None,
    ) -> tuple[pd.DataFrame, ErrorRecord]:
        from quantide.data.fetchers.tushare_minute import fetch_tushare_minute_bars

        return fetch_tushare_minute_bars(
            asset,
            start_date=start_date,
            end_date=end_date,
            period=period,
            count=count,
            token_snapshot=token_snapshot,
        )

    def fetch_trading_status(
        self,
        asset: str,
        start_date: datetime.date,
        end_date: datetime.date,
    ) -> pd.DataFrame:
        from quantide.data.fetchers.tushare_minute import fetch_tushare_trading_status

        return fetch_tushare_trading_status(asset, start_date, end_date)


def _fetch_by_dates(
    func_name: str, dates: Iterable[datetime.date] | datetime.date, **kwargs: Any
) -> tuple[pd.DataFrame, ErrorRecord]:
    """按日期获取数据

    Args:
        func_name: API函数名称
        dates: 日期列表或单个日期
        **kwargs: 传递给API的参数

    Returns:
        数据和错误信息
    """
    pro = ts.pro_api(token=_ensure_tushare_token())
    func = getattr(pro, func_name)

    if isinstance(dates, datetime.date):
        dates = [dates]

    fields = kwargs.pop("fields", None)
    _rename_as = kwargs.pop("rename_as", {})
    all_data = []
    errors: ErrorRecord = []

    for date in dates:
        try:
            df = call_with_rate_limit_retry(
                partial(
                    func,
                    trade_date=date.strftime("%Y%m%d"),
                    fields=fields,
                    **kwargs,
                ),
                pacer=_PACER,
                label=func_name,
            )
        except Exception as exc:
            if _record_failure(errors, func_name, date, exc):
                break
            continue

        if df is None or len(df) == 0:
            _record_empty(errors, func_name, date)
        else:
            all_data.append(df)

    return _combine_dates(all_data, fields, _rename_as), errors


def _combine_dates(
    frames: list[pd.DataFrame], fields: str | None, rename: dict[str, str]
) -> pd.DataFrame:
    """Preserve the endpoint schema even when the vendor returned a columnless frame."""
    columns = [name.strip() for name in fields.split(",")] if fields else list(rename)
    result = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=columns)
    if fields:
        result = result[columns]
    result = result.rename(columns=rename)
    if result.empty and "date" not in result:
        return result

    result["date"] = pd.to_datetime(result["date"], format="%Y%m%d").astype("datetime64[ms]")
    return result.sort_values(by="date")


def fetch_calendar(epoch: datetime.date) -> pd.DataFrame:
    """从tushare获取交易日历，并保存到SQLite数据库

    Returns:
        包含交易日历的DataFrame
    """
    logger.info(f"获取从 {epoch} 起的交易日历")

    pro = ts.pro_api(token=_ensure_tushare_token())

    # 获取交易日历数据
    df = cast(
        pd.DataFrame | None, pro.trade_cal(exchange="SSE", start_date=epoch.strftime("%Y%m%d"))
    )

    if df is None or len(df) == 0:
        logger.warning("没有获取到交易日历数据")
        return pd.DataFrame()

    # 转换日期格式
    df["date"] = pd.to_datetime(df["cal_date"], format="%Y%m%d").dt.date
    df["prev"] = pd.to_datetime(df["pretrade_date"], format="%Y%m%d").dt.date

    df = df.sort_values("date").set_index("date")
    return df[["is_open", "prev"]]


def fetch_fina_audit(start: datetime.date, end: datetime.date) -> pd.DataFrame | None:
    """
    通过 tushare 接口，获取财务审计意见数据。

    Args:
        start: 开始日期 (基于公告日期 ann_date)
        end: 结束日期 (基于公告日期 ann_date)

    Returns:
        DataFrame: 包含审计意见等数据的DataFrame，如果无数据则返回None
    """
    pro = ts.pro_api(token=_ensure_tushare_token())
    all_data: list[pd.DataFrame] = []

    df = cast(pd.DataFrame | None, pro.daily_basic())
    if df is None:
        logger.warning(f"在 {start} 到 {end} 之间，没有获取到任何财务审计意见数据")
        return None

    securities = df["ts_code"].tolist()

    for sec in securities:
        df = cast(
            pd.DataFrame | None,
            call_with_rate_limit_retry(
                partial(
                    pro.fina_audit,
                    ts_code=sec,
                    start_date=start.strftime("%Y%m%d"),
                    end_date=end.strftime("%Y%m%d"),
                ),
                pacer=_PACER,
                label="fina_audit",
            ),
        )
        if df is not None and len(df) > 0:
            all_data.append(df)

    if len(all_data) == 0:
        logger.warning(f"在 {start} 到 {end} 之间，没有获取到任何财务审计意见数据")
        return None

    df = pd.concat(all_data, ignore_index=True)
    df = df.rename(columns={"end_date": "date", "ts_code": "asset"})

    df["date"] = pd.to_datetime(df["date"], format="%Y%m%d").astype("datetime64[ms]")
    return df


def fetch_dividend(start: datetime.date, end: datetime.date) -> pd.DataFrame:
    """
    通过 tushare 接口，获取分红送股数据。

    Args:
        start: 开始日期 (基于除权除息日期 ex_date)
        end: 结束日期 (基于除权除息日期 ex_date)

    Returns:
        包含股息率等数据的DataFrame
    """
    pro = ts.pro_api(token=_ensure_tushare_token())
    cols = "ts_code,trade_date,dv_ttm,total_mv,turnover_rate,pe_ttm"
    dfs: list[pd.DataFrame] = []
    for dt in pd.bdate_range(start, end):
        dtstr = dt.strftime("%Y%m%d")
        df = cast(
            pd.DataFrame | None,
            call_with_rate_limit_retry(
                partial(pro.daily_basic, trade_date=dtstr, fields=cols),
                pacer=_PACER,
                label="daily_basic",
            ),
        )
        if df is not None and len(df) > 0:
            dfs.append(df)

    # 如果没有获取到任何数据，返回空的DataFrame
    if not dfs:
        return pd.DataFrame(
            columns=[
                "ts_code",
                "trade_date",
                "dv_ttm",
                "total_mv",
                "turnover_rate",
                "pe_ttm",
            ]
        )

    df = pd.concat(dfs)
    df = df.rename(columns={"trade_date": "date", "ts_code": "asset"})

    if not pd.api.types.is_datetime64_any_dtype(df["date"]):
        df["date"] = pd.to_datetime(df["date"], format="%Y%m%d").astype("datetime64[ms]")

    return df


def fetch_daily_basic(
    dates: Iterable[datetime.date] | datetime.date,
) -> tuple[pd.DataFrame, ErrorRecord]:
    """Fetch point-in-time market capitalization for universe filtering.

    Tushare returns ``total_mv`` / ``circ_mv`` in 10k CNY.  The values are kept
    in their original unit because the strategy only uses cross-sectional
    ranks.
    """
    pro = ts.pro_api(token=_ensure_tushare_token())
    fields = "ts_code,trade_date,total_mv,circ_mv"

    if isinstance(dates, datetime.date):
        dates = [dates]
    dates = list(dates)

    frames: list[pd.DataFrame] = []
    errors: ErrorRecord = []
    for index, date in enumerate(dates, start=1):
        try:
            df = call_with_rate_limit_retry(
                partial(
                    pro.daily_basic,
                    trade_date=date.strftime("%Y%m%d"),
                    fields=fields,
                ),
                pacer=_PACER,
                label="daily_basic",
            )
        except Exception as exc:
            if _record_failure(errors, "daily_basic", date, exc):
                break
            continue

        if df is None or len(df) == 0:
            _record_empty(errors, "daily_basic", date)
            continue

        frames.append(df)
        if index % 50 == 0 or index == len(dates):
            logger.info("daily_basic progress {}/{}", index, len(dates))

    if not frames:
        return (
            pd.DataFrame(columns=["asset", "date", "total_mv", "circ_mv"]),
            errors,
        )

    result = pd.concat(frames, ignore_index=True)
    result = result.rename(columns={"ts_code": "asset", "trade_date": "date"})
    result["date"] = pd.to_datetime(result["date"], format="%Y%m%d").dt.date
    result["total_mv"] = pd.to_numeric(result["total_mv"], errors="coerce")
    result["circ_mv"] = pd.to_numeric(result["circ_mv"], errors="coerce")
    result = result[["asset", "date", "total_mv", "circ_mv"]]
    return canonical_history(result, "daily_basic", errors), errors


def fetch_stock_list() -> pd.DataFrame | None:
    """
    获取股票列表

    Returns:
        pd.DataFrame: 股票列表数据
    """
    pro = ts.pro_api(token=_ensure_tushare_token())
    dfs: list[pd.DataFrame] = []
    for status in ("L", "D", "P"):
        df = cast(
            pd.DataFrame | None,
            pro.stock_basic(
                list_status=status,
                exchange="",
                fields="ts_code,name,cnspell,list_date,delist_date",
            ),
        )
        if df is not None and len(df) > 0:
            dfs.append(df)

    if not dfs:
        logger.warning("未获取到股票列表数据")
        return None

    df = pd.concat(dfs)
    cols = ["asset", "name", "pinyin", "list_date", "delist_date"]

    logger.info(f"获取股票列表成功，共 {len(df)} 条记录")
    df = df.rename(columns={"ts_code": "asset", "cnspell": "pinyin", "list_date": "list_date"})

    df["pinyin"] = df["pinyin"].str.upper()
    df["list_date"] = pd.to_datetime(df["list_date"]).dt.date
    df["delist_date"] = pd.to_datetime(df["delist_date"]).dt.date

    return df[cols]


def fetch_adjust_factor(
    dates: Iterable[datetime.date] | datetime.date,
) -> tuple[pd.DataFrame, ErrorRecord]:
    """获取指定交易日的复权因子

    因子以 adjust 字段返回
    """
    rename_as = {
        "trade_date": "date",
        "adj_factor": "adjust",
        "ts_code": "asset",
    }
    frame, errors = _fetch_by_dates("adj_factor", dates, rename_as=rename_as)
    return canonical_history(frame, "adj_factor", errors), errors


def fetch_bars(
    dates: Iterable[datetime.date] | datetime.date,
) -> tuple[pd.DataFrame, ErrorRecord]:
    """通过 tushare 接口，获取日线行情数据

    返回数据未复权，但包含了复权因子，因此可以增量获取叠加。返回数据为升序。

    Args:
        dates: 需要获取的交易日列表，允许不连续

    Returns:
        DataFrame: 包含date, asset, open,high,low,close,volume,amount
        Error: date, msg
    """
    fields = "trade_date,ts_code,open,high,low,close,vol,amount"
    rename_as = {"ts_code": "asset", "trade_date": "date", "vol": "volume"}

    # df = pd.merge(df, adj_factor, on=["ts_code", "trade_date"], how="inner")
    df, errors = _fetch_by_dates("daily", dates, fields=fields, rename_as=rename_as)
    if "volume" in df.columns:
        df["volume"] = pd.to_numeric(df["volume"], errors="coerce").astype("float64")
    return canonical_history(df, "daily", errors), errors


def _empty_st_info_frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "asset": pd.Series(dtype="object"),
            "date": pd.Series(dtype="datetime64[ms]"),
            "is_st": pd.Series(dtype="boolean"),
        }
    )


def fetch_limit_price(
    dates: Iterable[datetime.date] | datetime.date,
) -> tuple[pd.DataFrame, ErrorRecord]:
    """通过 tushare 接口，获取涨跌停价格数据

    Args:
        dates: 需要获取的交易日列表，允许不连续

    Returns:
        DataFrame: 包含date, asset, up_limit, down_limit
        Error: date, msg
    """
    if isinstance(dates, datetime.date):
        dates = [dates]

    dates = list(dates)
    valid_dates = [date for date in dates if date >= datetime.date(2007, 1, 1)]
    if not valid_dates:
        return (
            pd.DataFrame(
                {
                    "asset": pd.Series(dtype="object"),
                    "date": pd.Series(dtype="datetime64[ms]"),
                    "up_limit": pd.Series(dtype="float64"),
                    "down_limit": pd.Series(dtype="float64"),
                }
            ),
            [],
        )

    fields = "trade_date,ts_code,up_limit,down_limit"
    rename_as = {"ts_code": "asset", "trade_date": "date"}
    df, errors = _fetch_by_dates("stk_limit", valid_dates, fields=fields, rename_as=rename_as)
    if df.empty:
        return df, errors
    df = df[["asset", "date", "up_limit", "down_limit"]]
    return canonical_history(df, "stk_limit", errors), errors


def fetch_st_info(
    dates: Iterable[datetime.date] | datetime.date,
) -> tuple[pd.DataFrame, ErrorRecord]:
    """通过 tushare 接口，获取 ST 股票数据

    Args:
        dates: 需要获取的交易日列表，允许不连续

    Returns:
        DataFrame: 包含date, asset, is_st
        Error: date, msg
    """
    if isinstance(dates, datetime.date):
        dates = [dates]

    dates = list(dates)
    if not dates:
        return _empty_st_info_frame(), []

    valid_dates = [date for date in dates if date >= datetime.date(2016, 1, 1)]
    if not valid_dates:
        return _empty_st_info_frame(), []

    pro = ts.pro_api(token=_ensure_tushare_token())

    all_data = []
    errors: ErrorRecord = []

    for date in valid_dates:
        frame, should_stop = _fetch_st_date(pro, date, errors)
        all_data.append(frame)
        if should_stop:
            break

    if len(all_data) == 0:
        return _empty_st_info_frame(), errors

    df = pd.concat(all_data, ignore_index=True)
    df = df.rename(columns={"ts_code": "asset", "trade_date": "date"})

    if len(df) == 0:
        df = _empty_st_info_frame()
    else:
        df["date"] = pd.to_datetime(df["date"], format="%Y%m%d").astype("datetime64[ms]")
        df = df.sort_values(by=["date", "asset"]).reset_index(drop=True)
        # 接口仅返回当天为 ST 的资产，将这些行标记为 True
        df["is_st"] = pd.Series([True] * len(df), dtype="boolean")
        df = df[["asset", "date", "is_st"]]

    return canonical_history(df, "stock_st", errors), errors


def fetch_bars_ext(
    dates: Iterable[datetime.date] | datetime.date,
    phase_callback: Callable[[str], None] | None = None,
) -> tuple[pd.DataFrame, ErrorRecord]:
    """获取日线行情、ST 和涨跌停价

    返回的 dataframe 将包含以下字段：
        date, asset, open,high,low,close,volume,amount,adjust,is_st,up_limit,down_limit
    Args:
        dates (list[datetime.date] | datetime.date): 交易日

    Returns:
        tuple[pd.DataFrame, ErrorRecord]: 行情数据和错误信息
    """
    if not isinstance(dates, datetime.date):
        dates = list(dates)
    if phase_callback:
        phase_callback("bars")
    msg_hub.publish("fetch_data_progress", {"msg": "正在获取日线数据..."})
    bars, errors1 = fetch_bars(dates)

    if phase_callback:
        phase_callback("adjust")
    msg_hub.publish("fetch_data_progress", {"msg": "正在获取复权因子..."})
    adjust, errors2 = fetch_adjust_factor(dates)

    if phase_callback:
        phase_callback("limit")
    msg_hub.publish("fetch_data_progress", {"msg": "正在获取每日涨跌停限价信息..."})
    limit, errors3 = fetch_limit_price(dates)

    if phase_callback:
        phase_callback("st")
    msg_hub.publish("fetch_data_progress", {"msg": "正在获取 ST（特别处理） 信息..."})
    st, errors4 = fetch_st_info(dates)

    errors: ErrorRecord = []
    errors.extend(errors1)
    errors.extend(errors2)
    errors.extend(errors3)
    errors.extend(errors4)

    if len(bars) == 0:
        # 构造一个空的 DataFrame，包含所有需要的列
        df = pd.DataFrame(
            {
                "date": pd.Series([], dtype="datetime64[ms]"),
                "asset": pd.Series([], dtype="object"),
                "open": pd.Series([], dtype="float64"),
                "high": pd.Series([], dtype="float64"),
                "low": pd.Series([], dtype="float64"),
                "close": pd.Series([], dtype="float64"),
                "volume": pd.Series([], dtype="float64"),
                "amount": pd.Series([], dtype="float64"),
                "adjust": pd.Series([], dtype="float64"),
                "is_st": pd.Series([], dtype="boolean"),
                "up_limit": pd.Series([], dtype="float64"),
                "down_limit": pd.Series([], dtype="float64"),
            }
        )
        return df, errors

    # 合并数据
    df = bars.merge(adjust, on=["date", "asset"], how="left")
    df = df.merge(st, on=["date", "asset"], how="left")
    df = df.merge(limit, on=["date", "asset"], how="left")

    # 填充缺失值
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce").astype("float64")
    check_adjustments(df, errors)
    df["is_st"] = df["is_st"].fillna(False)  # ST默认False
    df["up_limit"] = df["up_limit"].fillna(0.0)  # 涨跌停价默认0
    df["down_limit"] = df["down_limit"].fillna(0.0)

    return df, errors


def get_sector_info() -> pd.DataFrame | None:
    """获取板块信息"""
    pro = ts.pro_api(token=_ensure_tushare_token())
    df = pro.index_basic(
        market="SSE",
        publisher="SW",
        category="SW",
        fields="ts_code,name,category",
    )
    return cast(pd.DataFrame | None, df)


def get_industry_info() -> pd.DataFrame | None:
    """获取行业信息"""
    pro = ts.pro_api(token=_ensure_tushare_token())
    df = pro.index_classify(src="SW")
    return cast(pd.DataFrame | None, df)


def fetch_index_bars(
    index_codes: Iterable[str] | str,
    start_date: datetime.date,
    end_date: datetime.date,
) -> tuple[pd.DataFrame, ErrorRecord]:
    """获取指数日线行情。

    字段：date, index_code, open, high, low, close, volume, amount

    Args:
        index_codes: 指数代码列表，如 ``000300.SH``。
        start_date: 起始日。
        end_date: 结束日。

    Returns:
        tuple[pd.DataFrame, ErrorRecord]: 行情数据与错误信息。
    """
    pro = ts.pro_api(token=_ensure_tushare_token())
    if isinstance(index_codes, str):
        index_codes = [index_codes]

    frames: list[pd.DataFrame] = []
    errors: ErrorRecord = []
    for code in index_codes:
        try:
            df = call_with_rate_limit_retry(
                partial(
                    pro.index_daily,
                    ts_code=code,
                    start_date=start_date.strftime("%Y%m%d"),
                    end_date=end_date.strftime("%Y%m%d"),
                ),
                pacer=_PACER,
                label="index_daily",
            )
        except Exception as exc:
            if _record_failure(errors, "index_daily", code, exc):
                break
            continue
        if df is None or len(df) == 0:
            continue
        df = df.rename(
            columns={
                "ts_code": "index_code",
                "trade_date": "date",
                "vol": "volume",
            }
        )
        df["date"] = pd.to_datetime(df["date"], format="%Y%m%d")
        frames.append(df)

    if not frames:
        return pd.DataFrame(), errors
    out = pd.concat(frames, ignore_index=True)
    keep = STANDARD_INDEX_BAR_COLUMNS
    for col in keep:
        if col not in out.columns:
            out[col] = pd.NA
    out = out[keep].sort_values(["date", "index_code"])
    return out.reset_index(drop=True), errors


def _fetch_index_weight(
    pro: Any,
    code: str,
    snapshot: datetime.date,
    errors: ErrorRecord,
) -> tuple[pd.DataFrame | None, bool]:
    """Fetch one index snapshot; return the frame and whether to stop."""
    try:
        frame = call_with_rate_limit_retry(
            partial(
                pro.index_weight,
                index_code=code,
                trade_date=snapshot.strftime("%Y%m%d"),
            ),
            pacer=_PACER,
            label="index_weight",
        )
    except Exception as exc:
        return None, _record_failure(errors, "index_weight", snapshot, exc)
    if frame is None or len(frame) == 0:
        return None, False
    frame = frame.rename(
        columns={
            "index_code": "index_code",
            "con_code": "con_code",
            "trade_date": "date",
        }
    )
    frame["date"] = pd.to_datetime(frame["date"], format="%Y%m%d")
    return frame, False


def _collect_index_weights(
    pro: Any,
    code: str,
    snapshots: Iterable[datetime.date],
    frames: list[pd.DataFrame],
    errors: ErrorRecord,
) -> bool:
    """Append one code's snapshots; return whether the whole batch must stop."""
    for snapshot in snapshots:
        frame, stop = _fetch_index_weight(pro, code, snapshot, errors)
        if frame is not None:
            frames.append(frame)
        if stop:
            return True
    return False


def fetch_index_weights(
    index_codes: Iterable[str] | str,
    snapshot_dates: Iterable[datetime.date],
) -> tuple[pd.DataFrame, ErrorRecord]:
    """按快照日逐期获取指数成分（Tushare index_weight）。

    **必须逐期调用**：``index_weight`` 的区间查询有 7000 行硬上限（滚动窗口），
    逐期用 ``trade_date`` 精确查询才不受该限制（实测沪深300 可回溯到 2010）。

    字段：date（快照日）, index_code, con_code, weight

    Args:
        index_codes: 指数代码列表。
        snapshot_dates: 快照日列表。

    Returns:
        tuple[pd.DataFrame, ErrorRecord]: 成分数据与错误信息。
    """
    pro = ts.pro_api(token=_ensure_tushare_token())
    if isinstance(index_codes, str):
        index_codes = [index_codes]

    frames: list[pd.DataFrame] = []
    errors: ErrorRecord = []
    for code in index_codes:
        if _collect_index_weights(pro, code, snapshot_dates, frames, errors):
            break

    if not frames:
        return pd.DataFrame(), errors
    out = pd.concat(frames, ignore_index=True)
    keep = ["date", "index_code", "con_code", "weight"]
    for col in keep:
        if col not in out.columns:
            out[col] = pd.NA
    out = out[keep].sort_values(["date", "index_code", "con_code"])
    return out.reset_index(drop=True), errors
