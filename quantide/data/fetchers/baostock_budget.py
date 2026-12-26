"""Durable, process-safe quota and freeze evidence for BaoStock history requests."""

import datetime
import json
import time
import uuid
from pathlib import Path
from typing import Any, cast

from filelock import FileLock

from quantide.core.atomic_files import write_json
from quantide.core.market_time import market_now

# Local safety margins, not BaoStock-published per-second limits.
DAILY_CAP = 45_000
QUERY_INTERVAL = 0.25
RECONNECT_DELAY = 2.0


class BaostockThrottledError(RuntimeError):
    """A request cannot proceed within the source quota or freeze policy."""


def blacklist_id(state: dict[str, Any]) -> str:
    """Older budgets did not distinguish a ban from a transient throttle."""
    if "blacklist_id" in state:
        return str(state["blacklist_id"])
    if state.get("freezes") and state.get("blocked_until"):
        return str(state["blocked_until"])
    return ""


class BaostockBudget:
    """Reserve requests before networking; a crash never refunds a reservation."""

    def __init__(self, path: str | Path, limit: int) -> None:
        self.path = Path(path)
        self.limit = min(int(limit), DAILY_CAP)
        if self.limit <= 0:
            raise ValueError("BaoStock daily budget must be positive")

    def _load(self) -> dict[str, Any]:
        now = market_now()
        state = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        state["blacklist_id"] = blacklist_id(state)
        if state.get("day") != now.date().isoformat():
            state.update(day=now.date().isoformat(), used=0, sessions=0)
        if state.get("year") != now.year:
            state.update(year=now.year, freezes=0)
        return cast(dict[str, Any], state)

    def _locked(self) -> FileLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return FileLock(str(self.path) + ".transaction.lock", timeout=60)

    def status(self) -> dict[str, Any]:
        with self._locked():
            return self._load()

    def _require_available(
        self, state: dict[str, Any], *, login: bool = False, probe: str = ""
    ) -> None:
        blocked = blacklist_id(state)
        if probe and (not login or probe != blocked):
            raise BaostockThrottledError("解封验证已失效，请刷新页面")
        if blocked and not probe:
            raise BaostockThrottledError("BaoStock 黑名单保护已暂停自动访问，请在数据源页确认解封")
        until = state.get("blocked_until")
        if not probe and until and market_now() < datetime.datetime.fromisoformat(until):
            raise BaostockThrottledError(f"BaoStock 黑名单冻结/冷却期至 {until}")
        if state.get("used", 0) >= self.limit:
            raise BaostockThrottledError(f"BaoStock 今日请求预算已用尽（上限 {self.limit}）")
        # Charge both login and logout up front, even if the connection fails.
        # Keep the old per-query counter for existing profiles and custom budgets.
        reserved = state.get("used", 0) + 2 * state.get("sessions", 0)
        if reserved + (3 if login else 1) > DAILY_CAP:
            raise BaostockThrottledError("BaoStock 今日请求预算已用尽（含登录、登出和翻页）")

    def check(self) -> None:
        with self._locked():
            self._require_available(self._load())

    def consume(self, *, login: bool = False, probe: str = "") -> None:
        with self._locked():
            state = self._load()
            self._require_available(state, login=login, probe=probe)
            now = market_now()
            key = "next_login" if login else "next_query"
            if state.get(key):
                wait = (datetime.datetime.fromisoformat(state[key]) - now).total_seconds()
                if wait > 0:
                    time.sleep(min(wait, RECONNECT_DELAY))
                    state = self._load()
                    self._require_available(state, login=login, probe=probe)
            if probe:
                # Invalidate duplicate submissions before contacting the server.
                state["blacklist_id"] = uuid.uuid4().hex
            counter = "sessions" if login else "used"
            state[counter] = state.get(counter, 0) + 1
            delay = RECONNECT_DELAY if login else QUERY_INTERVAL
            state[key] = (market_now() + datetime.timedelta(seconds=delay)).isoformat()
            write_json(self.path, state)

    def disconnected(self) -> None:
        """Keep other processes from reconnecting immediately after a close."""
        with self._locked():
            state = self._load()
            state["next_login"] = (
                market_now() + datetime.timedelta(seconds=RECONNECT_DELAY)
            ).isoformat()
            write_json(self.path, state)

    def confirm_access(self) -> None:
        """Clear the ban after a successful manual login under the socket locks."""
        with self._locked():
            state = self._load()
            state["blacklist_id"] = ""
            state.pop("blocked_until", None)
            write_json(self.path, state)

    def freeze(self, *, blacklisted: bool = False) -> str:
        with self._locked():
            state = self._load()
            if blacklisted:
                state["blacklist_id"] = uuid.uuid4().hex
            state["freezes"] = state.get("freezes", 0) + 1
            state["blocked_until"] = (
                market_now() + datetime.timedelta(hours=6 * state["freezes"], minutes=5)
            ).isoformat()
            write_json(self.path, state)
            return str(state["blocked_until"])
