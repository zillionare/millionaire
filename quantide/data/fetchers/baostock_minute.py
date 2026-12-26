"""BaoStock 分钟线适配器。日线、分钟线和数据集下载共享串行会话与请求预算。

普通接口每日最多 5 万次且不支持并发。冷却期属于本机退避策略，解封由供应商决定。
https://www.baostock.com/blacklist
"""

from __future__ import annotations

import datetime
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from importlib import import_module
from typing import Any

import pandas as pd
from filelock import FileLock

from quantide.config.paths import get_app_config_dir
from quantide.data.fetchers.baostock_budget import DAILY_CAP, BaostockBudget
from quantide.data.fetchers.baostock_budget import BaostockThrottledError as BaostockThrottledError
from quantide.data.fetchers.baostock_session import (
    baostock_batch,
    borrow_session,
    close_sdk_socket,
    user_socket_lock,
)
from quantide.data.fetchers.capabilities import require_source_asset

#: 单次请求的默认重试次数（网络抖动）
DEFAULT_RETRIES = 2
# BaoStock SDK socket errors only. Never retry authentication or quota denials.
_SOCKET_ERRORS = frozenset(str(code) for code in range(10002001, 10002009))
#: 每日请求预算（硬上限 5 万，留 10% 余量）
DEFAULT_DAILY_BUDGET = DAILY_CAP
#: 识别为黑名单/限频的错误关键词
BLOCKED_KEYWORDS = ("黑名单", "10001011", "限制", "频率超限", "冻结")


_SESSION_LOCK = threading.RLock()


