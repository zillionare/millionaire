"""Bounded, credential-specific checks before initialization downloads."""

import datetime
import hashlib
import json
import threading
from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Protocol, cast

import pandas as pd
import tushare as ts

from quantide.config.paths import ensure_app_config_dir
from quantide.core.atomic_files import write_json
from quantide.data.fetchers.budget import (
    DAILY_TRIAL_KEYWORDS,
    DataSourceErrorKind,
    classify_source_error,
)
from quantide.data.fetchers.tushare_minute import (
    TUSHARE_MINUTE_REQUEST_COLUMNS,
    TUSHARE_MINUTE_REQUIRED_COLUMNS,
    normalize_tushare_minute_frame,
)
from quantide.data.fetchers.tushare_realtime import compatible_snapshot
from quantide.data.models.app_state import AppState


class ProbeClient(Protocol):
    """The subset of the Tushare client used by the access probe."""

    def query(self, endpoint: str, *, fields: str, **params: object) -> pd.DataFrame:
        """Read a small sample from one endpoint."""
        ...


CACHE_SECONDS = 900
SAMPLE_ASSET = "000001.SZ"
STK_MINS_FREE_TRIAL_CALLS = 2
STK_MINS_PROBE_MULTIPLIER = 10
STK_MINS_PROBE_CALLS = STK_MINS_FREE_TRIAL_CALLS * STK_MINS_PROBE_MULTIPLIER
STK_MINS_PROBE_CONCURRENCY = 5
_DAILY_TRIAL_KEYWORDS = DAILY_TRIAL_KEYWORDS
REQUIRED = {
    "trade_cal",
    "stock_basic",
    "daily",
    "adj_factor",
    "stk_limit",
    "stock_st",
    "daily_basic",
    "index_daily",
    "index_weight",
}


@dataclass(frozen=True)
class AccessQuery:
    """One small read with the fields required by the corresponding adapter."""

    endpoint: str
    label: str
    columns: tuple[str, ...]
    params: dict[str, Any]
    required_columns: tuple[str, ...] | None = None


def _historical_queries(day: str) -> tuple[AccessQuery, ...]:
    sample = {"ts_code": SAMPLE_ASSET, "trade_date": day}
    month_end = day[:6] + str(monthrange(int(day[:4]), int(day[4:6]))[1])
    return (
        AccessQuery(
            "stock_basic",
            "证券列表",
            ("ts_code", "name"),
            {"ts_code": SAMPLE_ASSET, "list_status": "L"},
        ),
        AccessQuery("daily", "历史日线", ("ts_code", "close"), sample),
        AccessQuery("adj_factor", "复权因子", ("ts_code", "adj_factor"), sample),
        AccessQuery("stk_limit", "历史涨跌停价格", ("ts_code", "up_limit", "down_limit"), sample),
        AccessQuery("stock_st", "历史 ST 标记", ("ts_code", "trade_date"), {"trade_date": day}),
        AccessQuery("daily_basic", "市值与换手数据", ("ts_code", "trade_date", "total_mv"), sample),
        AccessQuery(
            "index_daily",
            "指数日线",
            ("ts_code", "close"),
            {"ts_code": "000300.SH", "trade_date": day},
        ),
        AccessQuery(
            "index_weight",
            "指数成分与权重",
            ("index_code", "con_code", "weight"),
            {"index_code": "000300.SH", "start_date": day[:6] + "01", "end_date": month_end},
        ),
    )


def _minute_probe_query(day: str, index: int = 0) -> AccessQuery:
    iso = f"{day[:4]}-{day[4:6]}-{day[6:8]}"
    end_minute = max(1, 30 - (index % 20))
    return AccessQuery(
        "stk_mins",
        "30 分钟历史线（Tushare，可选）",
        TUSHARE_MINUTE_REQUEST_COLUMNS,
        {
            "ts_code": SAMPLE_ASSET,
            "freq": "30min",
            "start_date": f"{iso} 09:00:00",
            "end_date": f"{iso} 15:{end_minute:02d}:00",
        },
        required_columns=TUSHARE_MINUTE_REQUIRED_COLUMNS,
    )


