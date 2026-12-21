import datetime
from collections.abc import Callable
from pathlib import Path
from typing import Literal, overload

import pandas as pd
import polars as pl
from loguru import logger

from quantide.config.settings import get_timezone
from quantide.core.enums import FrameType
from quantide.core.ports import HistoricalDataFetcherPort
from quantide.core.ports.data_fetcher import ErrorRecord
from quantide.core.singleton import singleton
from quantide.data.datasets.schema import DAILY_STORAGE_SCHEMA
from quantide.data.fetchers.registry import get_data_fetcher
from quantide.data.helper import hfq_adjustment, qfq_adjustment
from quantide.data.models.calendar import Calendar
from quantide.data.stores.base import ParquetStorage


def _invalid_adjustment_rows(frame: pd.DataFrame) -> pd.DataFrame:
    """Return rows whose required cumulative adjustment factor is unusable."""
    if "adjust" not in frame.columns or "asset" not in frame.columns or "date" not in frame.columns:
        return frame.iloc[0:0]
    values = pd.to_numeric(frame["adjust"], errors="coerce")
    valid = values.notna() & values.gt(0)
    return frame.loc[~valid, ["date", "asset"]].copy()


@singleton
class DailyBars(ParquetStorage):
    """日线行情数据存储与查询。

    继承 ParquetStorage 提供统一的存储、更新和查询能力。
    .store 属性返回 self，保持向后兼容。
    """

    def __init__(self) -> None:
        # 占位初始化；connect() 会用真实路径重新初始化 ParquetStorage
        ParquetStorage.__init__(
            self,
            store_name="DailyBars",
            store_path="/dev/null",
            calendar=Calendar(),
            fetch_data_func=None,
        )
        self._data_fetcher: HistoricalDataFetcherPort | None = None
        self._initialized = False

    def connect(
        self,
        store_path: str | Path,
        calendar_store_path: str | Path,
        *,
        fetch_missing: bool = True,
    ) -> None:
        if self._initialized:
            logger.warning("重加载 daily bars store")

        self._calendar = Calendar().load(calendar_store_path, fetch_missing=fetch_missing)
        self._data_fetcher = get_data_fetcher()

        path = Path(store_path).expanduser()
        is_dir = path.suffix != ".parquet"

        # 用真实路径重新初始化 ParquetStorage
        # 目录型存储用「年+月」两级分区：读取时只打开命中的月份文件，
        # 避免数据量增长后读放大（年分区会整年扫描）。
        ParquetStorage.__init__(
            self,
            store_name="DailyBars",
            store_path=path,
            calendar=self._calendar,
            fetch_data_func=self._fetch_bars_ext,
            error_handler=None,
            partition_levels=("year", "month") if is_dir else None,
            date_as_date=True,
            scan_schema=dict(DAILY_STORAGE_SCHEMA),
            write_schema=dict(DAILY_STORAGE_SCHEMA),
        )
        if is_dir:
            self._migrate_legacy_partitions()
            fixed = self.normalize_partition_schema()
            if fixed:
                logger.info("日线日期列已归一化为 Date：{} 个分区文件", fixed)
        self._initialized = True

    def _migrate_legacy_partitions(self) -> None:
        """把旧的年分区数据一次性迁移为年+月两级分区。"""
        legacy = [
            path
            for path in sorted(self._store_path.iterdir())
            if path.is_dir()
            and path.name.startswith("partition_key_year=")
            and any(path.glob("*.parquet"))
        ]
        if not legacy:
            return
        try:
            migrated = self.repartition_to_levels(("year", "month"))
            if migrated:
                logger.info("日线分区已迁移为年+月两级：{} 个分区", migrated)
        except Exception as exc:  # pragma: no cover - 迁移失败不阻塞启动
            logger.warning("日线分区迁移失败，沿用旧布局: {}", exc)

    @property
    def store(self) -> "DailyBars":
        """向后兼容属性：返回 self。

        合并 DailyBarsStore 后，DailyBars 自身即为存储层。
        旧代码 ``daily_bars.store.update()`` 等价于 ``daily_bars.update()``。
        """
        if not self._initialized:
            raise RuntimeError("daily bars store 未初始化，请先调用 connect()")
        return self

    def _fetch_bars_ext(
        self,
        dates: list[datetime.date] | datetime.date,
        phase_callback: Callable[[str], None] | None = None,
    ) -> tuple[pd.DataFrame, ErrorRecord]:
        from quantide.config.settings import get_data_source
        from quantide.data.coverage import require_date_coverage
        from quantide.service.data_gaps import record_data_gap

        assert self._data_fetcher is not None
        frame, errors = self._data_fetcher.fetch_bars_ext(dates, phase_callback=phase_callback)
        requested = [dates] if isinstance(dates, datetime.date) else dates
        adjustment_rows = _invalid_adjustment_rows(frame)
        requested_dates = {pd.Timestamp(value).date() for value in requested}
        source_dates = (
            {pd.Timestamp(value).date() for value in frame["date"].tolist()}
            if not frame.empty and "date" in frame.columns
            else set()
        )
        invalid_dates = {pd.Timestamp(value).date() for value in adjustment_rows["date"].tolist()}
        adjustment_errors = [error for error in errors if str(error[0]) == "adj_factor"]
        other_errors = [error for error in errors if str(error[0]) != "adj_factor"]
        if other_errors:
            raise RuntimeError(f"日线源同步失败: {other_errors}")
        if adjustment_errors and adjustment_rows.empty:
            raise RuntimeError(f"日线源同步失败: {adjustment_errors}")
        if not adjustment_rows.empty:
            for row in adjustment_rows.itertuples(index=False):
                day = pd.Timestamp(row.date).date()
                record_data_gap(
                    dataset="daily_bars",
                    start=day,
                    end=day,
                    asset=str(row.asset),
                    reason_code="missing_adj_factor",
                    source=get_data_source(),
                    retryable=True,
                )
            frame = frame.loc[~frame.index.isin(adjustment_rows.index)].copy()
        missing_without_adjustment_rows = requested_dates - source_dates - invalid_dates
        if missing_without_adjustment_rows:
            require_date_coverage(frame, missing_without_adjustment_rows, "daily_bars")
        return frame, []

    def rec_counts_per_date(
        self, start: datetime.date | None = None, end: datetime.date | None = None
    ) -> dict[datetime.date, int]:
        """Expose shared date counting through the singleton factory's public API."""
        return super().rec_counts_per_date(start, end)

    def _normalize_bar_schema(
        self, frame: pl.DataFrame | pl.LazyFrame
    ) -> pl.DataFrame | pl.LazyFrame:
        if isinstance(frame, pl.LazyFrame):
            columns = set(frame.collect_schema().names())
        else:
            columns = set(frame.columns)

        if "st" in columns and "is_st" not in columns:
            frame = frame.rename({"st": "is_st"})
            columns.remove("st")
            columns.add("is_st")

        exprs: list[pl.Expr] = []
        if "volume" in columns:
            exprs.append(pl.col("volume").cast(pl.Float64).alias("volume"))
        if "is_st" in columns:
            exprs.append(pl.col("is_st").cast(pl.Boolean).alias("is_st"))
        if "adjust" in columns:
            exprs.append(pl.col("adjust").cast(pl.Float64).alias("adjust"))
        # Never invent a factor or a False ST flag for an unknown value.  A
        # missing factor is a readiness gap, not "no adjustment"; a null is_st
        # means "ST status unknown", not "not ST".

        if exprs:
            frame = frame.with_columns(exprs)
        return frame

    @overload
    def get_bars_in_range(
        self,
        start: datetime.date | datetime.datetime,
        end: datetime.date | datetime.datetime | None = None,
        assets: list[str] | None = None,
        adjust: str | None = "qfq",
        eager_mode: Literal[True] = True,
    ) -> pl.DataFrame: ...

    @overload
    def get_bars_in_range(
        self,
        start: datetime.date | datetime.datetime,
        end: datetime.date | datetime.datetime | None = None,
        assets: list[str] | None = None,
        adjust: str | None = "qfq",
        *,
        eager_mode: Literal[False],
    ) -> pl.LazyFrame: ...

    @overload
    def get_bars_in_range(
        self,
        start: datetime.date | datetime.datetime,
        end: datetime.date | datetime.datetime | None = None,
        assets: list[str] | None = None,
        adjust: str | None = "qfq",
        eager_mode: bool = True,
    ) -> pl.DataFrame | pl.LazyFrame: ...

    def get_bars_in_range(
        self,
        start: datetime.date | datetime.datetime,
        end: datetime.date | datetime.datetime | None = None,
        assets: list[str] | None = None,
        adjust: str | None = "qfq",
        eager_mode: bool = True,
    ) -> pl.DataFrame | pl.LazyFrame:
        """获取指定日期范围内的日线数据。

        参数：
            assets: 需要获取的股票列表
            start: 开始日期/时间
            end: 结束日期/时间，默认为 None，表示获取缓存中最后一个交易日
        """
        if adjust not in ("qfq", "hfq"):
            raw = self.get(assets, start, end, eager_mode=eager_mode)
            return self._normalize_bar_schema(raw)

        lf = self._normalize_bar_schema(self.get(assets, start, end, eager_mode=False))
        if adjust == "qfq":
            return qfq_adjustment(lf, eager_mode=eager_mode)
        else:
            return hfq_adjustment(lf, eager_mode=eager_mode)

    @overload
    def get_bars(
        self,
        n: int,
        end: datetime.date | datetime.datetime | None = None,
        assets: list[str] | None = None,
        adjust: str | None = "qfq",
        eager_mode: Literal[True] = True,
    ) -> pl.DataFrame: ...

    @overload
    def get_bars(
        self,
        n: int,
        end: datetime.date | datetime.datetime | None = None,
        assets: list[str] | None = None,
        adjust: str | None = "qfq",
        *,
        eager_mode: Literal[False],
    ) -> pl.LazyFrame: ...

    @overload
    def get_bars(
        self,
        n: int,
        end: datetime.date | datetime.datetime | None = None,
        assets: list[str] | None = None,
        adjust: str | None = "qfq",
        eager_mode: bool = True,
    ) -> pl.DataFrame | pl.LazyFrame: ...

    def get_bars(
        self,
        n: int,
        end: datetime.date | datetime.datetime | None = None,
        assets: list[str] | None = None,
        adjust: str | None = "qfq",
        eager_mode: bool = True,
    ) -> pl.DataFrame | pl.LazyFrame:
        """获取最近 n 个交易日的行情数据

        Args:
            n (int): 最近 n 个交易日
            end (datetime.date | datetime.datetime | None, optional): 结束日期/时间，默认为
            None，表示获取缓存中最后一个交易日。 Defaults to None.
            assets (list[str] | None, optional): 获取指定股票的行情数据，默认为 None，
            表示获取所有股票。 Defaults to None.
        """
        assert self._calendar is not None

        if end is None:
            end = datetime.datetime.now(tz=get_timezone())
        end_date = self._calendar.floor(end, FrameType.DAY)
        start_date = self._calendar.shift(end_date, -n + 1, FrameType.DAY)

        return self.get_bars_in_range(
            start_date, end_date, assets, adjust=adjust, eager_mode=eager_mode
        )

    def get_price(
        self,
        asset: str,
        date: datetime.date | datetime.datetime,
        adjust: str | None = None,
    ) -> tuple[float]:
        """返回`date`日（时间）的`asset`的收盘价、涨跌停价

        Args:
            asset (str): 资产代码
            date (datetime.date | datetime.datetime): 日期
            adjust (str | None, optional): 复权类型。默认为None
        """
        df = self.get_bars(1, end=date, assets=[asset], eager_mode=True, adjust=adjust)

        return df.select(pl.col("close"), pl.col("up_limit"), pl.col("down_limit")).row(0)

    def get_trade_price_limits(self, asset: str, dt: datetime.date) -> tuple[float, float]:
        """获取指定资产在指定日期的涨跌停限价。

        Returns:
            (down_limit, up_limit)
        """
        # 获取当天行情
        df = self.get_bars(1, end=dt, assets=[asset], adjust=None, eager_mode=True)
        if df.is_empty():
            return 0.0, 0.0

        row = df.row(0, named=True)
        stamp = row.get("date")
        if isinstance(stamp, datetime.datetime):
            stamp = stamp.date()
        if stamp != dt:
            return 0.0, 0.0
        return row.get("down_limit") or 0.0, row.get("up_limit") or 0.0

    def get_close_adjust_factor(
        self, assets: list[str], start: datetime.date, end: datetime.date
    ) -> pl.DataFrame:
        """获取指定日期范围内的收盘价和复权因子。

        Args:
            assets: 资产列表
            start: 开始日期
            end: 结束日期

        Returns:
            pl.DataFrame: 包含字段 [date, asset, close, adjust]
        """
        cols = ["date", "asset", "close", "adjust"]
        lf = self.get(assets, start, end, cols=cols, eager_mode=False)
        return lf.with_columns(pl.col("date").cast(pl.Date)).collect()

    def get_price_for_match(self, asset: str, tm: datetime.datetime) -> pl.DataFrame:
        """获取用于撮合的行情数据。"""
        # 对于日线级别，返回当天的 bar
        dt = tm.date() if isinstance(tm, datetime.datetime) else tm
        df = self.get_bars_in_range(dt, dt, assets=[asset], adjust=None, eager_mode=True)
        return df


daily_bars = DailyBars()
