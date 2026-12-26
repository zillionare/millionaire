"""Explicitly authorized single-day observation, entirely separate from the quote bus."""

from __future__ import annotations

import datetime as dt
import errno
import os
import re
import threading
from pathlib import Path
from uuid import uuid4

from loguru import logger

from quantide.core.atomic_files import read_json_dict, write_json
from quantide.core.market_time import market_now
from quantide.core.message import msg_hub
from quantide.core.scheduler import scheduler
from quantide.providers.quote_plan import NAMES, Feed, binding, parse_plan
from quantide.providers.quote_plan import digest as fingerprint
from quantide.providers.workshop import (
    OPEN_RETRIES,
    QuoteError,
    Row,
    await_quote_time,
    opening_minute,
    polling_time,
)
from quantide.service import quote_replay
from quantide.service.ai_quote_tools import checked_source, draft_path, draft_root
from quantide.service.ai_studio_store import (
    create_session,
    get_session,
    quote_sessions,
)
from quantide.service.quote_day import (
    AUCTION,
    TOLERANCE,
    accumulate,
    feedback_text,
    history,
    reconcile,
    sample_issue,
)

ACTIVE = {"SCHEDULED", "OBSERVING", "WAITING"}
_OBSERVATION_END = dt.time(15, 30)
_WATCHDOG = "quote_observation_recovery"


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


def switchable_plans() -> list[dict[str, str]]:
    """Return observed plans that passed and are waiting for explicit activation."""
    from quantide.config.realtime_source import workshop_choice

    selected = str(workshop_choice().get("identity") or "")
    owners = quote_sessions()
    result: list[dict[str, str]] = []
    for path in sorted(draft_root().glob("quote_*.json")):
        if not re.fullmatch(r"quote_[0-9a-f]{16}", path.stem) or not path.is_file():
            continue
        source = path.read_text(encoding="utf-8")
        state = report(path, source)
        if state.get("status") != "PASS" or str(state.get("identity") or "") == selected:
            continue
        result.append(
            {
                "provider_id": path.stem,
                "session_id": owners.get(path.stem, ""),
                "source": str(read_json_dict(path).get("source") or ""),
            }
        )
    return result


def _session_key(session_id: str) -> str:
    session = get_session(session_id)
    if not session or session["artifact_kind"] != "quote_provider":
        raise ValueError("行情会话不存在。")
    return str(session.get("active_factor_id") or "quote_" + session_id)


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


def _previous(state: Row) -> Row:
    """Carry one read-only outcome forward, never an activation or repair receipt."""
    if state.get("status") not in {"FAIL", "INCONCLUSIVE", "PASS"}:
        return dict(state.get("previous") or {})
    return {
        "day": state["day"],
        "status": state["status"],
        "message": state.get("message", ""),
        "updated": state.get("updated", ""),
        "frames": state.get("frames", 0),
        "confirmed": len(state.get("assets", {})),
        "total": len(state.get("symbols", [])),
    }


def report(path: Path, source: str) -> Row:
    digest = fingerprint(source)
    target = _report_path(path, digest)
    result = read_json_dict(target)
    if result.get("fingerprint") != digest:
        return {}
    if issue := sample_issue(result.get("symbols", [])):
        return {
            "day": result["day"],
            "status": "INCONCLUSIVE",
            "message": "原样本不符合要求，请重新安排观察。" + issue,
        }
    if result.get("status") == "PASS" and any(
        not result.get("assets", {}).get(symbol, {}).get("first_received")
        for symbol in result["symbols"]
    ):
        return {
            "day": result["day"],
            "status": "INCONCLUSIVE",
            "message": "旧报告未记录开盘报价接收时间，请重新安排观察。",
        }
    if result.get("status") == "SCHEDULED" and "previous" not in result:
        # Pre-upgrade rescheduling only left the previous outcome in the atomic backup.
        backup = read_json_dict(str(target) + ".bak")
        if backup.get("fingerprint") == digest and backup.get("run_id") != result.get("run_id"):
            result["previous"] = _previous(backup)
    return result


def _compare(state: Row) -> None:
    day = dt.date.fromisoformat(state["day"])
    try:
        references = history(day, state["symbols"])
    except Exception:
        references = {}
    state["status"], state["message"] = reconcile(state, references)
    if state.get("frames") and state["differences"]:
        state["reference_rows"] = {
            symbol: {key: row[key] for key in TOLERANCE}
            for symbol, row in references.items()
            if symbol not in state["unverified"]
        }


