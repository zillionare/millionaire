"""Explicitly authorized single-day observation, entirely separate from the quote bus."""

from __future__ import annotations

import datetime as dt
import re
import threading
from pathlib import Path
from uuid import uuid4

from quantide.core.atomic_files import read_json_dict, write_json
from quantide.core.market_time import market_now
from quantide.providers.quote_plan import NAMES, Feed, binding, parse_plan
from quantide.providers.quote_plan import digest as fingerprint
from quantide.providers.workshop import QuoteError, Row, polling_time
from quantide.service.ai_quote_selection import request_limits
from quantide.service.ai_quote_tools import checked_source, draft_path, draft_root, execute_tool
from quantide.service.ai_studio_store import (
    create_session,
    get_session,
    list_messages,
    quote_sessions,
    update_session,
)
from quantide.service.quote_day import (
    AUCTION,
    accumulate,
    feedback_text,
    history,
    reconcile,
    sample_issue,
)

ACTIVE = {"SCHEDULED", "OBSERVING", "WAITING"}


def saved_plans() -> dict[str, str]:
    """Plans without a conversation remain accessible, including their observation reports."""
    owners = quote_sessions()
    plans = {}
    for path in draft_root().glob("quote_*.json"):
        if not re.fullmatch(r"quote_[0-9a-f]{16}", path.stem) or path.stem in owners:
            continue
        if path.is_symlink() or not path.is_file():
            continue
        vendor = str(read_json_dict(path).get("source"))
        if vendor in NAMES:
            plans[path.stem] = f"{NAMES[vendor]} · {path.stem[-6:]}"
    return plans


def _session_key(session_id: str) -> str:
    session = get_session(session_id)
    if not session or session["artifact_kind"] != "quote_provider":
        raise ValueError("行情会话不存在。")
    return str(session.get("active_factor_id") or "quote_" + session_id)


def _prepare(session_id: str, key: str, action: str) -> None:
    """Recover a conversation that never received a tool call. Never overwrite a draft."""
    from quantide.service.ai_agent import is_session_running

    if is_session_running(session_id) or draft_path(key).exists():
        raise QuoteError("AI 正在工作或已有行情方案，请刷新会话。")
    plan = '{"source":"qt_text"}' if action == "prepare_text" else '{"source":"auto"}'
    args = {"provider_id": key, "plan": plan, "limits": request_limits(list_messages(session_id))}
    result = execute_tool("write_quote_plan", args)
    if not result.get("smoke_check", {}).get("passed"):
        raise QuoteError(result.get("message") or "行情方案格式检查未通过。")
    update_session(session_id, active_factor_id=key)


def _next_day(now: dt.datetime) -> dt.date:
    from quantide.data.models.calendar import calendar

    for offset in range(int(now.time() > AUCTION), 32):
        day = now.date() + dt.timedelta(days=offset)
        if calendar.is_trade_day(day):
            return day
    raise ValueError("未找到下个交易日，请检查本地交易日历。")


def _symbols(text: str) -> list[str]:
    values = sorted(set(text.upper().replace("，", ",").replace(",", " ").split()))
    if issue := sample_issue(values):
        raise ValueError(issue)
    return values


def _report_path(path: Path, digest: str) -> Path:
    return path.with_suffix(f".{digest}.day.json")


def report(path: Path, source: str) -> Row:
    digest = fingerprint(source)
    result = read_json_dict(_report_path(path, digest))
    if result.get("fingerprint") != digest:
        return {}
    if issue := sample_issue(result.get("symbols", [])):
        return {
            "day": result["day"],
            "status": "INCONCLUSIVE",
            "message": "原样本不符合要求，请重新安排观察。" + issue,
        }
    return result


def _compare(state: Row) -> None:
    day = dt.date.fromisoformat(state["day"])
    try:
        references = history(day, state["symbols"])
    except Exception:
        references = {}
    state["status"], state["message"] = reconcile(state, references)


def _receive(state: Row, rows: list[Row], received: dt.datetime) -> None:
    if not rows:
        state["misses"] += 1
        state["message"] = "本次没有可用行情，请检查权限、订阅和接口响应。"
        return
    for row in rows:
        accumulate(state, row, received)
    state["message"] = "仅采样，不向仿真账户发布。"


