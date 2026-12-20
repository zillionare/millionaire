"""多数据源聚合器（主源 + 补充源），Millionaire 内部唯一的数据提供者。

现实中单一数据源无法覆盖全部需求：

======== ================================================== ==========================
数据     主源                                                补充源
======== ================================================== ==========================
日线     Tushare（复权因子/涨跌停/ST/指数成分 PIT 一并提供）  未配 Tushare 时用 BaoStock
指数日线 Tushare                                            —
30 分钟  Tushare（``stk_mins``，有权限时优先）               BaoStock（无权限/未配时兜底）
实时行情 腾讯（``qt.gtimg.cn``，含当日涨跌停）                —
======== ================================================== ==========================

上层统一通过 :class:`MultiSourceDataFetcher` 取数；每类数据按当前有效配置
解析优先级。配置了 Tushare 后核心日频严格走 Tushare，不静默混用 BaoStock
日线；30 分钟线则在 Tushare 无 ``stk_mins`` 权限时由本聚合器显式路由到
BaoStock。
"""

from __future__ import annotations

import datetime
import inspect
from collections.abc import Callable, Iterable
from typing import Any, cast

import pandas as pd
from loguru import logger

from quantide.core.ports.data_fetcher import (
    STANDARD_MINUTE_BAR_COLUMNS,
    ErrorRecord,
)
from quantide.data.fetchers.budget import (
    DataSourceBudget,
    DataSourceErrorKind,
    NoQuotaBudget,
    budget_for_fetcher,
    source_error_kind,
)
from quantide.data.fetchers.capabilities import SOURCE_CAPABILITIES

#: 默认的数据类型 -> fetcher 优先级
DEFAULT_STAGES: dict[str, list[str]] = {
    "calendar": ["tushare", "baostock"],
    "stock_list": ["tushare", "baostock"],
    "daily_bars": ["tushare", "baostock", "tencent"],
    "adjust_factor": ["tushare", "baostock"],
    "limit_price": ["tushare"],
    "st_info": ["tushare", "baostock"],
    "daily_basic": ["tushare"],
    "index_bars": ["tushare", "tencent"],
    "index_weights": ["tushare"],
    "minute_bars": ["tushare", "baostock"],
    "quote_snapshot": ["tencent"],
}

_DATASET_TO_STAGE: dict[str, str] = {
    "calendar": "calendar",
    "stock_list": "stock_list",
    "daily_bars": "daily_bars",
    "adjust_factor": "adjust_factor",
    "limit_price": "limit_price",
    "st_info": "st_info",
    "daily_basic": "daily_basic",
    "index_bars": "index_bars",
    "index_weights": "index_weights",
    "minute_bars": "minute_bars",
    "minute_5_15_30_60": "minute_bars",
}


def resolve_active_stages() -> dict[str, list[str]]:
    """Resolve active per-dataset routing from current settings and probe cache."""
    from quantide.config.settings import get_data_source, get_tushare_token
    from quantide.service.data_source_access import (
        cached_tushare_minute_permission,
        known_tushare_minute_denial,
    )

    source = str(get_data_source() or "").strip().lower()
    token = str(get_tushare_token() or "").strip()
    use_tushare = source != "baostock" and bool(token)
    if not use_tushare:
        return {
            "calendar": ["baostock"],
            "stock_list": ["baostock"],
            "daily_bars": ["baostock"],
            "adjust_factor": ["baostock"],
            "limit_price": [],
            "st_info": ["baostock"],
            "daily_basic": [],
            "index_bars": [],
            "index_weights": [],
            "minute_bars": ["baostock"],
            "quote_snapshot": ["tencent"],
        }

    minute_perm = cached_tushare_minute_permission(token)
    # Keep baostock as fallback even when a single-sample stk_mins probe passed:
    # Tushare allows a small daily trial count on stk_mins for accounts without
    # a paid minute subscription, so bulk backfill must fall back cleanly if
    # that daily trial quota is hit.  A stored credential-bound denial outlives
    # the short display cache so long backfills keep routing to BaoStock.
    denied = minute_perm is False or known_tushare_minute_denial(token)
    minute_stage = ["baostock"] if denied else ["tushare", "baostock"]

    return {
        "calendar": ["tushare"],
        "stock_list": ["tushare"],
        "daily_bars": ["tushare"],
        "adjust_factor": ["tushare"],
        "limit_price": ["tushare"],
        "st_info": ["tushare"],
        "daily_basic": ["tushare"],
        "index_bars": ["tushare"],
        "index_weights": ["tushare"],
        "minute_bars": minute_stage,
        "quote_snapshot": ["tencent"],
    }