class BaostockMinuteFetcher:
    """BaoStock 分钟线抓取器（串行 + 预算受限）。

    仅在需要分钟级历史时使用；日线请用 Tushare。
    """

    def __init__(
        self,
        daily_budget: int = DEFAULT_DAILY_BUDGET,
        min_history_date: datetime.date = datetime.date(2020, 1, 1),
    ) -> None:
        """初始化抓取器。

        Args:
            daily_budget: 每日 API 请求预算。
            min_history_date: 分钟线可用的最早日期（早于此日期无数据）。
        """
        self._daily_budget = int(daily_budget)
        self._min_history_date = min_history_date
        self._lock = _SESSION_LOCK
        self._logged_in = False
        self._budget = BaostockBudget(get_app_config_dir() / "baostock-budget.json", daily_budget)

    # ------------------------------------------------------------------
    # 会话管理
    # ------------------------------------------------------------------
    def _ensure_login(self, *, probe: str = "") -> None:
        """确保已登录（BaoStock 单连接，登录失败会抛错）。"""
        if self._logged_in:
            return
        import baostock as bs

        retries = 0 if probe else DEFAULT_RETRIES
        for attempt in range(retries + 1):
            self._budget.consume(login=True, probe=probe)
            try:
                result = bs.login()
                code = str(result.error_code)
            except OSError:
                code = "10002001"
            else:
                if code == "0":
                    self._logged_in = True
                    return
                message = f"{code}: {result.error_msg}"
                if self._is_blocking(message):
                    self._handle_error(message)
                if code not in _SOCKET_ERRORS:
                    raise BaostockThrottledError(f"BaoStock 登录失败: {result.error_msg}")
            finally:
                if not self._logged_in:
                    close_sdk_socket()
                    self._budget.disconnected()
            if attempt == retries:
                raise BaostockThrottledError(
                    f"BaoStock 登录失败: 网络连接错误（{code}），已重试 {attempt} 次"
                )
            time.sleep(2**attempt)
            self._check_budget()

    def close(self) -> None:
        """登出会话。"""
        with self._lock:
            if not self._logged_in:
                return
            try:
                import baostock as bs

                result = bs.logout()
            except Exception:  # pragma: no cover - 登出失败忽略
                pass
            else:
                if str(getattr(result, "error_code", "")) == "10001011":
                    self._handle_error("10001011")
            finally:
                self._logged_in = False
                close_sdk_socket()
                self._budget.disconnected()

    def __enter__(self) -> BaostockMinuteFetcher:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # 预算与黑名单
    # ------------------------------------------------------------------
    @property
    def requests_today(self) -> int:
        """Read the shared count, including requests reserved by previous processes."""
        return int(self._budget.status().get("used", 0))

    @property
    def budget_remaining(self) -> int:
        state = self._budget.status()
        cap = min(self._budget.limit, DAILY_CAP - 2 * int(state.get("sessions", 0)))
        return max(0, cap - int(state.get("used", 0)))

    def _check_budget(self) -> None:
        self._budget.check()

    def _consume(self) -> None:
        self._budget.consume()

    def _handle_error(self, message: str) -> None:
        if self._is_blocking(message):
            if "10001011" in message or "黑名单" in message:
                self._budget.freeze(blacklisted=True)
                raise BaostockThrottledError(
                    "BaoStock 黑名单冻结（10001011），自动访问已暂停，请联系供应商解封"
                )
            until = self._budget.freeze()
            raise BaostockThrottledError(f"BaoStock 黑名单冻结/冷却期至 {until}: {message}")
        raise BaostockThrottledError(f"BaoStock 请求失败: {message}")

    def _read_rows(self, result: Any) -> list[list[str]]:
        """Count pagination and never commit a partial result after a page error."""
        page_size = import_module("baostock.common.contants").BAOSTOCK_PER_PAGE_COUNT

        rows: list[list[str]] = []
        while True:
            paging = (
                getattr(result, "cur_row_num", None) == page_size and len(result.data) == page_size
            )
            if paging:
                self._consume()
            if not result.next():
                if paging and str(result.error_code) == "0" and result.data:
                    raise ConnectionError("BaoStock 翻页未收到响应")
                break
            rows.append(result.get_row_data())
        if str(result.error_code) != "0":
            self._handle_error(f"{result.error_code}: {result.error_msg}")
        return rows

    @contextmanager
    def _session(self) -> Iterator[None]:
        with borrow_session(self, self._connection):
            self._check_budget()
            yield

    @contextmanager
    def _connection(self, *, probe: str = "") -> Iterator[None]:
        # BaoStock uses a module-global socket. Lock login, query iteration and logout
        # together across all fetchers, and serialize other local processes as well.
        with (
            self._lock,
            user_socket_lock(),
            FileLock(str(self._budget.path) + ".session.lock", timeout=60),
        ):
            try:
                self._ensure_login(probe=probe)
                yield
            finally:
                self.close()
            if probe:
                self._budget.confirm_access()

    def verify_release(self, probe: str) -> None:
        """One admin-confirmed login, without fetching data or enabling automatic retries."""
        if not probe or self._logged_in:
            raise BaostockThrottledError("缺少有效的解封确认")
        with self._connection(probe=probe):
            pass

    # ------------------------------------------------------------------
    # 抓取
    # ------------------------------------------------------------------
    @staticmethod
    def _to_baostock_code(asset: str) -> str:
        """把统一代码转成 BaoStock 格式（sh.600000 / sz.000001）。"""
        code = asset.strip().upper()
        if "." in code:
            require_source_asset("baostock", code)
            number, market = code.split(".", 1)
            return f"{market.lower()}.{number}"
        if code.startswith(("5", "6", "9", "688", "11")):
            return f"sh.{code}"
        return f"sz.{code}"

    @staticmethod
    def _is_blocking(message: str) -> bool:
        """判断错误信息是否属于限频/黑名单。"""
        return any(keyword in message for keyword in BLOCKED_KEYWORDS)

    def fetch_minute_bars(
        self,
        asset: str,
        start_date: datetime.date,
        end_date: datetime.date,
        frequency: str = "30",
        adjust: str = "3",
    ) -> pd.DataFrame:
        """抓取单只股票的分钟线。

        Args:
            asset: 统一代码，如 ``600000.SH``。
            start_date: 起始日。
            end_date: 结束日。
            frequency: 分钟周期（``5`` / ``15`` / ``30`` / ``60``）。
            adjust: 复权标志（``1`` 后复权 / ``2`` 前复权 / ``3`` 不复权）。

        Returns:
            pd.DataFrame: 字段 date, time, asset, open, high, low, close, volume, amount。
        """
        import baostock as bs

        code = self._to_baostock_code(asset)
        for attempt in range(DEFAULT_RETRIES + 1):
            try:
                with self._session():
                    self._consume()
                    rs = bs.query_history_k_data_plus(
                        code,
                        "date,time,code,open,high,low,close,volume,amount",
                        start_date=max(start_date, self._min_history_date).isoformat(),
                        end_date=end_date.isoformat(),
                        frequency=str(frequency),
                        adjustflag=str(adjust),
                    )
                    if str(rs.error_code) in _SOCKET_ERRORS:
                        raise ConnectionError(rs.error_msg)
                    if str(rs.error_code) != "0":
                        self._handle_error(f"{rs.error_code}: {rs.error_msg}")
                    rows = self._read_rows(rs)
                if not rows:
                    return pd.DataFrame()
                return self._normalize(pd.DataFrame(rows, columns=rs.fields), asset)
            except OSError as exc:
                if attempt == DEFAULT_RETRIES or self._is_blocking(str(exc)):
                    self._handle_error(str(exc))
                time.sleep(2**attempt)
        raise BaostockThrottledError("BaoStock 分钟线重试失败")

    def fetch_trading_status(
        self, asset: str, start: datetime.date, end: datetime.date
    ) -> pd.DataFrame:
        """Read explicit suspended-session flags to distinguish absence from source gaps.

        The response names the queried security in a ``code`` column; a row for a
        different code is contradictory evidence and is dropped so it can never
        be persisted as "this asset was suspended".  Unknown/blank
        ``tradestatus`` values are kept out of the ``0`` set by the caller's
        string comparison.
        """
        code = self._to_baostock_code(asset)
        with self._session():
            import baostock as bs

            self._consume()
            result = bs.query_history_k_data_plus(
                code,
                "date,code,tradestatus",
                start_date=start.isoformat(),
                end_date=end.isoformat(),
                frequency="d",
                adjustflag="3",
            )
            if str(result.error_code) != "0":
                self._handle_error(f"{result.error_code}: {result.error_msg}")
            rows = self._read_rows(result)
            frame = pd.DataFrame(rows, columns=result.fields)
            if frame.empty:
                return pd.DataFrame(columns=["date", "tradestatus"])
            if "code" in frame.columns:
                own = frame["code"].fillna("").astype(str).str.strip().str.lower() == code
                frame = frame[own]
            if frame.empty:
                return pd.DataFrame(columns=["date", "tradestatus"])
            frame = frame.copy()
            frame["date"] = pd.to_datetime(frame["date"], errors="raise").dt.date
            return frame[["date", "tradestatus"]]

    def fetch_many(
        self,
        assets: Iterable[str],
        start_date: datetime.date,
        end_date: datetime.date,
        frequency: str = "30",
        adjust: str = "3",
        progress: Callable[[int, int], None] | None = None,
    ) -> pd.DataFrame:
        """串行抓取多只股票的分钟线（受每日预算限制）。

        Args:
            assets: 统一代码列表。
            start_date: 起始日。
            end_date: 结束日。
            frequency: 分钟周期。
            adjust: 复权标志。
            progress: 进度回调 ``(done, total)``。

        Returns:
            pd.DataFrame: 合并后的分钟线。
        """
        assets = list(assets)
        frames: list[pd.DataFrame] = []
        with baostock_batch():
            for index, asset in enumerate(assets, start=1):
                frame = self.fetch_minute_bars(
                    asset, start_date, end_date, frequency=frequency, adjust=adjust
                )
                if not frame.empty:
                    frames.append(frame)
                if progress is not None:
                    progress(index, len(assets))
        if not frames:
            return pd.DataFrame()
        return pd.concat(frames, ignore_index=True)

    @staticmethod
    def _normalize(frame: pd.DataFrame, asset: str) -> pd.DataFrame:
        """把 BaoStock 原始表转成统一字段。"""
        out = frame.rename(
            columns={
                "code": "asset",
                "vol": "volume",
            }
        )
        if "asset" in out.columns:
            out["asset"] = asset
        for col in ("open", "high", "low", "close", "volume", "amount"):
            if col in out.columns:
                out[col] = pd.to_numeric(out[col], errors="coerce")
        if "time" in out.columns:
            out["dt"] = pd.to_datetime(
                out["time"].astype(str), format="%Y%m%d%H%M%S%f", errors="coerce"
            )
        if "date" in out.columns:
            out["date"] = pd.to_datetime(out["date"], errors="coerce").dt.date
        return out
