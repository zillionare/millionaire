"""Guard broker delegation for same-session close-window orders."""

from __future__ import annotations

import datetime
from collections.abc import Callable
from typing import Any

from quantide.core.order_execution import BROKER_ORDER_METHODS, stamp_submit_time


class CloseSubmitWindowMissed(RuntimeError):
    """The submission instant is no longer inside the same close window."""


class CloseWindowBroker:
    """Guard every close-window order at the actual delegation boundary."""

    _ORDER_METHODS = BROKER_ORDER_METHODS

    def __init__(
        self,
        broker: Any,
        mark: Callable[[], bool],
        verify: Callable[[], datetime.datetime],
    ) -> None:
        self._broker = broker
        self._mark = mark
        self._verify = verify
        self._marked = False
        self.delegated = 0
        self.missed: CloseSubmitWindowMissed | None = None

    def __getattr__(self, item: str) -> Any:
        return getattr(self._broker, item)

    def _record_attempt(self) -> None:
        if self._marked:
            return
        if not self._mark():
            raise RuntimeError("无法持久化收盘委托领取凭据，拒绝下单")
        self._marked = True

    def __getattribute__(self, item: str) -> Any:
        if item in object.__getattribute__(self, "_ORDER_METHODS"):

            async def guarded(*args: Any, **kwargs: Any) -> Any:
                object.__getattribute__(self, "_record_attempt")()
                try:
                    submit_now = object.__getattribute__(self, "_verify")()
                except CloseSubmitWindowMissed as exc:
                    object.__getattribute__(self, "__dict__")["missed"] = exc
                    raise
                object.__getattribute__(self, "__dict__")["delegated"] += 1
                args, kwargs = stamp_submit_time(args, kwargs, submit_now)
                return await getattr(object.__getattribute__(self, "_broker"), item)(
                    *args, **kwargs
                )

            return guarded
        return object.__getattribute__(self, item)