class BaostockMinuteAdapter:
    """把 :class:`BaostockMinuteFetcher` 适配成端口风格的分钟线接口。"""

    source_name = "baostock"

    def __init__(self, fetcher: Any) -> None:
        self._fetcher = fetcher

    def close(self) -> None:
        if hasattr(self._fetcher, "close"):
            self._fetcher.close()

    def fetch_trading_status(
        self, asset: str, start: datetime.date, end: datetime.date
    ) -> pd.DataFrame:
        """Expose daily suspension evidence without inventing bars for missing sessions."""
        return cast(pd.DataFrame, self._fetcher.fetch_trading_status(asset, start, end))

    def fetch_minute_bars(
        self,
        asset: str,
        start_date: datetime.date | None = None,
        end_date: datetime.date | None = None,
        period: str = "30",
        count: int = 320,
    ) -> tuple[pd.DataFrame, ErrorRecord]:
        if start_date is None or end_date is None:
            return (
                pd.DataFrame(columns=STANDARD_MINUTE_BAR_COLUMNS),
                [["fetch_minute_bars", asset, "BaoStock 需要 start_date/end_date"]],
            )
        try:
            frame = self._fetcher.fetch_minute_bars(
                asset, start_date, end_date, frequency=str(period)
            )
        except Exception as exc:
            from quantide.data.fetchers.baostock_minute import BaostockThrottledError

            if isinstance(exc, (BaostockThrottledError, ImportError)):
                raise
            return (
                pd.DataFrame(columns=STANDARD_MINUTE_BAR_COLUMNS),
                [["fetch_minute_bars", asset, str(exc)]],
            )
        if frame is None or frame.empty:
            return pd.DataFrame(columns=STANDARD_MINUTE_BAR_COLUMNS), []
        frame = frame.copy()
        if "dt" in frame.columns:
            frame["date"] = pd.to_datetime(frame["dt"], errors="coerce")
        elif "date" in frame.columns and "time" in frame.columns:
            frame["date"] = pd.to_datetime(
                frame["date"].astype(str) + " " + frame["time"].astype(str),
                format="%Y-%m-%d %H%M%S%f",
                errors="coerce",
            )
        else:
            frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
        frame = frame.dropna(subset=["date"]).sort_values("date")
        # BaoStock 的时间已经是 bar 收盘时刻（如 10:00 表示 09:30-10:00），
        # 与项目 Calendar 一致，直接保留。
        for col in ("volume", "amount"):
            if col not in frame.columns:
                frame[col] = 0.0
        # 单位统一为 Tushare/腾讯口径：成交量「手」、成交额「千元」。
        frame["volume"] = pd.to_numeric(frame["volume"], errors="coerce").fillna(0.0) / 100.0
        frame["amount"] = pd.to_numeric(frame["amount"], errors="coerce").fillna(0.0) / 1000.0
        frame = frame.tail(int(count))
        return frame[STANDARD_MINUTE_BAR_COLUMNS].reset_index(drop=True), []


def _append_source_errors(result: Any, errors: ErrorRecord) -> Any:
    if isinstance(result, tuple) and len(result) > 1 and errors:
        return result[0], [*errors, *(result[1] or [])]
    return result


def _exclude_provider_owned_pandas(frame: pd.DataFrame, dataset: str) -> pd.DataFrame:
    """Drop rows already owned by an enabled extension provider.

    Built-in sources must stop writing provider-owned slices while leaving
    other markets to the built-in fetcher.  The local store is shared, so the
    provider's rows remain untouched in the same files.
    """
    from quantide.data.datasets.ownership import market_of, provider_owned_markets

    owned = provider_owned_markets(dataset)  # type: ignore[arg-type]
    if not owned or frame is None or len(frame) == 0 or "asset" not in frame.columns:
        return frame
    markets = frame["asset"].astype(str).map(market_of)
    keep = ~markets.isin(owned).to_numpy(dtype=bool)
    if keep.all():
        return frame
    return frame.loc[keep].reset_index(drop=True)


