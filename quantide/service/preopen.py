"""Pre-open reference data for all quote publishers, independent of rt_k permission."""

import datetime as dt
import threading
from typing import Any

from loguru import logger

from quantide.config.settings import get_data_source, get_tushare_token
from quantide.core.market_time import market_now
from quantide.core.scheduler import scheduler
from quantide.data.fetchers.registry import get_data_fetcher
from quantide.data.models.calendar import calendar
from quantide.data.opening_factors import opening_factors
from quantide.service.scheduled_jobs import remove_owned_jobs

REQUIREMENT = "仿真需配置 Tushare 历史源（至少 3000 积分）以获取盘前复权因子，实时源可另选"


def possible_session(day: dt.date) -> bool:
    """Allow dated requests past a stale calendar; only the feed proves readiness."""
    if day.weekday() >= 5:
        return False
    try:
        return calendar.is_trade_day(day) or day > getattr(calendar, "end", day)
    except (ValueError, RuntimeError):
        return True


class PreopenService:
    """Install only in the application runtime, not in isolated historical replays."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._scheduled = False
        self._jobs = ("preopen_factors", "preopen_factors_retry")

    @staticmethod
    def configured() -> bool:
        return get_data_source() == "tushare" and bool(get_tushare_token().strip())

    def start(self) -> None:
        with self._lock:
            if self._scheduled:
                return
            for job, hour, minute in zip(
                self._jobs, (9, "10-15"), ("20-24,26,30,45", 0), strict=True
            ):
                scheduler.add_job(
                    self.refresh,
                    "cron",
                    hour=hour,
                    minute=minute,
                    id=job,
                    replace_existing=True,
                    coalesce=True,
                    misfire_grace_time=None,
                )
            self._scheduled = True
        self.refresh()

    def stop(self) -> None:
        remove_owned_jobs(self, scheduler, self._jobs)

    def refresh(self) -> bool:
        now = market_now()
        day = now.date()
        if now.time() < dt.time(9, 20) or not self.configured():
            return False
        with self._lock:
            try:
                if not possible_session(day):
                    return False
                fetcher = get_data_fetcher("tushare")
                count = self._fetch(fetcher, day)
                previous = calendar.day_shift(day - dt.timedelta(days=1), 0)
                if previous < day and (
                    not opening_factors.read(previous)
                    or opening_factors.read(day).keys() - opening_factors.read(previous).keys()
                ):
                    self._fetch(fetcher, previous)
                return count > 0
            except Exception as exc:
                logger.warning("{} 盘前复权因子更新失败：{}", day, type(exc).__name__)
                return False

    @staticmethod
    def _fetch(fetcher: Any, day: dt.date) -> int:
        frame, errors = fetcher.fetch_adjust_factor(day)
        count = 0 if errors else opening_factors.publish(day, frame)
        if count:
            logger.info("{} 盘前复权因子已就绪：{} 只", day, count)
        else:
            logger.warning("{} 盘前复权因子未就绪，请检查 adj_factor 权限和交易日", day)
        return count


preopen = PreopenService()


def requires_factors(hub: Any) -> bool:
    """Standalone ports may supply their own virtual time and complete historical bars."""
    return getattr(hub, "preopen", None) is preopen


def require_source(hub: Any) -> None:
    if requires_factors(hub) and not preopen.configured():
        raise ValueError(REQUIREMENT)
