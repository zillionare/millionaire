"""Client-side pacing and rate-limit recovery for Tushare interfaces.

Tushare enforces per-interface requests-per-minute limits (``daily_basic``
allows 200 calls per minute).  A historical backfill issues one request per
traded day, so a multi-year initial sync can easily exceed that ceiling; the
source then rejects every remaining day and the whole stage fails.

:class:`RequestPacer` keeps calls below the published rate, halves the rate
after a rejection and blocks the one-minute window before retrying, so a long
backfill completes instead of aborting.  Pacing is purely local: it never
changes stored data and never refunds a reserved slot.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from loguru import logger

from quantide.data.fetchers.budget import DataSourceErrorKind, classify_source_error

#: Tushare rejects ``daily_basic`` above 200 requests/minute; stay below it.
DEFAULT_REQUESTS_PER_MINUTE = 170.0
#: Never throttle below this floor after repeated rejections.
MIN_REQUESTS_PER_MINUTE = 20.0
#: Tushare rate limits reset on a one-minute window; wait slightly longer.
COOLDOWN_SECONDS = 61.0
#: One cooldown + retry per request bounds a throttled day to one minute.
RETRY_ATTEMPTS = 2


def is_rate_limited(error: BaseException | str) -> bool:
    """Return whether the source rejected the call for exceeding its rate."""
    return classify_source_error(error) is DataSourceErrorKind.RATE_LIMITED


@dataclass
class RequestPacer:
    """Serialize requests into a per-minute budget with adaptive slowdown."""

    requests_per_minute: float = DEFAULT_REQUESTS_PER_MINUTE
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    #: Monotonic time of the earliest allowed next request.
    _next_at: float = field(default=0.0, init=False)
    #: Number of rate-limit rejections observed by this pacer.
    penalties: int = field(default=0, init=False)
    #: Serializes slot reservation and cooldown changes across request threads.
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.requests_per_minute <= 0:
            raise ValueError("requests_per_minute must be positive")

    @property
    def interval(self) -> float:
        """Seconds between two requests at the current rate."""
        with self._lock:
            return 60.0 / self.requests_per_minute

    def wait(self) -> None:
        """Sleep until the next slot, re-checking after every wake-up.

        A sleeper must not assume the slot it saw before sleeping is still
        valid: another thread may reserve it, or a rejection may extend the
        cooldown while this thread sleeps.
        """
        while True:
            with self._lock:
                now = self.clock()
                delay = self._next_at - now
                if delay <= 0:
                    self._next_at = now + self.interval
                    return
            self.sleep(delay)

    def slow_down(self) -> float:
        """Halve the rate and block the current minute after a rejection."""
        with self._lock:
            self.penalties += 1
            current = self.requests_per_minute
            # A custom rate below the floor stays where the caller put it; a
            # slowdown must never speed the pacer up.
            self.requests_per_minute = min(current, max(MIN_REQUESTS_PER_MINUTE, current / 2))
            now = self.clock()
            self._next_at = max(self._next_at, now + COOLDOWN_SECONDS)
            return self.requests_per_minute


def call_with_rate_limit_retry[T](
    call: Callable[[], T],
    *,
    pacer: RequestPacer,
    label: str,
    attempts: int = RETRY_ATTEMPTS,
) -> T:
    """Run one endpoint call, waiting out Tushare's window when rejected.

    Non rate-limit failures propagate immediately: they are not made worse by
    waiting, and callers record them per date.
    """
    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    for attempt in range(1, attempts + 1):
        pacer.wait()
        try:
            return call()
        except Exception as exc:
            if not is_rate_limited(exc):
                raise
            rate = pacer.slow_down()
            if attempt >= attempts:
                # The request still failed, but the next request must inherit
                # the lower rate and the cooldown this rejection revealed.
                logger.warning(
                    "Tushare {} 请求受限（第 {} 次，已用完重试），后续按 {:.0f} 次/分钟",
                    label,
                    attempt,
                    rate,
                )
                raise
            logger.warning(
                "Tushare {} 请求受限（第 {} 次），冷却 {:.0f}s 后按 {:.0f} 次/分钟重试",
                label,
                attempt,
                COOLDOWN_SECONDS,
                rate,
            )
    raise AssertionError("unreachable")


__all__ = [
    "COOLDOWN_SECONDS",
    "DEFAULT_REQUESTS_PER_MINUTE",
    "MIN_REQUESTS_PER_MINUTE",
    "RETRY_ATTEMPTS",
    "RequestPacer",
    "call_with_rate_limit_retry",
    "is_rate_limited",
]