def _receive(state: Row, rows: list[Row], received: dt.datetime) -> None:
    if not rows:
        state["misses"] += 1
        state["message"] = "本次没有可用行情，请检查权限、订阅和接口响应。"
        return
    for row in rows:
        accumulate(state, row, received)
    state["message"] = "仅采样，不向仿真账户发布。"


def _unconfirmed(state: Row) -> list[str]:
    return [s for s in state["symbols"] if not state["assets"].get(s, {}).get("auction")]


def _sample(
    state: Row, feed: Feed, stop: threading.Event, path: Path | None, now: dt.datetime
) -> None:
    symbols = state["symbols"]
    if opening_minute(now):
        symbols = _unconfirmed(state)
        if not symbols:
            return
    try:
        rows = feed.batch(symbols)
    except QuoteError:
        if path and (raw := feed.take_payload()) is not None:
            quote_replay.record(path, state, raw, market_now())
            state["protocol_failed"] = True
        raise
    except Exception:
        rows = []
    received = await_quote_time(rows, market_now)
    if stop.is_set():
        return
    if path and (raw := feed.take_payload()) is not None:
        quote_replay.record(path, state, raw, received)
    _receive(state, rows, received)
    if opening_minute(now) and _unconfirmed(state):
        count = len(_unconfirmed(state))
        state["message"] = f"还有 {count} 只证券尚未确认开盘，继续采样。"


def _delay(state: Row, feed: Feed, now: dt.datetime) -> int:
    if state["status"] == "WAITING":
        return 300
    if (
        state["status"] == "OBSERVING"
        and opening_minute(now)
        and feed.plan["source"] in {"wire", "qt_text"}
        and _unconfirmed(state)
    ):
        for second in OPEN_RETRIES:
            if second - now.second >= 10:
                return second - now.second
    return 60 - now.second


def _tick(
    state: Row, feed: Feed, stop: threading.Event, now: dt.datetime, path: Path | None = None
) -> None:
    day = dt.date.fromisoformat(state["day"])
    if now.date() > day or (now.date() == day and now.time() >= _OBSERVATION_END):
        state["status"] = "WAITING"
        state["message"] = "观察采样已结束，等待日线同步完成后自动对照。"
        return
    if now.date() != day or not polling_time(now):
        return
    state["status"] = "OBSERVING"
    _sample(state, feed, stop, path, now)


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
    if plan["source"] in {"qt_text", "wire"}:
        from quantide.providers.qt_text import DEFAULT_ENDPOINT

        if not authorized:
            raise QuoteError("请先确认有权使用此行情源。")
        endpoint = endpoint or plan.get("endpoint", DEFAULT_ENDPOINT)
    feed = Feed(plan, endpoint)
    _check_access(feed)
    return feed