def _realtime_queries() -> tuple[AccessQuery, ...]:
    return (
        AccessQuery(
            "rt_k",
            "实时行情快照（可选，每分钟更新）",
            ("ts_code", "open", "high", "low", "close", "vol", "amount", "pre_close", "trade_time"),
            {"ts_code": SAMPLE_ASSET},
        ),
        AccessQuery(
            "rt_min",
            "实时分钟接口权限（可选，需扩展接入）",
            ("ts_code", "time", "close"),
            {"ts_code": SAMPLE_ASSET, "freq": "1MIN"},
        ),
    )


def _failure_status(error: BaseException, endpoint: str = "") -> tuple[str, str]:
    if classify_source_error(error) is DataSourceErrorKind.AUTH_ERROR:
        return "invalid_token", "访问密钥无效，请重新填写 Token。"
    text = str(error).casefold()
    if endpoint == "stk_mins" and (
        any(word in text for word in _DAILY_TRIAL_KEYWORDS) or "频率超限" in text
    ):
        return (
            "denied",
            "账号仅具备有限试用或受限频次，未开通正式 30 分钟权限；将自动使用 BaoStock。",
        )
    if any(word in text for word in ("频率", "频次", "限流", "最多访问", "rate limit", "too many")):
        return "rate_limited", "请求受限，请稍后重试。"
    if isinstance(error, PermissionError) or any(
        word in text for word in ("权限", "积分", "permission", "not authorized", "无权")
    ):
        return "denied", "账号缺少此接口权限，请在 Tushare 权限中心提升积分或开通对应权限后重试。"
    return "unavailable", "连接或服务异常，暂时无法确认；请检查网络并重试。"


def _query_date_window(query: AccessQuery) -> tuple[datetime.date | None, datetime.date | None]:
    """Read the requested trading-day bounds from a probe query's date strings.

    The probe must validate its sample against the very window it asked for;
    otherwise a stale prior-session row can pass and the real download, which
    clips to the requested dates, ends up empty.
    """

    def _bound(value: object) -> datetime.date | None:
        text = str(value or "").strip().replace("-", "")
        if len(text) < 8 or not text[:8].isdigit():
            return None
        try:
            return datetime.date(int(text[:4]), int(text[4:6]), int(text[6:8]))
        except ValueError:
            return None

    return _bound(query.params.get("start_date")), _bound(query.params.get("end_date"))


def _read_check(
    client: ProbeClient, query: AccessQuery
) -> tuple[dict[str, Any], pd.DataFrame | None]:
    row = {"endpoint": query.endpoint, "label": query.label}
    try:
        frame = client.query(query.endpoint, fields=",".join(query.columns), **query.params)
    except Exception as error:
        status, message = _failure_status(error, endpoint=query.endpoint)
        return {**row, "status": status, "message": message}, None
    if frame is None or frame.empty:
        return {
            **row,
            "status": "unconfirmed",
            "message": "未返回样本，无法确认权限；空响应不等于权限不足。",
        }, frame
    required = query.required_columns or query.columns
    if not set(required).issubset(frame.columns):
        return {**row, "status": "incompatible", "message": "返回字段不完整，暂不能接入。"}, frame
    if query.endpoint == "stk_mins":
        expected_asset = str(query.params.get("ts_code") or "").strip().upper()
        window_start, window_end = _query_date_window(query)
        try:
            normalized, field_error = normalize_tushare_minute_frame(
                frame,
                expected_asset,
                start_date=window_start,
                end_date=window_end,
            )
        except Exception:
            # A malformed optional minute sample must never fail the whole probe.
            return {
                **row,
                "status": "incompatible",
                "message": "返回样本时间格式无法解析，暂不能接入。",
            }, frame
        if field_error is not None:
            return {
                **row,
                "status": "incompatible",
                "message": f"{field_error}，暂不能接入。",
            }, frame
        if normalized.empty:
            return {
                **row,
                "status": "incompatible",
                "message": "返回样本缺少请求窗口内的有效时间戳或价格，暂不能接入。",
            }, frame
    if query.endpoint == "rt_k" and not any(
        compatible_snapshot(record)
        for record in cast(list[dict[str, Any]], frame.to_dict("records"))
    ):
        return {
            **row,
            "status": "unconfirmed",
            "message": "接口有响应，但尚无有效价格和完整时间戳；请在交易时段重试。",
        }, frame
    return {**row, "status": "ok", "message": "样本检查通过。"}, frame