def _empty_source_result(empty: Any, errors: ErrorRecord) -> Any:
    if isinstance(empty, tuple):
        return empty[0], [*errors, *(empty[1] or [])]
    return empty if empty is not None else pd.DataFrame()


def _accepts_token_snapshot(function: Callable[..., Any]) -> bool:
    """Whether an adapter's ``fetch_minute_bars`` accepts ``token_snapshot``."""
    try:
        parameters = inspect.signature(function).parameters
    except (TypeError, ValueError):
        return False
    return "token_snapshot" in parameters


def _call_minute_candidate(
    name: str,
    func: Callable[..., Any],
    *,
    asset: str,
    start_date: datetime.date | None,
    end_date: datetime.date | None,
    period: str,
    count: int,
    token_snapshot: str | None,
) -> tuple[Any, ErrorRecord | None]:
    """Invoke one adapter, returning ``(result, error_rows)``; auth/throttle re-raise."""
    from quantide.data.fetchers.baostock_minute import BaostockThrottledError
    from quantide.data.fetchers.budget import describe_source_error

    try:
        if token_snapshot is not None and _accepts_token_snapshot(func):
            return func(
                asset,
                start_date=start_date,
                end_date=end_date,
                period=str(period),
                count=int(count),
                token_snapshot=token_snapshot,
            ), None
        return _minute_source_call(func, asset, start_date, end_date, period, count), None
    except (BaostockThrottledError, ImportError):
        raise
    except Exception as exc:
        return None, [[name, "fetch_minute_bars", describe_source_error(name, exc)]]


def _minute_source_call(
    function: Callable[..., Any],
    asset: str,
    start: datetime.date | None,
    end: datetime.date | None,
    period: str,
    count: int,
) -> Any:
    try:
        return function(asset, start_date=start, end_date=end, period=str(period), count=int(count))
    except TypeError:
        return function(asset, start, end, frequency=str(period))


def _normalized_minute_result(result: Any) -> tuple[pd.DataFrame | None, ErrorRecord]:
    if isinstance(result, pd.DataFrame):
        return result, []
    return result[0], result[1] if len(result) > 1 else []


def _errors_allow_minute_fallback(errors: ErrorRecord) -> bool:
    """Return True when Tushare minute errors permit a BaoStock fallback."""
    if not errors or _errors_include_auth_error(errors):
        return False
    for item in errors:
        msg = item[2] if len(item) > 2 else item[-1]
        kind = getattr(msg, "kind", None)
        if not isinstance(kind, DataSourceErrorKind):
            kind = source_error_kind(str(msg))
        if kind in {
            DataSourceErrorKind.PERMISSION_DENIED,
            DataSourceErrorKind.QUOTA_EXHAUSTED,
            DataSourceErrorKind.RATE_LIMITED,
        }:
            return True
    return False


def _errors_include_auth_error(errors: ErrorRecord) -> bool:
    for item in errors:
        msg = item[2] if len(item) > 2 else item[-1]
        kind = getattr(msg, "kind", None)
        if not isinstance(kind, DataSourceErrorKind):
            kind = source_error_kind(str(msg))
        if kind == DataSourceErrorKind.AUTH_ERROR:
            return True
    return False


