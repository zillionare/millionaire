"""Read-only observation of this installation's local BaoStock request budget.

BaoStock publishes no quota endpoint (see ``docs/data-providers.md``), so this
module only reports what *this* installation has recorded locally. It never
infers a remote remaining quota, never fabricates a precise number, never
claims the *effective* daily limit of a download task it cannot see, and never
mutates the budget store while a page is being rendered.
"""

from __future__ import annotations

import datetime
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from quantide.config.paths import get_app_config_dir
from quantide.core.market_time import market_now
from quantide.data.fetchers.baostock_budget import blacklist_id
from quantide.data.fetchers.baostock_minute import DEFAULT_DAILY_BUDGET

BUDGET_FILENAME = "baostock-budget.json"
REMOTE_QUOTA_NOTE = "BaoStock 未提供公开额度接口，远端剩余预算无法展示"
OPEN_NOTE = "本地观测"
LIMIT_SCOPE_NOTE = (
    f"日预算上限由下载任务配置决定（代码默认 {DEFAULT_DAILY_BUDGET} 次，不一定是本次生效值）"
)
_MAX_BYTES = 256 * 1024


@dataclass(frozen=True)
class BaostockUsage:
    """A display-only summary of the local BaoStock budget record."""

    state: str  # "ok" | "no_record" | "unreadable"
    used_today: int | None = 0
    limit: int = DEFAULT_DAILY_BUDGET
    day: str = ""
    stale: bool = False
    blocked_until: str = ""
    blacklist_id: str = ""


def budget_path() -> Path:
    """Return the local BaoStock budget file for the active app config dir."""
    return get_app_config_dir() / BUDGET_FILENAME


def _read_text(path: Path) -> str:
    """Read at most ``_MAX_BYTES`` from a regular file; raise OSError otherwise."""
    descriptor = os.open(
        path,
        os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0),
    )
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES:
            raise OSError("not a bounded regular file")
        raw = os.read(descriptor, _MAX_BYTES + 1)
    finally:
        os.close(descriptor)
    if len(raw) > _MAX_BYTES:
        raise OSError("record grew past the size guard")
    return raw.decode("utf-8")


def _parse_used(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0:
        return None
    return value


def _parse_day(value: object) -> datetime.date | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        return None


def _active_freeze(value: object, now: datetime.datetime) -> str:
    if not isinstance(value, str) or not value:
        return ""
    try:
        until = datetime.datetime.fromisoformat(value)
        if until > now:
            return value
    except (ValueError, TypeError):
        return ""
    return ""


def read_local_usage(
    path: Path | None = None,
    *,
    now: datetime.datetime | None = None,
) -> BaostockUsage:
    """Read the local budget record without ever raising or writing."""
    target = path if path is not None else budget_path()
    moment = now if now is not None else market_now()

    try:
        raw = _read_text(target)
    except FileNotFoundError:
        return BaostockUsage(state="no_record")
    except (OSError, UnicodeDecodeError):
        return BaostockUsage(state="unreadable", used_today=None)

    try:
        payload = json.loads(raw)
    except ValueError:
        return BaostockUsage(state="unreadable", used_today=None)
    if not isinstance(payload, dict):
        return BaostockUsage(state="unreadable", used_today=None)

    day_value = payload.get("day")
    day = _parse_day(day_value)
    used = _parse_used(payload.get("used"))
    sessions = _parse_used(payload.get("sessions", 0))
    if day is None or used is None or sessions is None:
        return BaostockUsage(state="unreadable", used_today=None)

    today = moment.date()
    stale = day != today
    return BaostockUsage(
        state="ok",
        used_today=0 if stale else used + 2 * sessions,
        day=day.isoformat(),
        stale=stale,
        blocked_until=_active_freeze(payload.get("blocked_until"), moment),
        blacklist_id=blacklist_id(payload),
    )


def usage_lines(usage: BaostockUsage) -> tuple[str, str]:
    """Render a headline and detail line for any usage state.

    Only the local reservation count is presented. The daily limit is named as
    a code default, never as this run's effective limit, and the remote
    remaining budget is always reported as not displayable.
    """
    if usage.state == "unreadable":
        headline = f"{OPEN_NOTE}：BaoStock 用量记录无法读取"
    elif usage.state == "no_record":
        headline = f"{OPEN_NOTE}：今日尚无 BaoStock 请求记录"
    elif usage.stale:
        headline = f"{OPEN_NOTE}：最近记录 {usage.day}，今日暂无请求"
    else:
        headline = f"{OPEN_NOTE}：BaoStock 今日已用 {usage.used_today} 次"

    detail = f"仅本机计数，{LIMIT_SCOPE_NOTE}；{REMOTE_QUOTA_NOTE}。"
    if usage.blacklist_id:
        detail += "黑名单保护已暂停自动访问，请联系 BaoStock 管理员解封。"
    elif usage.blocked_until:
        detail += f"本地记录显示请求冻结至 {usage.blocked_until}。"
    return headline, detail


def throttle_diagnostic_text(usage: BaostockUsage | None = None) -> str:
    """Return a diagnostic line only when BaoStock throttling/freeze is active."""
    current = usage if usage is not None else read_local_usage()
    if current.blacklist_id:
        return (
            "BaoStock 黑名单保护已暂停自动访问。请在官网核实出口 IP 的限制记录，"
            "联系官方 QQ 群管理员解封，然后在系统维护的数据源页验证连接。"
        )
    if not current.blocked_until:
        return ""
    used = f"（本机今日已预留 {current.used_today} 次）" if current.used_today is not None else ""
    return (
        f"BaoStock 已触发限流保护{used}，本机暂停请求至 {current.blocked_until}，"
        "到期后可重试。若 IP 被列入黑名单，请联系 BaoStock 管理员解封。"
    )


def active_minute_uses_baostock() -> bool:
    """Return True unless Tushare is configured with confirmed ``stk_mins`` permission."""
    from quantide.config.settings import get_data_source, get_tushare_token
    from quantide.service.data_source_access import cached_tushare_minute_permission

    try:
        source = str(get_data_source() or "").strip().lower()
        token = str(get_tushare_token() or "").strip()
        if source != "baostock" and token and cached_tushare_minute_permission(token) is True:
            return False
    except Exception:
        return True
    return True


def active_sync_uses_baostock(minute30_mode: str | None = None) -> bool:
    """Return True when the active initialization/sync run actually touches BaoStock."""
    from quantide.data.fetchers.registry import get_data_fetcher

    try:
        fetcher = get_data_fetcher()
        daily_primary = getattr(fetcher, "primary_source_for", None)
        if callable(daily_primary) and str(daily_primary("daily_bars") or "") == "baostock":
            return True
    except Exception:
        return True
    if str(minute30_mode or "").strip() == "none":
        return False
    return active_minute_uses_baostock()