def access_fingerprint(
    token: str, start: datetime.date | str | None, source: str = "tushare"
) -> str:
    """Bind saved results to credentials and the first download window without saving the token."""
    return hashlib.sha256(f"{source}\0{token}\0{start}".encode()).hexdigest()


def create_probe_client(token: str) -> ProbeClient:
    """Use explicit credentials and bounded calls without changing SDK-global state."""
    return cast(ProbeClient, ts.pro_api(token=token, timeout=5))


def _probe_baostock_minute(
    sample_day: datetime.date,
    *,
    fetcher: Any | None = None,
    label: str = "30 分钟历史线（BaoStock）",
) -> dict[str, Any]:
    """Probe one bounded 30-minute sample from BaoStock."""
    owned = fetcher is None
    if owned:
        from quantide.data.fetchers.baostock_minute import BaostockMinuteFetcher

        active_fetcher: Any = BaostockMinuteFetcher()
    else:
        active_fetcher = fetcher
    probe_end = min(sample_day + datetime.timedelta(days=10), datetime.date.today())
    probe_start = max(sample_day - datetime.timedelta(days=5), datetime.date(2020, 1, 2))
    if probe_start > probe_end:
        probe_start = probe_end - datetime.timedelta(days=10)
    try:
        frame = active_fetcher.fetch_minute_bars(
            SAMPLE_ASSET, probe_start, probe_end, frequency="30"
        )
        if frame is not None and len(frame) > 0:
            return {
                "endpoint": "baostock_minute30",
                "label": label,
                "status": "ok",
                "message": "样本检查通过（30 分钟线由 BaoStock 自动提供）。",
            }
        return {
            "endpoint": "baostock_minute30",
            "label": label,
            "status": "unconfirmed",
            "message": "未返回 30 分钟样本，可能是非交易日或服务繁忙；下载时将自动重试。",
        }
    except Exception as error:
        return {
            "endpoint": "baostock_minute30",
            "label": label,
            "status": "unavailable",
            "message": f"BaoStock 30 分钟连接异常：{type(error).__name__}",
        }
    finally:
        if owned and hasattr(active_fetcher, "close"):
            try:
                active_fetcher.close()
            except Exception:
                pass


def token_fingerprint(token: str) -> str:
    """Hash only the Tushare credential so permission caches can be matched safely."""
    return hashlib.sha256(f"tushare-token\0{token}".encode()).hexdigest()


def _stk_mins_check_status(report: dict[str, Any]) -> str | None:
    """Return the stored ``stk_mins`` check status, lower-cased when present."""
    checks = report.get("checks")
    if not isinstance(checks, list):
        return None
    row = next(
        (item for item in checks if isinstance(item, dict) and item.get("endpoint") == "stk_mins"),
        None,
    )
    if row is None:
        return None
    return str(row.get("status") or "").strip().lower()


def _stk_mins_check_permission(report: dict[str, Any]) -> bool | None:
    """Resolve tri-state permission from ``stk_mins`` check: True / False / None (unknown)."""
    status = _stk_mins_check_status(report)
    if status == "ok":
        return True
    if status == "denied":
        return False
    return None


def _matching_tushare_report(token: str) -> dict[str, Any] | None:
    """Read a stored report bound to this exact credential, ignoring its age."""
    normalized = str(token or "").strip()
    if not normalized:
        return None
    path = ensure_app_config_dir() / "data-source-check.json"
    if not path.is_file():
        return None
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(report, dict):
            return None
        if report.get("source") != "tushare":
            return None
        if report.get("token_fingerprint") != token_fingerprint(normalized):
            return None
        return report
    except (OSError, ValueError, TypeError):
        return None