class MultiSourceDataFetcher:
    """按数据类型路由到不同 fetcher，作为 Millionaire 内部唯一的数据提供者。"""

    source_name = "multi"

    def __init__(
        self,
        fetchers: dict[str, Any] | None = None,
        stages: dict[str, list[str]] | None = None,
        *,
        dynamic: bool = False,
    ) -> None:
        """初始化。

        Args:
            fetchers: ``{name: fetcher}``；未提供时从注册表延迟解析。
            stages: 覆盖默认的 ``DEFAULT_STAGES``。
            dynamic: 为 ``True`` 时每次按当前生效配置动态解析阶段路由。
        """
        self._fetchers: dict[str, Any] = dict(fetchers or {})
        self._stages = {**DEFAULT_STAGES, **(stages or {})}
        self._dynamic = bool(dynamic)
        self._minute_baostock_fetcher: Any | None = None
        self._minute_baostock_adapter: Any | None = None
        self._tushare_minute_denied_token_fp: str | None = None

    # ------------------------------------------------------------------
    # 内部工具与能力查询
    # ------------------------------------------------------------------
    def _current_tushare_token_fp(self) -> str:
        if not self._dynamic:
            return "__static__"
        from quantide.config.settings import get_tushare_token
        from quantide.service.data_source_access import token_fingerprint

        token = str(get_tushare_token() or "").strip()
        return token_fingerprint(token) if token else ""

    def _minute_token_snapshot(self, name: str) -> tuple[str | None, str | None]:
        """Read the credential once for one Tushare minute call.

        Returns ``(token, fingerprint)`` from a single settings read.  The token
        builds the SDK client and the fingerprint records any denial, so a swap
        between the two reads can no longer misattribute the rejection.
        """
        if name != "tushare":
            return None, None
        if not self._dynamic:
            return None, "__static__"
        from quantide.config.settings import get_tushare_token
        from quantide.service.data_source_access import token_fingerprint

        token = str(get_tushare_token() or "").strip()
        return token, (token_fingerprint(token) if token else "")

    def _is_tushare_minute_denied_for_current_token(self) -> bool:
        return (
            self._tushare_minute_denied_token_fp is not None
            and self._tushare_minute_denied_token_fp == self._current_tushare_token_fp()
        )

    def _current_stages(self) -> dict[str, list[str]]:
        if self._dynamic:
            return resolve_active_stages()
        return self._stages

    def active_sources_for(self, stage: str) -> list[str]:
        return list(self._current_stages().get(stage, []))

    def primary_source_for(self, stage: str) -> str | None:
        sources = self.active_sources_for(stage)
        return sources[0] if sources else None

    def minute_source_name(self) -> str:
        """Return the active primary source for historical minute bars."""
        sources = self.active_sources_for("minute_bars")
        if self._is_tushare_minute_denied_for_current_token() and "baostock" in sources:
            return "baostock"
        return sources[0] if sources else "baostock"

    def supports_dataset(self, dataset: str) -> bool:
        """Report whether any active source covers ``dataset``."""
        stage = _DATASET_TO_STAGE.get(dataset, dataset)
        return bool(self.active_sources_for(stage))

    def supports_minute_asset(self, asset: str) -> bool:
        """Report whether the active minute source covers ``asset``'s exchange."""
        source = self.minute_source_name()
        capability = SOURCE_CAPABILITIES.get(source)
        return bool(capability and capability.supports(asset))

    def budget(self) -> DataSourceBudget:
        """Expose the active primary daily source's scheduling budget."""
        primary = self.primary_source_for("daily_bars")
        if primary:
            fetcher = self._resolve(primary)
            if fetcher is not None:
                return budget_for_fetcher(fetcher)
        return NoQuotaBudget(self.source_name)

    def close(self) -> None:
        """Release stateful underlying sessions (such as BaoStock)."""
        if self._minute_baostock_adapter is not None:
            try:
                close_fn = getattr(self._minute_baostock_adapter, "close", None)
                if callable(close_fn):
                    close_fn()
                elif self._minute_baostock_fetcher is not None:
                    raw_close = getattr(self._minute_baostock_fetcher, "close", None)
                    if callable(raw_close):
                        raw_close()
            finally:
                self._minute_baostock_adapter = None
                self._minute_baostock_fetcher = None
        for fetcher in list(self._fetchers.values()):
            if hasattr(fetcher, "close"):
                try:
                    fetcher.close()
                except Exception:
                    pass
        self._tushare_minute_denied_token_fp = None

    def _resolve(self, name: str, *, stage: str = "") -> Any | None:
        if stage == "minute_bars" and name == "baostock" and name not in self._fetchers:
            if self._minute_baostock_adapter is None:
                from quantide.data.fetchers.baostock_minute import BaostockMinuteFetcher

                self._minute_baostock_fetcher = BaostockMinuteFetcher()
                self._minute_baostock_adapter = BaostockMinuteAdapter(self._minute_baostock_fetcher)
            return self._minute_baostock_adapter
        if name in self._fetchers:
            return self._fetchers[name]
        try:
            from quantide.data.fetchers.registry import get_data_fetcher

            fetcher = get_data_fetcher(name)
        except Exception:
            return None
        if not self._dynamic:
            self._fetchers[name] = fetcher
        return fetcher

    def _fetchers_for(self, stage: str) -> list[tuple[str, Any]]:
        resolved: list[tuple[str, Any]] = []
        for name in self._current_stages().get(stage, []):
            if (
                stage == "minute_bars"
                and name == "tushare"
                and self._is_tushare_minute_denied_for_current_token()
            ):
                continue
            fetcher = self._resolve(name, stage=stage)
            if fetcher is not None:
                resolved.append((name, fetcher))
        return resolved

    @staticmethod
    def _has_data(result: Any) -> bool:
        if result is None:
            return False
        if isinstance(result, tuple):
            frame = result[0]
            errors = result[1] if len(result) > 1 else []
            if frame is None:
                return False
            if isinstance(frame, pd.DataFrame):
                return not frame.empty or not errors
            return True
        if isinstance(result, pd.DataFrame):
            return not result.empty
        return bool(result)

    def _call(
        self,
        stage: str,
        method: str,
        *args: Any,
        empty: Any = None,
        **kwargs: Any,
    ) -> Any:
        errors: ErrorRecord = []
        sources = self._fetchers_for(stage)
        attempted = False
        for name, fetcher in sources:
            func = getattr(fetcher, method, None)
            if func is None:
                continue
            attempted = True
            try:
                result = func(*args, **kwargs)
            except Exception as exc:
                errors.append([name, method, str(exc)])
                continue
            if self._has_data(result):
                return _append_source_errors(result, errors)
            if isinstance(result, tuple) and len(result) > 1 and result[1]:
                errors.extend(result[1])
        if not attempted and isinstance(empty, tuple):
            errors.append([stage, method, "no available data source"])
        return _empty_source_result(empty, errors)

    def _call_frame(
        self, stage: str, method: str, *args: Any, **kwargs: Any
    ) -> tuple[pd.DataFrame, ErrorRecord]:
        result = self._call(stage, method, *args, empty=(pd.DataFrame(), []), **kwargs)
        if isinstance(result, pd.DataFrame):
            frame, errors = result, []
        elif isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], pd.DataFrame):
            frame, errors = result[0], result[1]
        else:
            raise TypeError(f"{stage}.{method} returned an invalid historical data result")
        if stage == "daily_bars":
            frame = _exclude_provider_owned_pandas(frame, "bars:1d")
        elif stage == "minute_bars":
            frame = _exclude_provider_owned_pandas(frame, "bars:30m")
        return frame, errors

    # ------------------------------------------------------------------
    # 日线与辅助字段
    # ------------------------------------------------------------------
    def fetch_calendar(self, epoch: datetime.date) -> pd.DataFrame:
        last_exc: Exception | None = None
        for _name, fetcher in self._fetchers_for("calendar"):
            func = getattr(fetcher, "fetch_calendar", None)
            if func is None:
                continue
            try:
                result = func(epoch)
            except Exception as exc:
                last_exc = exc
                continue
            if isinstance(result, pd.DataFrame) and not result.empty:
                return result
        if last_exc is not None:
            raise last_exc
        return pd.DataFrame(
            {
                "date": pd.Series(dtype="datetime64[ms]"),
                "is_open": pd.Series(dtype="int64"),
            }
        )

    def fetch_stock_list(self) -> pd.DataFrame | None:
        frame = cast(pd.DataFrame | None, self._call("stock_list", "fetch_stock_list", empty=None))
        if frame is None or not isinstance(frame, pd.DataFrame) or frame.empty:
            return frame
        return _exclude_provider_owned_pandas(frame, "security_list")

    def fetch_adjust_factor(
        self, dates: Iterable[datetime.date] | datetime.date
    ) -> tuple[pd.DataFrame, ErrorRecord]:
        return self._call_frame("adjust_factor", "fetch_adjust_factor", dates)

    def fetch_bars(
        self, dates: Iterable[datetime.date] | datetime.date
    ) -> tuple[pd.DataFrame, ErrorRecord]:
        return self._call_frame("daily_bars", "fetch_bars", dates)

    def fetch_limit_price(
        self, dates: Iterable[datetime.date] | datetime.date
    ) -> tuple[pd.DataFrame, ErrorRecord]:
        return self._call_frame("limit_price", "fetch_limit_price", dates)

    def fetch_st_info(
        self, dates: Iterable[datetime.date] | datetime.date
    ) -> tuple[pd.DataFrame, ErrorRecord]:
        return self._call_frame("st_info", "fetch_st_info", dates)

    def fetch_bars_ext(
        self,
        dates: Iterable[datetime.date] | datetime.date,
        phase_callback: Any = None,
    ) -> tuple[pd.DataFrame, ErrorRecord]:
        return self._call_frame(
            "daily_bars", "fetch_bars_ext", dates, phase_callback=phase_callback
        )

    def fetch_daily_basic(
        self, dates: Iterable[datetime.date] | datetime.date
    ) -> tuple[pd.DataFrame, ErrorRecord]:
        return self._call_frame("daily_basic", "fetch_daily_basic", dates)

    # ------------------------------------------------------------------
    # 指数
    # ------------------------------------------------------------------
    def fetch_index_bars(
        self,
        index_codes: Iterable[str] | str,
        start_date: datetime.date,
        end_date: datetime.date,
    ) -> tuple[pd.DataFrame, ErrorRecord]:
        return self._call_frame("index_bars", "fetch_index_bars", index_codes, start_date, end_date)

    def fetch_index_weights(
        self,
        index_codes: Iterable[str] | str,
        snapshot_dates: Iterable[datetime.date],
    ) -> tuple[pd.DataFrame, ErrorRecord]:
        return self._call_frame("index_weights", "fetch_index_weights", index_codes, snapshot_dates)

    # ------------------------------------------------------------------
    # 分钟线 / 停牌状态 / 实时
    # ------------------------------------------------------------------
    def fetch_trading_status(
        self, asset: str, start: datetime.date, end: datetime.date
    ) -> pd.DataFrame:
        """Query suspension evidence from the active minute source."""
        from quantide.data.fetchers.baostock_minute import BaostockThrottledError
        from quantide.data.fetchers.budget import SourceSyncError, raise_if_auth_exception

        for _name, fetcher in self._fetchers_for("minute_bars"):
            func = getattr(fetcher, "fetch_trading_status", None)
            if func is None:
                continue
            try:
                return cast(pd.DataFrame, func(asset, start, end))
            except (BaostockThrottledError, ImportError, SourceSyncError):
                raise
            except Exception as exc:
                raise_if_auth_exception(_name, exc)
                continue
        return pd.DataFrame(columns=["date", "tradestatus"])

    def _try_minute_candidate(
        self,
        name: str,
        fetcher: Any,
        asset: str,
        start_date: datetime.date | None,
        end_date: datetime.date | None,
        period: str,
        count: int,
        *,
        token_snapshot: str | None = None,
    ) -> tuple[pd.DataFrame | None, ErrorRecord]:
        func = getattr(fetcher, "fetch_minute_bars", None)
        if func is None:
            return None, []
        result, error_rows = _call_minute_candidate(
            name,
            func,
            asset=asset,
            start_date=start_date,
            end_date=end_date,
            period=period,
            count=count,
            token_snapshot=token_snapshot,
        )
        if error_rows is not None:
            return pd.DataFrame(columns=STANDARD_MINUTE_BAR_COLUMNS), error_rows
        frame, item_errors = _normalized_minute_result(result)
        if frame is not None and not frame.empty:
            frame = frame.copy()
            if "date" not in frame.columns and "dt" in frame.columns:
                frame = frame.rename(columns={"dt": "date"})
            return frame, list(item_errors or [])
        return pd.DataFrame(columns=STANDARD_MINUTE_BAR_COLUMNS), list(item_errors or [])

    def _tushare_minute_decision(
        self,
        frame: pd.DataFrame,
        item_errors: ErrorRecord,
        *,
        has_fallback: bool,
        request_token_fp: str | None = None,
    ) -> str:
        """Return ``'stop'``, ``'fallback'``, or ``'collect'`` for a Tushare minute call."""
        if not item_errors:
            return "stop"
        if _errors_include_auth_error(item_errors):
            return "stop"
        if has_fallback and _errors_allow_minute_fallback(item_errors):
            logger.info(
                "Tushare 无正式历史分钟权限或已触及每日试用上限，30 分钟线自动路由至 BaoStock"
            )
            self._tushare_minute_denied_token_fp = (
                request_token_fp
                if request_token_fp is not None
                else self._current_tushare_token_fp()
            )
            return "fallback"
        return "stop"

    def fetch_minute_bars(
        self,
        asset: str,
        start_date: datetime.date | None = None,
        end_date: datetime.date | None = None,
        period: str = "30",
        count: int = 320,
    ) -> tuple[pd.DataFrame, ErrorRecord]:
        errors: ErrorRecord = []
        candidates = self._fetchers_for("minute_bars")
        for idx, (name, fetcher) in enumerate(candidates):
            outcome = self._minute_candidate_outcome(
                name,
                fetcher,
                asset,
                start_date,
                end_date,
                period,
                count,
                has_fallback=(idx + 1 < len(candidates)),
            )
            if outcome is None:
                continue
            frame, item_errors, stop = outcome
            if stop or not frame.empty:
                return frame, [*errors, *item_errors]
            errors.extend(item_errors)
        return pd.DataFrame(columns=STANDARD_MINUTE_BAR_COLUMNS), errors

    def _minute_candidate_outcome(
        self,
        name: str,
        fetcher: Any,
        asset: str,
        start_date: datetime.date | None,
        end_date: datetime.date | None,
        period: str,
        count: int,
        *,
        has_fallback: bool,
    ) -> tuple[pd.DataFrame, ErrorRecord, bool] | None:
        """Run one candidate; return ``(frame, errors, stop)`` or ``None`` to keep trying.

        ``stop`` mirrors the original control flow: an auth/field failure must end
        the search even when its frame is empty, while a permission fallback
        returns ``None`` so the next source (BaoStock) is tried.
        """
        token_snapshot, request_token_fp = self._minute_token_snapshot(name)
        frame, item_errors = self._try_minute_candidate(
            name,
            fetcher,
            asset,
            start_date,
            end_date,
            period,
            count,
            token_snapshot=token_snapshot,
        )
        if frame is None:
            return pd.DataFrame(columns=STANDARD_MINUTE_BAR_COLUMNS), item_errors, False
        if name == "tushare":
            action = self._tushare_minute_decision(
                frame,
                item_errors,
                has_fallback=has_fallback,
                request_token_fp=request_token_fp,
            )
            if action == "fallback":
                return None
            if action == "stop":
                return frame, item_errors, True
        return frame, item_errors, False

    def fetch_quote_snapshot(self, symbols: Iterable[str] | str) -> dict[str, dict[str, Any]]:
        for _name, fetcher in self._fetchers_for("quote_snapshot"):
            func = getattr(fetcher, "fetch_quote_snapshot", None)
            if func is None:
                continue
            try:
                result = func(symbols)
            except Exception:
                continue
            if result:
                return cast(dict[str, dict[str, Any]], result)
        return {}

    # ------------------------------------------------------------------
    # 便捷构造
    # ------------------------------------------------------------------
    @classmethod
    def with_baostock(
        cls,
        baostock_fetcher: Any,
        stages: dict[str, list[str]] | None = None,
    ) -> MultiSourceDataFetcher:
        """构造带 BaoStock 历史分钟线补充的聚合器。"""
        adapter = BaostockMinuteAdapter(baostock_fetcher)
        return cls(fetchers={"baostock": adapter}, stages=stages)