class Observation:
    """One active sampling job, resumed from its durable observation record."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._path: Path | None = None
        self._digest = ""
        self._subscribed = False
        self._pause_requested = False
        self._comparison_due = False

    def start(self) -> None:
        """Subscribe to maintenance completion and resume pending observations."""
        from quantide.service.data_sync import DATA_SYNC_COMPLETED_TOPIC

        with self._lock:
            if not self._subscribed:
                scheduler.add_job(
                    self._recover_worker,
                    "interval",
                    seconds=30,
                    id=_WATCHDOG,
                    replace_existing=True,
                    max_instances=1,
                    coalesce=True,
                )
                msg_hub.subscribe(DATA_SYNC_COMPLETED_TOPIC, self._on_sync_completed)
                self._subscribed = True
            self.resume_pending()

    def _recover_worker(self) -> None:
        """Check saved schedules that outlive a worker while the app remains up."""
        with self._lock:
            if self._subscribed:
                self.resume_pending()

    def _persist_pause(self, path: Path, digest: str, state: Row) -> bool:
        if not self._pause_requested or self._path != path or self._digest != digest:
            return False
        if not state.get("paused"):
            state["paused"] = True
            _save(path, state)
        return True

    def resume_pending(self) -> None:
        """Resume the one durable observation that was scheduled before a restart."""
        if self._thread and self._thread.is_alive():
            return
        for path in sorted(draft_root().glob("quote_*.json")):
            if (
                path.is_symlink()
                or not path.is_file()
                or not re.fullmatch(r"quote_[0-9a-f]{16}", path.stem)
            ):
                continue
            try:
                source = path.read_text(encoding="utf-8")
                digest = fingerprint(source)
                state = report(path, source)
                if self._persist_pause(path, digest, state):
                    continue
                if not state.get("run_id") or state.get("paused"):
                    continue
                if state.get("status") not in {"SCHEDULED", "OBSERVING"}:
                    continue
                logger.info(
                    "恢复实时行情观察 {} run={} pid={}", path.stem, state["run_id"], os.getpid()
                )
                self.request(path.stem, digest, "resume", run_id=state["run_id"])
                return
            except (OSError, ValueError, KeyError, TypeError, QuoteError) as exc:
                logger.warning("恢复实时行情观察失败 {}: {}", path.stem, exc)

    def auto_schedule(self, provider_id: str, digest: str, *, endpoint: str = "") -> str:
        """Schedule observation immediately after a plan passes local validation."""
        from quantide.service.quote_day import DEFAULT_SYMBOLS

        path = draft_path(provider_id)
        if self.running(path, digest):
            return "已通过本地校验，观察任务正在运行。"
        self.request(
            provider_id,
            digest,
            "start",
            ", ".join(DEFAULT_SYMBOLS),
            endpoint,
            authorized=True,
        )
        return "已通过本地校验并自动安排一日观察。"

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
        from quantide.service.ai_agent import is_session_running

        with self._lock:
            key = _session_key(session_id)
            if action in {"start", "resume"} and is_session_running(session_id):
                raise QuoteError("请等 AI 完成本轮工作后再安排观察。")
            if action.startswith("prepare_"):
                raise QuoteError("请刷新会话，让 AI 查阅资料后生成方案。")
            if action == "analyze":
                self.analyze(session_id, digest, run_id)
            elif action == "accept_review":
                path = draft_path(key)
                source = checked_source(path, digest)
                _activate(path, source, report(path, source), run_id, review=True)
            else:
                self.request(key, digest, action, symbols, endpoint, run_id, authorized=authorized)

    def analyze(self, session_id: str, digest: str, run_id: str) -> None:
        """Bind automatic feedback and manual retries to the original observation."""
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
                or not (state.get("differences") or state.get("protocol_failed"))
            ):
                raise QuoteError("本次观察没有可发送的样本差异，请刷新会话。")
            _bound_feed(source, state)
            text = (
                "请根据本次观察的行情读取错误核对资料、修正方案并重新检查样例。"
                if state.get("protocol_failed")
                else feedback_text(state)
            )
            replay = None
            if parse_plan(source)["source"] == "wire":
                replay = quote_replay.Repair.open(path, source, state)
                text += replay.instruction()
            start_agent_round(session_id, text, config, require_idle=True, replay=replay)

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
                self._pause_requested = True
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
                previous = _previous(state)
                state = _new_state(digest, symbols, feed.endpoint)
                state["previous"] = previous
                state["identity"] = binding(source, feed.endpoint)
            elif (
                action != "resume"
                or state.get("status") not in ACTIVE
                or (run_id and run_id != state.get("run_id"))
            ):
                raise ValueError("任务状态已经改变，请刷新会话。")
            self._start(path, source, state)

    def _start(self, path: Path, source: str, state: Row) -> None:
        self._pause_requested = False
        self._comparison_due = False
        state.pop("paused", None)
        _save(path, state)
        self._path, self._digest = path, state["fingerprint"]
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._observe, args=(path, source, state), name="quote-observation", daemon=True
        )
        self._thread.start()

    def _pause_after_shortage(self, path: Path, state: Row) -> None:
        with self._lock:
            if self._pause_requested:
                state["paused"] = True
                try:
                    _save(path, state)
                except OSError:
                    logger.warning("保存暂停状态失败，等待文件句柄恢复")

    def _observe(self, path: Path, source: str, state: Row) -> None:
        logger.info(
            "行情观察线程启动 run={} pid={} day={}", state.get("run_id"), os.getpid(), state["day"]
        )
        try:
            self._loop(path, source, state)
        except QuoteError as exc:
            state.update(status="FAIL", message=str(exc))
        except Exception as exc:
            logger.error(
                "行情观察异常退出 run={} error={}", state.get("run_id"), type(exc).__name__
            )
            if isinstance(exc, OSError) and exc.errno in {errno.EMFILE, errno.ENFILE}:
                # A descriptor shortage can even prevent saving a new report.
                # Keep the durable schedule eligible for the watchdog.
                logger.warning("文件句柄不足，保留观察进度并等待恢复 run={}", state.get("run_id"))
                self._pause_after_shortage(path, state)
                return
            state.update(status="INCONCLUSIVE", message="观察中断，请检查草稿、日历和数据目录。")
        self._finish_sampling(path, state)

    def _finish_sampling(self, path: Path, state: Row) -> None:
        with self._lock:
            if self._pause_requested and state["status"] in ACTIVE:
                state["paused"] = True
            if self._thread is threading.current_thread():
                self._thread = None
            if self._comparison_due and state["status"] == "WAITING" and not state.get("paused"):
                self._finish_comparison(path, state)
            else:
                _save(path, state)
        logger.info(
            "行情观察线程退出 run={} status={} paused={} frames={}",
            state.get("run_id"),
            state["status"],
            state.get("paused", False),
            state.get("frames", 0),
        )
        if state.get("protocol_failed") and not self._stop.is_set():
            # A decoder failure ends sampling before the daily sync event.
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None
                self._auto_feedback(path, state)

    def _loop(self, path: Path, source: str, state: Row) -> None:
        feed = _bound_feed(source, state)
        while not self._stop.is_set():
            now = market_now()
            if path.read_text(encoding="utf-8") != source:
                state.update(status="INCONCLUSIVE", message="草稿已变更，旧观察停止。")
                break
            scheduled = state["status"] == "SCHEDULED"
            _tick(state, feed, self._stop, now, path)
            if scheduled and state["status"] == "OBSERVING":
                logger.info(
                    "行情观察首次采样 run={} 证券数={}", state.get("run_id"), len(state["assets"])
                )
            if state["status"] == "WAITING":
                break
            if state["status"] not in ACTIVE or _wait_expired(state, now):
                break
            if state["status"] != "SCHEDULED":
                _save(path, state)
            self._stop.wait(_delay(state, feed, market_now()))

    def shutdown(self) -> None:
        with self._lock:
            self._stop.set()
            worker = self._thread
            if self._subscribed:
                from quantide.service.data_sync import DATA_SYNC_COMPLETED_TOPIC

                scheduler.remove_job(_WATCHDOG)
                msg_hub.unsubscribe(DATA_SYNC_COMPLETED_TOPIC, self._on_sync_completed)
                self._subscribed = False
        if worker:
            worker.join(timeout=6)

    def _on_sync_completed(self, payload: object) -> None:
        """Compare after a successful daily maintenance completion event."""
        if not isinstance(payload, dict) or not payload.get("completed"):
            return
        now = market_now()
        with self._lock:
            for path, state in self._pending_comparisons(now.date()):
                if state["day"] == now.date().isoformat() and now.time() < _OBSERVATION_END:
                    continue
                if self.running(path, state["fingerprint"]):
                    # Hand off to the sole writer, including a sync racing the last tick.
                    self._comparison_due = True
                    continue
                if self._pause_requested and self._path == path:
                    continue
                self._finish_comparison(path, state)

    def _finish_comparison(self, path: Path, state: Row) -> None:
        _compare(state)
        _save(path, state)
        if state.get("status") == "FAIL":
            self._auto_feedback(path, state)

    @staticmethod
    def _pending_comparisons(today: dt.date) -> list[tuple[Path, Row]]:
        pending: list[tuple[Path, Row]] = []
        for path in sorted(draft_root().glob("quote_*.json")):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                source = path.read_text(encoding="utf-8")
                state = report(path, source)
                if state.get("paused"):
                    continue
                day = dt.date.fromisoformat(str(state.get("day")))
            except (OSError, ValueError, TypeError):
                continue
            if state.get("status") in {"WAITING", "OBSERVING"} and day <= today:
                pending.append((path, state))
        return pending

    def _auto_feedback(self, path: Path, state: Row) -> None:
        """Send one failed comparison to the owning AI session automatically."""
        if state.get("auto_feedback_sent"):
            return
        session_id = quote_sessions().get(path.stem)
        if not session_id:
            return
        try:
            state["auto_feedback_sent"] = True
            _save(path, state)
            self.analyze(session_id, str(state["fingerprint"]), str(state["run_id"]))
        except Exception as exc:
            state["auto_feedback_sent"] = False
            state["auto_feedback_error"] = str(exc)
            _save(path, state)


observation = Observation()


def observation_context(provider_id: str) -> str:
    path = draft_path(provider_id)
    if not path.is_file():
        return "尚无草稿。"
    state = report(path, path.read_text(encoding="utf-8"))
    if not state:
        return "尚无当日对照证据；离线样例通过不等于行情可用。"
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


def _activate(path: Path, source: str, state: Row, run_id: str, *, review: bool = False) -> None:
    from quantide.config.realtime_source import select_workshop

    allowed = {"PASS", "REVIEW"} if review else {"PASS"}
    if not run_id or state.get("run_id") != run_id or state.get("status") not in allowed:
        raise QuoteError("当前方案未达到可启用状态，不能启用。")
    feed = _bound_feed(source, state)
    _check_access(feed)
    _compare(state)
    if state["status"] not in allowed:
        _save(path, state)
        raise QuoteError("日线对照结果已改变：" + state["message"])
    if review:
        state["review_acknowledged"] = True
        _save(path, state)
    select_workshop(source, feed.endpoint, state["identity"])