def _cached_tushare_report(token: str) -> dict[str, Any] | None:
    """Read fresh evidence for this credential only; never probe in a consumer."""
    report = _matching_tushare_report(token)
    if report is None:
        return None
    try:
        checked = datetime.datetime.fromisoformat(str(report["checked_at"]))
        age = (datetime.datetime.now(datetime.UTC) - checked).total_seconds()
        if not (0 <= age < CACHE_SECONDS):
            return None
        return report
    except (ValueError, KeyError, TypeError):
        return None


def cached_tushare_minute_permission(token: str) -> bool | None:
    """Return cached Tushare ``stk_mins`` permission for ``token``, or ``None`` if unknown/stale."""
    return _stk_mins_check_permission(_cached_tushare_report(token) or {})


def known_tushare_minute_denial(token: str) -> bool:
    """Keep a credential-bound ``stk_mins`` denial effective beyond the UI cache TTL.

    The 15-minute cache freshness only governs status-page display.  A detected
    denial is a durable fact for that token until a fresh probe overwrites the
    report or the credential changes; letting it expire mid-backfill routed a
    trial account back to Tushare and stalled every minute asset on retries.
    """
    report = _matching_tushare_report(token)
    return _stk_mins_check_status(report or {}) in {"denied", "rate_limited"}


def cached_quote_access(token: str) -> bool:
    """Require evidence for both snapshots and price bands; not proof of today's coverage."""
    report = _cached_tushare_report(token) or {}
    checks = report.get("checks")
    if not isinstance(checks, list):
        return False
    passed = {
        str(item.get("endpoint"))
        for item in checks
        if isinstance(item, dict) and item.get("status") == "ok"
    }
    return {"rt_k", "stk_limit"} <= passed


def _minute_trial_denied_row(label: str, passed: int, total: int) -> dict[str, Any]:
    return {
        "endpoint": "stk_mins",
        "label": label,
        "status": "denied",
        "message": (
            f"检测到仅具备试用或受限频次（{total} 次高频探测仅通过 {passed} 次），"
            "未开通正式 30 分钟权限；将自动使用 BaoStock。"
        ),
    }


_BURST_FAILURE_PRIORITY = (
    ("invalid_token",),
    ("denied", "rate_limited"),
    ("incompatible",),
)


def _select_priority_failure(results: list[dict[str, Any]]) -> dict[str, Any] | None:
    failures = [row for row in results if row["status"] != "ok"]
    if not failures:
        return None
    for statuses in _BURST_FAILURE_PRIORITY:
        match = next((row for row in failures if row["status"] in statuses), None)
        if match is not None:
            return match
    return failures[0]


def _summarize_minute_burst(
    label: str, results: list[dict[str, Any]], total: int
) -> dict[str, Any]:
    passed = 1 + sum(1 for row in results if row["status"] == "ok")
    failure = _select_priority_failure(results)
    if failure is None and passed >= total:
        return {
            "endpoint": "stk_mins",
            "label": label,
            "status": "ok",
            "message": f"样本与高频探测通过（{total}/{total} 次，已确认正式 30 分钟权限）。",
        }
    if failure is None or failure["status"] in {"denied", "rate_limited"}:
        return _minute_trial_denied_row(label, passed, total)
    if failure["status"] == "invalid_token":
        return failure
    return {
        **failure,
        "message": f"30 分钟高频探测未全部通过（通过 {passed}/{total} 次）：{failure['message']}",
    }


def _probe_tushare_minute_access(
    client: ProbeClient,
    sample_day: str,
    *,
    probe_calls: int = STK_MINS_PROBE_CALLS,
) -> dict[str, Any]:
    """Burst-probe Tushare ``stk_mins`` at 10x trial quota to rule out trial-only accounts."""
    total = max(1, int(probe_calls))
    first_query = _minute_probe_query(sample_day, 0)
    first_row, _ = _read_check(client, first_query)
    if first_row["status"] != "ok" or total == 1:
        return first_row
    stop_event = threading.Event()
    remaining = [_minute_probe_query(sample_day, idx) for idx in range(1, total)]

    def _run_one(query: AccessQuery) -> dict[str, Any] | None:
        if stop_event.is_set():
            return None
        row, _ = _read_check(client, query)
        if row["status"] != "ok":
            stop_event.set()
        return row

    workers = min(STK_MINS_PROBE_CONCURRENCY, len(remaining))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="minute-access") as pool:
        burst_rows = [row for row in pool.map(_run_one, remaining) if row is not None]
    return _summarize_minute_burst(first_query.label, burst_rows, total)