def _tick(state: Row, feed: Feed, stop: threading.Event, now: dt.datetime) -> None:
    day = dt.date.fromisoformat(state["day"])
    if now.date() > day or (now.date() == day and now.time() >= dt.time(15, 2)):
        _compare(state)
        return
    if now.date() != day or not polling_time(now):
        return
    state["status"] = "OBSERVING"
    try:
        rows = feed.batch(state["symbols"])
    except QuoteError:
        raise
    except Exception:
        rows = []
    if not stop.is_set():
        _receive(state, rows, market_now())


def _save(path: Path, state: Row) -> None:
    state["updated"] = market_now().isoformat(timespec="seconds")
    write_json(_report_path(path, state["fingerprint"]), state)


def _wait_expired(state: Row, now: dt.datetime) -> bool:
    deadline = dt.date.fromisoformat(state["day"]) + dt.timedelta(days=1)
    return state["status"] == "WAITING" and now.date() > deadline


def _new_state(digest: str, symbols: str, endpoint: str) -> Row:
    return {
        "fingerprint": digest,
        "endpoint": endpoint,
        "run_id": uuid4().hex,
        "symbols": _symbols(symbols),
        "assets": {},
        "misses": 0,
        "day": _next_day(market_now()).isoformat(),
        "status": "SCHEDULED",
        "message": "等待交易日 09:25。请保持后台服务运行。",
    }


def _new_feed(source: str, endpoint: str, authorized: bool) -> Feed:
    """Resolve defaults only on start. Resume and activation use the exact tested address."""
    plan = parse_plan(source)
    if plan["source"] == "qt_text":
        from quantide.providers.qt_text import DEFAULT_ENDPOINT

        if not authorized:
            raise QuoteError("请先确认有权使用此行情源。")
        endpoint = endpoint or DEFAULT_ENDPOINT
    feed = Feed(plan, endpoint)
    _check_access(feed)
    return feed