def _probe_tushare_calendar_and_datasets(
    client: ProbeClient, start: datetime.date
) -> tuple[list[dict[str, Any]], datetime.date | None]:
    end = min(start + datetime.timedelta(days=40), datetime.date.today())
    calendar_query = AccessQuery(
        "trade_cal",
        "交易日历",
        ("cal_date", "is_open"),
        {
            "exchange": "SSE",
            "start_date": start.strftime("%Y%m%d"),
            "end_date": end.strftime("%Y%m%d"),
        },
    )
    calendar_check, frame = _read_check(client, calendar_query)
    checks = [calendar_check]
    if calendar_check["status"] != "ok" or frame is None:
        return checks, None
    opened = frame[frame["is_open"].astype(str) == "1"].sort_values("cal_date")
    if opened.empty:
        checks[0].update(status="unconfirmed", message="样本窗口没有交易日，请核对日期后重试。")
        return checks, None
    sample_day = str(opened["cal_date"].iloc[0]).replace("-", "")[:8]
    sample_date = datetime.date(int(sample_day[:4]), int(sample_day[4:6]), int(sample_day[6:8]))
    queries = (
        *_historical_queries(sample_day),
        *_realtime_queries(),
    )
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="data-access") as pool:
        checks.extend(pool.map(lambda query: _read_check(client, query)[0], queries))
    checks.append(_probe_tushare_minute_access(client, sample_day))
    return checks, sample_date


def check_tushare_access(
    token: str,
    start: str | datetime.date,
    *,
    client: ProbeClient | None = None,
    include_minute: bool = True,
    baostock_fetcher: Any | None = None,
) -> dict[str, Any]:
    """Read bounded samples; never bulk download or write SDK tokens."""
    client = client or create_probe_client(token)
    start_date = datetime.date.fromisoformat(str(start))
    checks, sample_date = _probe_tushare_calendar_and_datasets(client, start_date)
    stk_row = next((item for item in checks if item["endpoint"] == "stk_mins"), None)
    stk_status = str(stk_row["status"]) if stk_row else "unconfirmed"
    minute_ready = stk_status == "ok"
    if stk_status == "ok":
        minute_source = "tushare"
    elif stk_status in {"denied", "rate_limited"}:
        minute_source = "baostock"
    else:
        minute_source = "tushare_unconfirmed"
    minute_fallback_ready = False
    should_probe_fallback = (
        not minute_ready
        and include_minute
        and sample_date is not None
        and (client.__class__.__module__.startswith("tushare") or baostock_fetcher is not None)
    )
    if should_probe_fallback and sample_date is not None:
        fallback_row = _probe_baostock_minute(
            sample_date,
            fetcher=baostock_fetcher,
            label="30 分钟历史线（BaoStock 自动兜底）",
        )
        checks.append(fallback_row)
        minute_fallback_ready = fallback_row["status"] == "ok"
    return {
        "source": "tushare",
        "checked_at": datetime.datetime.now(datetime.UTC).isoformat(),
        "fingerprint": access_fingerprint(token, start_date),
        "token_fingerprint": token_fingerprint(token),
        "checks": checks,
        "history_ready": REQUIRED.issubset(
            item["endpoint"] for item in checks if item["status"] == "ok"
        ),
        "realtime_ready": any(
            item["endpoint"] == "rt_k" and item["status"] == "ok" for item in checks
        ),
        "minute_ready": minute_ready,
        "minute_source": minute_source,
        "minute_fallback_ready": minute_fallback_ready,
    }