class Observation:
    """One active sampling job. Restart requires renewed user consent, never a silent fetch."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._path: Path | None = None
        self._digest = ""

    def running(self, path: Path, digest: str) -> bool:
        with self._lock:
            return bool(
                self._thread
                and self._thread.is_alive()
                and self._path == path
                and self._digest == digest
            )

    def reopen(self, provider_id: str) -> str:
        """Attach a retained mapping to a fresh conversation without reviving old messages."""
        with self._lock:
            if owner := quote_sessions().get(provider_id):
                return owner
            title = saved_plans().get(provider_id)
            if not title:
                return ""
            new = create_session(
                title, active_factor_id=provider_id, artifact_kind="quote_provider"
            )
            return str(new["session_id"])

    def delete_if_idle(self, session_id: str) -> bool:
        """Take the observation lock before the agent lock, as in analyze()."""
        from quantide.service.ai_agent import delete_idle_session

        with self._lock:
            session = get_session(session_id)
            if (
                session
                and session["artifact_kind"] == "quote_provider"
                and self._thread
                and self._thread.is_alive()
                and self._path == draft_path(_session_key(session_id))
            ):
                return False
            return delete_idle_session(session_id)

    def session_request(
        self,
        session_id: str,
        digest: str,
        action: str,
        symbols: str,
        endpoint: str,
        run_id: str,
        *,
        authorized: bool = False,
    ) -> None:
        with self._lock:
            key = _session_key(session_id)
            if action in {"prepare_text", "prepare_auto"}:
                _prepare(session_id, key, action)
            elif action == "analyze":
                self.analyze(session_id, digest, run_id)
            else:
                self.request(key, digest, action, symbols, endpoint, run_id, authorized=authorized)

    def analyze(self, session_id: str, digest: str, run_id: str) -> None:
        """Send the displayed batch to the original session only on explicit request."""
        from quantide.service.ai_agent import start_agent_round
        from quantide.service.ai_assistant import load_ai_assistant_config

        config = load_ai_assistant_config()
        if not config or not config.base_url or not config.model:
            raise ValueError("请先配置 AI 助手。")
        with self._lock:
            path = draft_path(_session_key(session_id))
            source = checked_source(path, digest)
            state = report(path, source)
            if (
                not run_id
                or state.get("run_id") != run_id
                or state.get("status") != "FAIL"
                or not state.get("differences")
            ):
                raise QuoteError("本次观察没有可发送的样本差异，请刷新会话。")
            _bound_feed(source, state)
            start_agent_round(session_id, feedback_text(state), config, require_idle=True)

    def request(
        self,
        provider_id: str,
        digest: str,
        action: str,
        symbols: str = "",
        endpoint: str = "",
        run_id: str = "",
        *,
        authorized: bool = False,
    ) -> None:
        path = draft_path(provider_id)
        with self._lock:
            if action == "stop" and self.running(path, digest):
                self._stop.set()
                return
            if self._thread and self._thread.is_alive():
                raise ValueError("已有观察任务，请先停止或等待完成。")
            source = checked_source(path, digest)
            state = report(path, source)
            if action == "activate":
                _activate(path, source, state, run_id)
                return
            if action == "compare" and state.get("status") == "WAITING":
                _compare(state)
                _save(path, state)
                return
            if action == "start":
                feed = _new_feed(source, endpoint, authorized)
                state = _new_state(digest, symbols, feed.endpoint)
                state["identity"] = binding(source, feed.endpoint)
            elif action != "resume" or state.get("status") not in ACTIVE:
                raise ValueError("任务状态已经改变，请刷新会话。")
            self._start(path, source, state)

    def _start(self, path: Path, source: str, state: Row) -> None:
        _save(path, state)
        self._path, self._digest = path, state["fingerprint"]
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._observe, args=(path, source, state), name="quote-observation", daemon=True
        )
        self._thread.start()

    def _observe(self, path: Path, source: str, state: Row) -> None:
        try:
            self._loop(path, source, state)
        except QuoteError as exc:
            state.update(status="FAIL", message=str(exc))
        except Exception:
            state.update(status="INCONCLUSIVE", message="观察中断，请检查草稿、日历和数据目录。")
        _save(path, state)

    def _loop(self, path: Path, source: str, state: Row) -> None:
        feed = _bound_feed(source, state)
        while not self._stop.is_set():
            now = market_now()
            if path.read_text(encoding="utf-8") != source:
                state.update(status="INCONCLUSIVE", message="草稿已变更，旧观察停止。")
                break
            _tick(state, feed, self._stop, now)
            if state["status"] not in ACTIVE or _wait_expired(state, now):
                break
            if state["status"] != "SCHEDULED":
                _save(path, state)
            delay = 300 if state["status"] == "WAITING" else 60 - market_now().second
            self._stop.wait(delay)

    def shutdown(self) -> None:
        with self._lock:
            self._stop.set()
            worker = self._thread
        if worker:
            worker.join(timeout=6)


observation = Observation()


def observation_context(provider_id: str) -> str:
    path = draft_path(provider_id)
    if not path.is_file():
        return "尚无草稿。"
    state = report(path, path.read_text(encoding="utf-8"))
    if not state:
        return "尚无当日对照证据；离线样例通过不等于行情可用。"
    if state.get("differences"):
        return f"最近一次观察记录：{state['day']} FAIL，样本不一致。以本轮用户发送的差异为准。"
    return f"最近一次观察记录：{state['day']} {state['status']} {state['message']}"


def _check_access(feed: Feed) -> None:
    if feed.plan["source"] == "tencent":
        from quantide.config.tencent_trial import trial_status

        if not trial_status().enabled:
            raise QuoteError("腾讯演示未启用或已到期，请选择有权使用的其他行情源。")
    if feed.plan["source"] == "tushare":
        from quantide.config.settings import get_tushare_token

        if not get_tushare_token():
            raise QuoteError("请先在系统设置配置 Tushare，并确认有实时快照权限。")


def _bound_feed(source: str, state: Row) -> Feed:
    if state.get("identity") != binding(source, state["endpoint"]):
        raise QuoteError("观察方案已改变，请重新安排观察。")
    return Feed(parse_plan(source), state["endpoint"])


def _activate(path: Path, source: str, state: Row, run_id: str) -> None:
    from quantide.config.realtime_source import select_workshop

    if not run_id or state.get("run_id") != run_id or state.get("status") != "PASS":
        raise QuoteError("当前方案未通过一日观察，不能启用。")
    feed = _bound_feed(source, state)
    _check_access(feed)
    _compare(state)
    if state["status"] != "PASS":
        _save(path, state)
        raise QuoteError("日线对照结果已改变：" + state["message"])
    select_workshop(source, feed.endpoint, state["identity"])