def load_access_report(state: AppState) -> dict[str, Any] | None:
    """Return a recent result only for the currently saved credentials and download range."""
    path = ensure_app_config_dir() / "data-source-check.json"
    if not path.is_file():
        return None
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(report, dict):
            return None
        checked = datetime.datetime.fromisoformat(report["checked_at"])
        age = (datetime.datetime.now(datetime.UTC) - checked).total_seconds()
        expected = access_fingerprint(
            state.tushare_token, state.history_start_date, state.data_source
        )
        if 0 <= age < CACHE_SECONDS and report["fingerprint"] == expected:
            return cast(dict[str, Any], report)
    except (ValueError, KeyError, TypeError):
        return None
    return None


def check_baostock_access(
    start: str | datetime.date,
    *,
    fetcher: Any | None = None,
    include_minute: bool = True,
) -> dict[str, Any]:
    """Probe the token-free BaoStock daily & 30-minute source with bounded calls."""
    start_date = datetime.date.fromisoformat(str(start)[:10])
    checks: list[dict[str, Any]] = []
    owned = fetcher is None
    if owned:
        from quantide.data.fetchers.baostock_daily import BaostockDailyFetcher

        active_fetcher: Any = BaostockDailyFetcher()
    else:
        active_fetcher = fetcher
    minute_ok = False
    try:
        calendar_frame = active_fetcher.fetch_calendar(start_date)
        checks.append(
            {
                "endpoint": "trade_dates",
                "label": "交易日历",
                "status": "ok" if len(calendar_frame) else "unconfirmed",
                "message": "样本检查通过。" if len(calendar_frame) else "未返回交易日历样本。",
            }
        )
        stocks = active_fetcher.fetch_stock_list()
        checks.append(
            {
                "endpoint": "stock_basic",
                "label": "证券列表",
                "status": "ok" if stocks is not None and len(stocks) else "unconfirmed",
                "message": (
                    "样本检查通过。" if stocks is not None and len(stocks) else "未返回证券样本。"
                ),
            }
        )
        if include_minute and hasattr(active_fetcher, "fetch_minute_bars"):
            minute_row = _probe_baostock_minute(
                max(start_date, datetime.date.today() - datetime.timedelta(days=14)),
                fetcher=active_fetcher,
                label="30 分钟历史线（BaoStock）",
            )
            checks.append(minute_row)
            minute_ok = minute_row["status"] == "ok"
    except Exception as error:
        checks.append(
            {
                "endpoint": "baostock",
                "label": "BaoStock 免积分日线源",
                "status": "unavailable",
                "message": f"连接失败：{type(error).__name__}",
            }
        )
    finally:
        if owned and hasattr(active_fetcher, "close"):
            try:
                active_fetcher.close()
            except Exception:
                pass
    core_endpoints = {"trade_dates", "stock_basic"}
    return {
        "source": "baostock",
        "checked_at": datetime.datetime.now(datetime.UTC).isoformat(),
        "fingerprint": access_fingerprint("", start_date, "baostock"),
        "checks": checks,
        "history_ready": core_endpoints.issubset(
            item["endpoint"] for item in checks if item["status"] == "ok"
        ),
        "realtime_ready": False,
        "minute_ready": False,
        "minute_source": "baostock",
        "minute_fallback_ready": minute_ok,
    }


def ensure_access_report(
    state: AppState, *, force: bool = False, fetcher: Any | None = None
) -> dict[str, Any]:
    """Keep forward navigation and direct download requests on the same validation path."""
    cached = load_access_report(state)
    if cached is not None and not force:
        return cached
    if state.history_start_date is None:
        raise ValueError("历史起始日期未配置，无法检测数据源权限。")
    minute_mode = str(getattr(state, "minute30_mode", "example_pool") or "example_pool")
    include_minute = minute_mode != "none"
    if state.data_source == "baostock" or not str(state.tushare_token or "").strip():
        report = check_baostock_access(
            state.history_start_date,
            fetcher=fetcher,
            include_minute=include_minute,
        )
    elif state.data_source == "tushare":
        report = check_tushare_access(
            state.tushare_token,
            state.history_start_date,
            include_minute=include_minute,
        )
    else:
        raise ValueError("当前向导仅支持检测 Tushare 或 BaoStock；其它历史源请按扩展文档接入。")
    write_json(ensure_app_config_dir() / "data-source-check.json", report)
    return report
