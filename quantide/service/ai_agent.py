"""Bounded OpenAI-compatible tool-calling agent for the Web factor studio."""

from __future__ import annotations

import asyncio
import contextvars
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast

import httpx
from loguru import logger

from quantide.service import source_references
from quantide.service.ai_assistant import (
    AIAssistantConfig,
    load_ai_assistant_config,
    redact_secrets,
)
from quantide.service.ai_cards import build_card as _card
from quantide.service.ai_factor_tools import TOOL_SCHEMAS, AIToolError, execute_tool
from quantide.service.ai_progress import (
    MODEL_BUDGET_STOP,
    append_repair_cards,
    completed_study,
    phase_name,
    smoke_blocked_result,
    smoke_rejected,
    tool_message,
)
from quantide.service.ai_protocol import (
    DetectedProtocol,
    chat_payload,
    chat_url,
    parse_chat_message,
    parse_responses_message,
    request_headers,
    response_error_detail,
    responses_payload,
    responses_url,
    unsupported_protocol,
)
from quantide.service.ai_protocol import tool_call_parts as _tool_call_parts
from quantide.service.ai_provider_context import (
    REALTIME_GUIDANCE,
    no_comparable_rows,
    realtime_request,
)
from quantide.service.ai_quote_selection import quote_arguments, replacement_pending
from quantide.service.ai_quote_tools import checked_draft_summary
from quantide.service.ai_round_context import round_messages as _round_messages
from quantide.service.ai_studio_store import (
    append_message,
    delete_session,
    get_session,
    update_session,
)
from quantide.service.ai_studio_store import (
    current_factor_id as _current_factor_id,
)
from quantide.service.ai_workbench import FACTOR_PROMPT, WorkbenchProfile, profile_for
from quantide.service.quote_replay import Repair

# Checked before each model request; in-flight calls retain their own hard budgets.
_ROUND_BUDGET_SECONDS = 300.0
_PROTOCOL_CACHE: dict[tuple[str, str], str] = {}

#: The factor prompt is the default for every factor-kind session; the
#: workbench module owns it so all profiles live in one place.
SYSTEM_PROMPT = FACTOR_PROMPT

_ACTIVE: dict[str, threading.Event] = {}
_GENERATION: dict[str, object] = {}
_RUNNING: dict[str, object] = {}
_CANCELLED: dict[str, object] = {}
_ROUND_THREADS: dict[str, threading.Thread] = {}
_ACTIVE_LOCK = threading.RLock()
_PHASE: dict[str, str] = {}
#: The profile of the round running on this thread; set once per round.
_CURRENT_PROFILE: contextvars.ContextVar[WorkbenchProfile | None] = contextvars.ContextVar(
    "workbench_profile", default=None
)


class AIClientError(RuntimeError):
    """Credential-safe model call failure."""

    def __init__(self, code: str, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class AIChatClient:
    """Small synchronous Chat Completions client with structured tools."""

    def __init__(
        self,
        config: AIAssistantConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        schemas: list[dict[str, Any]] | None = None,
    ) -> None:
        self.config = config
        self.transport = transport
        self.schemas = TOOL_SCHEMAS if schemas is None else schemas

    def _cache_key(self) -> tuple[str, str]:
        return (self.config.base_url, self.config.model)

    def _protocols(self) -> list[DetectedProtocol]:
        if self.config.api_protocol != "auto":
            return [self.config.api_protocol]
        cached = _PROTOCOL_CACHE.get(self._cache_key())
        if cached == "chat_completions":
            return ["chat_completions"]
        if cached == "responses":
            return ["responses"]
        return ["chat_completions", "responses"]

    def chat(
        self, messages: list[dict[str, Any]], cancel: threading.Event | None = None
    ) -> dict[str, Any]:
        last: AIClientError | None = None
        for protocol in self._protocols():
            try:
                return self._request(protocol, messages, cancel)
            except AIClientError as exc:
                if exc.code != "unsupported_protocol":
                    raise
                last = exc
        if last is not None:
            raise last
        raise AIClientError("incompatible", "端点没有可用的模型协议。")

    def _request(
        self,
        protocol: DetectedProtocol,
        messages: list[dict[str, Any]],
        cancel: threading.Event | None,
    ) -> dict[str, Any]:
        headers = request_headers(self.config.api_key)
        if protocol == "chat_completions":
            url = chat_url(self.config.base_url)
            payload = chat_payload(self.config.model, messages, self.schemas, temperature=0.2)
        else:
            url = responses_url(self.config.base_url)
            payload = responses_payload(self.config.model, messages, self.schemas, temperature=0.2)
        try:
            response = self._post(url, headers, payload, cancel)
        except httpx.TimeoutException as exc:
            raise AIClientError("timeout", "模型请求超时。") from exc
        except httpx.RequestError as exc:
            message = redact_secrets(str(exc), self.config.api_key)
            raise AIClientError("unreachable", f"模型端点不可达：{message}") from exc
        if response.status_code >= 400:
            error_message = _safe_http_error(response, self.config.api_key)
            if unsupported_protocol(response, protocol):
                raise AIClientError("unsupported_protocol", error_message, response.status_code)
            code = "auth_failed" if response.status_code in {401, 403} else "http_error"
            if response.status_code == 429:
                code = "rate_limited"
            raise AIClientError(code, error_message, response.status_code)
        try:
            body = response.json()
        except ValueError as exc:
            raise AIClientError("incompatible", "模型响应不是合法 JSON。") from exc
        if not isinstance(body, dict):
            raise AIClientError("incompatible", "模型响应 JSON 不是对象。")
        try:
            assistant_message = (
                parse_chat_message(body)
                if protocol == "chat_completions"
                else parse_responses_message(body)
            )
        except ValueError as exc:
            raise AIClientError("incompatible", f"模型响应不兼容：{exc}") from exc
        _PROTOCOL_CACHE[self._cache_key()] = protocol
        return assistant_message

    def _http_client(self) -> httpx.Client:
        return httpx.Client(
            timeout=float(self.config.timeout_seconds),
            trust_env=False,
            transport=self.transport,
        )

    def _post(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        cancel: threading.Event | None,
    ) -> httpx.Response:
        """POST with a cancellable async socket when a stop event is supplied."""
        if cancel is None:
            with self._http_client() as client:
                return client.post(url, headers=headers, json=payload)
        results: queue.Queue[tuple[str, Any]] = queue.Queue()
        holder: dict[str, Any] = {}

        async def _request() -> httpx.Response:
            holder["loop"] = asyncio.get_running_loop()
            holder["task"] = asyncio.current_task()
            async with httpx.AsyncClient(
                timeout=float(self.config.timeout_seconds),
                trust_env=False,
                transport=cast(Any, self.transport),
            ) as client:
                return await client.post(url, headers=headers, json=payload)

        def _run() -> None:
            try:
                results.put(("ok", asyncio.run(_request())))
            except BaseException as exc:  # cross-thread transport failure
                results.put(("error", exc))

        worker = threading.Thread(target=_run, daemon=True, name="ai-model-request")
        worker.start()
        return _await_request(worker, results, holder, cancel)


def _cancel_async_request(holder: dict[str, Any]) -> bool:
    loop = holder.get("loop")
    task = holder.get("task")
    if loop is None or task is None:
        return False
    try:
        loop.call_soon_threadsafe(task.cancel)
    except RuntimeError:
        return False
    return True


def _read_request_event(
    worker: threading.Thread, results: queue.Queue[tuple[str, Any]]
) -> tuple[str, Any] | None:
    try:
        return results.get(timeout=0.05)
    except queue.Empty:
        if not worker.is_alive():
            raise AIClientError("incompatible", "模型请求线程异常结束。") from None
        return None


def _await_request(
    worker: threading.Thread,
    results: queue.Queue[tuple[str, Any]],
    holder: dict[str, Any],
    cancel: threading.Event,
) -> httpx.Response:
    while True:
        if cancel.is_set():
            # The worker may not have published its loop/task yet. Re-issue the
            # thread-safe cancellation until the request holder is ready.
            _cancel_async_request(holder)
            if not worker.is_alive():
                worker.join(timeout=2)
                raise AIClientError("cancelled", "模型请求已取消。")
        event = _read_request_event(worker, results)
        if event is None:
            continue
        if cancel.is_set():
            worker.join(timeout=2)
            raise AIClientError("cancelled", "模型请求已取消。")
        kind, value = event
        if kind == "error":
            raise value
        return cast(httpx.Response, value)


def _safe_http_error(response: httpx.Response, api_key: str) -> str:
    detail = response_error_detail(response) or f"HTTP {response.status_code}"
    text = redact_secrets(detail, api_key)
    return text


def _execute(name: str, arguments: dict[str, Any], cancel: threading.Event) -> dict[str, Any]:
    """Use the thread-local profile, preserving the factor tool test seam."""
    profile = _CURRENT_PROFILE.get()
    if profile is None or profile.kind == "factor":
        return execute_tool(name, arguments, cancel=cancel)
    return profile.run(name, arguments, cancel)


def _round_is_current(session_id: str, token: object | None) -> bool:
    if token is None:
        return True
    with _ACTIVE_LOCK:
        return _GENERATION.get(session_id) is token


def _cancellation_committed(session_id: str, token: object | None) -> bool:
    return token is not None and _CANCELLED.get(session_id) is token


def _cancellation_pending(session_id: str, token: object | None) -> bool:
    if _cancellation_committed(session_id, token):
        return True
    event = _ACTIVE.get(session_id)
    return event is not None and event.is_set() and _GENERATION.get(session_id) is token


def _commit_if_current(session_id: str, token: object | None, commit: Callable[[], Any]) -> bool:
    """Atomically check generation ownership and persist non-terminal side effects."""
    with _ACTIVE_LOCK:
        if not _round_is_current(session_id, token):
            return False
        if _cancellation_pending(session_id, token):
            return False
        commit()
    return True


def _commit_terminal(
    session_id: str,
    token: object | None,
    status: str,
    content: str,
    cards: list[dict[str, Any]],
    *,
    factor_id: str = "",
    failure_card: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Commit one legal terminal state under the generation/cancel contract."""
    with _ACTIVE_LOCK:
        if not _round_is_current(session_id, token):
            return None
        if _cancellation_pending(session_id, token):
            status = "cancelled"
            content = "已停止本轮 AI 工作。"
            cards = []
        elif failure_card is not None:
            cards = [*cards, failure_card]
        update_session(session_id, status=status, active_factor_id=factor_id or None)
        append_message(session_id, "assistant", content, step_cards=cards)
    return {"status": status, "content": content, "cards": cards}


def _blocked_result(state: _RoundState) -> dict[str, Any]:
    with _ACTIVE_LOCK:
        cancelled = _cancellation_pending(state.session_id, state.round_token)
    if cancelled:
        return _finish_state(state, "cancelled", "已停止本轮 AI 工作。")
    return _superseded_result()


def _finish(
    session_id: str,
    status: str,
    content: str,
    cards: list[dict[str, Any]],
    *,
    factor_id: str = "",
    token: object | None = None,
) -> dict[str, Any]:
    result = _commit_terminal(
        session_id,
        token,
        status,
        content,
        cards,
        factor_id=factor_id,
    )
    if result is None:
        return {"status": "superseded", "content": "", "cards": []}
    return result


def _safe_failure(
    session_id: str,
    cards: list[dict[str, Any]],
    message: str,
    *,
    token: object | None = None,
    factor_id: str = "",
) -> dict[str, Any]:
    result = _commit_terminal(
        session_id,
        token,
        "failed",
        message,
        cards,
        factor_id=factor_id,
        failure_card=_card("error", "failed", "本轮停止", message=message),
    )
    if result is None:
        return {"status": "superseded", "content": "", "cards": []}
    return result


def _record_tool(state: _RoundState, result: dict[str, Any]) -> None:
    trace = source_references.saved_trace(result)
    _commit_if_current(
        state.session_id,
        state.round_token,
        lambda: append_message(state.session_id, "tool", trace, step_cards=state.cards[-1:]),
    )


@dataclass
class _RoundState:
    session_id: str
    config: AIAssistantConfig
    cancel: threading.Event
    messages: list[dict[str, Any]]
    cards: list[dict[str, Any]]
    active_factor_id: str = ""
    references: source_references.ReferenceDesk = field(
        default_factory=source_references.ReferenceDesk
    )
    used_steps: int = 0
    repair_rounds: int = 0
    model_rounds: int = 0
    deadline: float = 0.0
    round_token: object | None = None
    ic_done: bool = False
    smoke_failed: bool = False
    recheck_only: bool = False
    # A one-click repair round gets a fresh budget instead of the global limit.
    repair_budget: int = 0
    replay: Repair | None = None
    #: The artifact kind's template, tool set and repair policy.
    profile: WorkbenchProfile = field(default_factory=lambda: profile_for("factor"))


def _finish_state(state: _RoundState, status: str, content: str) -> dict[str, Any]:
    return _finish(
        state.session_id,
        status,
        content,
        state.cards,
        factor_id=state.active_factor_id,
        token=state.round_token,
    )


def _fail_state(state: _RoundState, message: str) -> dict[str, Any]:
    return _safe_failure(
        state.session_id,
        state.cards,
        message,
        token=state.round_token,
        factor_id=state.active_factor_id,
    )


def _working(state: _RoundState, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    with _ACTIVE_LOCK:
        if _ACTIVE.get(state.session_id) is state.cancel:
            _PHASE[state.session_id] = phase_name(name)
    try:
        if name in source_references.TOOLS:
            return state.references.run(name, arguments) | {
                "tool_steps_left": state.config.max_tool_steps - state.used_steps,
            }
        if state.profile.kind == "quote_provider":
            arguments = quote_arguments(state, arguments)
        return _execute(name, arguments, state.cancel)
    finally:
        with _ACTIVE_LOCK:
            if _ACTIVE.get(state.session_id) is state.cancel:
                _PHASE.pop(state.session_id, None)


def session_phase(session_id: str) -> str:
    with _ACTIVE_LOCK:
        return _PHASE.get(session_id, "思考中") if is_session_running(session_id) else ""


def _auto_study(state: _RoundState, factor_id: str) -> None:
    tool = state.profile.followup_tool
    result = _working(state, tool, {"factor_id": factor_id, "lookback": "1y"})
    if not _round_is_current(state.session_id, state.round_token):
        return
    state.used_steps += 1
    state.ic_done = True
    state.cards.append(state.profile.card(tool, result, {"factor_id": factor_id}))
    _record_tool(state, result)


def _repair_limit(state: _RoundState) -> int:
    return max(1, state.repair_budget or state.config.max_repair_rounds)


def _wind_followup(
    state: _RoundState, result: dict[str, Any], arguments: dict[str, Any]
) -> dict[str, Any] | None:
    if result.get("status") not in state.profile.verdicts:
        # Load/syntax/env failure: not a strategy finding, so no repair budget is spent.
        return _fail_state(
            state,
            "风洞未能给出有效结论，已停止本轮而不消耗自动修复轮次。"
            f"原因：{result.get('message') or result.get('code')}。"
            "请先修正插件文件或运行环境，再让我继续。",
        )
    state.active_factor_id = state.profile.active_id(result, arguments) or state.active_factor_id
    if result.get("status") == "PASS":
        if (
            state.profile.followup_tool
            and not state.ic_done
            and state.used_steps < state.config.max_tool_steps
        ):
            _auto_study(state, state.active_factor_id)
        return None
    if state.profile.kind == "strategy" and result["status"] == "INCONCLUSIVE":
        reason = next(
            (d["message"] for d in result.get("diagnostics", []) if d.get("message")),
            "请查看诊断。",
        )
        return _finish_state(state, "completed", f"策略验证证据不足，暂未通过。{reason}")
    if no_comparable_rows(state.profile.kind, result):
        return _fail_state(
            state, "没有可比的历史样本。请核对数据类型、市场、证券格式和日期范围后重试。"
        )
    if result.get("budget_limited"):
        # Every unresolved check hit the execution budget, so there is no
        # evidence either way about the formula.
        return _fail_state(
            state,
            "风洞因执行/数据预算不足未完成，这次没有取得可判断因子对错的证据，"
            "已停止本轮且不消耗自动修复轮次。请按卡片中的提示调整相应预算或缩小窗口后重试。",
        )
    if state.recheck_only:
        return _fail_state(state, "风洞未通过，请查看诊断。本次未修改因子。")
    return _repair_after_wind(state, result)


def _repair_after_wind(state: _RoundState, result: dict[str, Any]) -> dict[str, Any] | None:
    limit = _repair_limit(state)
    state.repair_rounds += 1
    append_repair_cards(state.cards, result, state.repair_rounds)
    if state.repair_rounds < limit:
        _commit_if_current(
            state.session_id,
            state.round_token,
            lambda: append_message(state.session_id, "assistant", "", step_cards=state.cards),
        )
    if state.repair_rounds >= limit:
        return _fail_state(
            state,
            f"风洞连续 {limit} 轮未通过，已停止自动修复。"
            "请查看首次差异与诊断后调整需求，或手动编辑插件。",
        )
    return None


def _superseded_result() -> dict[str, Any]:
    return {"status": "superseded", "content": "", "cards": []}


def _tool_result(
    state: _RoundState,
    name: str,
    arguments: dict[str, Any],
    argument_error: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if argument_error:
        return {"ok": False, "code": "invalid_arguments", "message": argument_error}, None
    if name not in state.profile.handlers or (state.replay and name != state.profile.write_tool):
        return {"ok": False, "code": "unknown_tool", "message": f"未知工具: {name}"}, None
    result = _working(state, name, arguments)
    if not _round_is_current(state.session_id, state.round_token):
        return None, _superseded_result()
    if state.cancel.is_set():
        return None, _finish_state(state, "cancelled", "已停止本轮 AI 工作。")
    return result, None


def _persist_tool_result(
    state: _RoundState,
    name: str,
    call_id: str,
    arguments: dict[str, Any],
    result: dict[str, Any],
) -> bool:
    state.cards.append(state.profile.card(name, result, arguments))
    _record_tool(state, result)
    committed = _commit_if_current(
        state.session_id,
        state.round_token,
        lambda: append_message(state.session_id, "assistant", "", step_cards=state.cards),
    )
    if not committed:
        return False
    state.messages.append(tool_message(call_id, name, result))
    return True


def _replay_followup(state: _RoundState, result: dict[str, Any]) -> dict[str, Any] | None:
    if result.get("ok"):
        return _finish_state(state, "completed", result["message"])
    state.repair_rounds += 1
    if state.repair_rounds < min(3, _repair_limit(state)):
        return None
    return _fail_state(state, "修复后仍未通过回放，已保留原方案。请查看差异或换用其他服务。")


def _apply_write(state: _RoundState, result: dict[str, Any], arguments: dict[str, Any]) -> bool:
    state.smoke_failed = smoke_rejected(result)
    if not result.get("ok"):
        return True
    state.active_factor_id = state.profile.active_id(result, arguments)
    return _commit_if_current(
        state.session_id,
        state.round_token,
        lambda: update_session(state.session_id, active_factor_id=state.active_factor_id),
    )


def _run_tool_call(state: _RoundState, call: dict[str, Any]) -> dict[str, Any] | None:
    if not _round_is_current(state.session_id, state.round_token):
        return _superseded_result()
    if state.cancel.is_set():
        return _finish_state(state, "cancelled", "已停止本轮 AI 工作。")
    name, call_id, arguments, argument_error = _tool_call_parts(call)
    if state.smoke_failed and name in state.profile.smoke_gated:
        blocked = smoke_blocked_result(state.profile, arguments)
        if not _persist_tool_result(state, name, call_id, arguments, blocked):
            return _blocked_result(state)
        return None
    state.used_steps += 1
    result, terminal = _tool_result(state, name, arguments, argument_error)
    if terminal is not None:
        return terminal
    assert result is not None
    if name == state.profile.write_tool and not _apply_write(state, result, arguments):
        return _blocked_result(state)
    if not _persist_tool_result(state, name, call_id, arguments, result):
        return _blocked_result(state)
    if state.replay and name == state.profile.write_tool:
        return _replay_followup(state, result)
    if name == state.profile.wind_tool:
        return _wind_followup(state, result, arguments)
    return None


def _handle_calls(state: _RoundState, tool_calls: list[dict[str, Any]]) -> dict[str, Any] | None:
    write_tool = state.profile.write_tool
    writes = [call for call in tool_calls if _tool_call_parts(call)[0] == write_tool]
    others = [call for call in tool_calls if _tool_call_parts(call)[0] != write_tool]
    batch = [*writes, *others]
    for index, call in enumerate(batch):
        if state.used_steps >= state.config.max_tool_steps:
            limit = f"已达到单轮最多 {state.config.max_tool_steps} 个工具步数，受控停止。"
            if (
                state.profile.kind == "quote_provider"
                and index == len(batch) - 1
                and _tool_call_parts(call)[0] == "check_quote_schema"
            ):
                return _summary_stop(state, limit)
            return _fail_state(state, limit)
        # Repair writes first so a later wind tunnel in this batch sees fresh code.
        result = _run_tool_call(state, call)
        if result is not None:
            return result
    return None


def _summary_stop(state: _RoundState, message: str) -> dict[str, Any]:
    if state.profile.kind == "quote_provider":
        if summary := checked_draft_summary(state.active_factor_id, state.cards):
            return _finish_state(state, "completed", summary)
    if completed_study(state.cards):
        return _finish_state(
            state, "completed", "风洞已通过，IC 研究已完成。模型未能总结，请查看结果卡片。"
        )
    return _fail_state(state, message)


def _model_turn(
    state: _RoundState,
    client: AIChatClient,
    cancel: threading.Event,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if cancel.is_set():
        return None, _finish_state(state, "cancelled", "已停止本轮 AI 工作。")
    model_limit = max(1, int(state.config.max_tool_steps))
    if state.model_rounds >= model_limit or time.monotonic() >= state.deadline:
        return None, _summary_stop(state, MODEL_BUDGET_STOP)
    state.model_rounds += 1
    try:
        message = client.chat(state.messages, cancel=cancel)
    except AIClientError as exc:
        if exc.code == "cancelled" or cancel.is_set():
            return None, _finish_state(state, "cancelled", "已停止本轮 AI 工作。")
        return None, _summary_stop(state, f"模型调用失败：{exc}")
    if cancel.is_set():
        return None, _finish_state(state, "cancelled", "已停止本轮 AI 工作。")
    return message, None


def _run_loop(
    session_id: str,
    user_text: str,
    config: AIAssistantConfig,
    cancel: threading.Event,
    generation: object | None = None,
    autorounds: int | None = None,
    retry_wind: bool = False,
    replay: Repair | None = None,
) -> dict[str, Any]:
    transport = _TRANSPORTS.get(session_id)
    profile = profile_for((get_session(session_id) or {}).get("artifact_kind"))
    _CURRENT_PROFILE.set(profile)
    schemas = profile.schemas
    if replay:
        schemas = [s for s in schemas if s["function"]["name"] == profile.write_tool]
    client = AIChatClient(config, transport=transport, schemas=schemas)
    state = _RoundState(
        session_id=session_id,
        config=config,
        cancel=cancel,
        messages=_round_messages(session_id, user_text, profile),
        cards=[_card("understand", "done", "理解需求", request=user_text)],
        deadline=time.monotonic() + _ROUND_BUDGET_SECONDS,
        round_token=generation or cancel,
        repair_budget=autorounds or 0,
        profile=profile,
        active_factor_id=_current_factor_id(session_id),
        recheck_only=retry_wind,
        replay=replay,
    )
    if profile.kind == "data_provider" and realtime_request(state.messages):
        return _finish_state(state, "completed", REALTIME_GUIDANCE)
    if retry_wind and profile.kind == "factor":
        return _retry_wind(state)
    while state.used_steps < config.max_tool_steps:
        message, terminal = _model_turn(state, client, cancel)
        if terminal is not None:
            return terminal
        if message is None:
            return _fail_state(state, "模型返回空响应，已受控停止。")
        terminal = _consume_message(state, message)
        if terminal is not None:
            return terminal
    return _summary_stop(state, f"已达到单轮最多 {config.max_tool_steps} 个工具步数，受控停止。")


def _retry_wind(state: _RoundState) -> dict[str, Any]:
    call = {
        "id": "retry",
        "function": {
            "name": state.profile.wind_tool,
            "arguments": {"factor_id": state.active_factor_id},
        },
    }
    terminal = _run_tool_call(state, call)
    if terminal is not None:
        return terminal
    if completed_study(state.cards):
        return _finish_state(state, "completed", "风洞已通过，IC 研究已完成，请查看结果卡片。")
    return _fail_state(state, "风洞已通过，但 IC 研究未完成，请查看结果卡片。")


def _consume_message(state: _RoundState, message: dict[str, Any]) -> dict[str, Any] | None:
    """Apply one assistant turn: finish on text, otherwise run its tool calls."""
    content = str(message.get("content") or "").strip()
    tool_calls = message.get("tool_calls") or []
    if not isinstance(tool_calls, list) or not tool_calls:
        if state.replay:
            return _fail_state(state, "尚未生成通过回放的修复方案，原方案不变。")
        if state.profile.kind == "quote_provider" and replacement_pending(state):
            state.messages.append({"role": "assistant", "content": content})
            if state.references.retry(state.messages):
                return None
            return _fail_state(state, "尚未完成行情接入验证。请重试，或说明其他可用的行情服务。")
        return _finish_state(state, "completed", content or "本轮没有新的工具动作，已结束。")
    state.messages.append({"role": "assistant", "content": content, "tool_calls": tool_calls})
    return _handle_calls(state, tool_calls)


def run_agent_round(
    session_id: str,
    user_text: str,
    config: AIAssistantConfig | None = None,
    *,
    cancel: threading.Event | None = None,
    _generation: object | None = None,
    autorounds: int | None = None,
    retry_wind: bool = False,
    replay: Repair | None = None,
) -> dict[str, Any]:
    """Run one synchronous bounded agent round; useful to workers and tests."""
    if get_session(session_id) is None:
        raise KeyError(f"AI 会话不存在: {session_id}")
    text = str(user_text or "").strip()
    if not text:
        raise ValueError("用户需求不能为空")
    resolved = config or load_ai_assistant_config()
    if resolved is None:
        raise ValueError("尚未配置 AI 助手")
    event = cancel or threading.Event()
    generation = _generation
    if generation is None:
        generation = object()
        with _ACTIVE_LOCK:
            _GENERATION[session_id] = generation

    def _start() -> None:
        if _RUNNING.get(session_id) is not generation:
            _begin_round(session_id, generation, text)

    started = _commit_if_current(session_id, generation, _start)
    if not started:
        return _superseded_result()
    try:
        return _run_loop(
            session_id, text, resolved, event, generation, autorounds, retry_wind, replay
        )
    except AIToolError as exc:
        return _safe_failure(
            session_id,
            [],
            f"工具调用失败：{exc.message}",
            token=generation,
            factor_id=_current_factor_id(session_id),
        )
    except Exception as exc:
        logger.exception("AI 工坊轮次失败")
        return _safe_failure(
            session_id,
            [],
            f"本轮异常停止：{type(exc).__name__}",
            token=generation,
            factor_id=_current_factor_id(session_id),
        )


def _release_round(
    session_id: str,
    event: threading.Event,
    generation: object,
    thread: threading.Thread | None,
) -> None:
    """Drop only the state owned by this round; a newer round keeps its own."""
    with _ACTIVE_LOCK:
        if _ACTIVE.get(session_id) is event:
            _ACTIVE.pop(session_id, None)
        if thread is not None and _ROUND_THREADS.get(session_id) is thread:
            _ROUND_THREADS.pop(session_id, None)
        if _GENERATION.get(session_id) is generation:
            _GENERATION.pop(session_id, None)
        if _RUNNING.get(session_id) is generation:
            _RUNNING.pop(session_id, None)
        if _CANCELLED.get(session_id) is generation:
            _CANCELLED.pop(session_id, None)


def _begin_round(session_id: str, generation: object, text: str) -> None:
    _RUNNING[session_id] = generation
    update_session(session_id, status="running")
    append_message(session_id, "user", text)


def start_agent_round(
    session_id: str,
    user_text: str,
    config: AIAssistantConfig | None = None,
    *,
    auto_repair_rounds: int | None = None,
    retry_wind: bool = False,
    replay: Repair | None = None,
    require_idle: bool = False,
) -> threading.Event:
    """Start one background agent round and return its cancellation event."""
    event = threading.Event()
    generation = object()
    with _ACTIVE_LOCK:
        if get_session(session_id) is None:
            raise KeyError(f"AI 会话不存在: {session_id}")
        previous = _ACTIVE.get(session_id)
        if require_idle and previous is not None:
            raise ValueError("AI 正在工作，请等待本轮结束。")
        if previous is not None:
            previous.set()
        _PHASE.pop(session_id, None)
        _ACTIVE[session_id] = event
        _GENERATION[session_id] = generation

    def _target() -> None:
        try:
            run_agent_round(
                session_id,
                user_text,
                config,
                cancel=event,
                _generation=generation,
                autorounds=auto_repair_rounds,
                retry_wind=retry_wind,
                replay=replay,
            )
        finally:
            _release_round(session_id, event, generation, thread)

    thread = threading.Thread(target=_target, name=f"ai-studio-{session_id}", daemon=True)
    # Register and start under the same lock that ``shutdown_agent_rounds``
    # snapshots with, so shutdown can never observe (and join) a thread that
    # has not been started yet.
    with _ACTIVE_LOCK:
        _ROUND_THREADS[session_id] = thread
        try:
            if _GENERATION.get(session_id) is generation:
                _begin_round(session_id, generation, user_text)
            thread.start()
        except BaseException:
            _release_round(session_id, event, generation, thread)
            raise
    return event


def delete_idle_session(session_id: str) -> bool:
    """Do not race an agent's start, cancellation or final write."""
    with _ACTIVE_LOCK:
        if session_id in _ACTIVE:
            return False
        delete_session(session_id)
        return True


def shutdown_agent_rounds(timeout: float = 5.0) -> list[str]:
    """Join rounds before closing the profile, returning any still live at the deadline."""
    deadline = time.monotonic() + max(0.0, timeout)
    with _ACTIVE_LOCK:
        sessions = list(_ACTIVE)
        threads = {session: _ROUND_THREADS.get(session) for session in sessions}
    for session_id in sessions:
        try:
            cancel_session(session_id)
        except Exception:
            logger.exception("AI 工坊轮次取消失败: {}", session_id)
    for thread in threads.values():
        remaining = deadline - time.monotonic()
        # A thread that was never started has no ident and cannot be joined;
        # registration and start share the lock above, so this is a guard
        # against a future caller registering a thread without starting it.
        if thread is None or thread.ident is None or remaining <= 0:
            continue
        thread.join(remaining)
    with _ACTIVE_LOCK:
        return [session_id for session_id in sessions if _ACTIVE.get(session_id) is not None]


def cancel_session(session_id: str) -> bool:
    """Cancel the active model request and any child wind-tunnel/study process."""
    with _ACTIVE_LOCK:
        session = get_session(session_id)
        status = str((session or {}).get("status") or "")
        generation = _GENERATION.get(session_id)
        event = _ACTIVE.get(session_id)
        if event is None:
            if status in {"running", "cancelling"}:
                update_session(session_id, status="cancelled")
            return False
        if _RUNNING.get(session_id) is generation and status in {
            "completed",
            "failed",
            "cancelled",
        }:
            return False
        event.set()
        if generation is not None:
            _CANCELLED[session_id] = generation
        update_session(session_id, status="cancelling")
        return True


def is_session_running(session_id: str) -> bool:
    with _ACTIVE_LOCK:
        event = _ACTIVE.get(session_id)
    return event is not None and not event.is_set()


_TRANSPORTS: dict[str, httpx.BaseTransport] = {}


def register_transport(session_id: str, transport: httpx.BaseTransport) -> None:
    """Test hook: route future model calls for a session through a mock transport."""
    _TRANSPORTS[session_id] = transport


__all__ = [
    "AIChatClient",
    "AIClientError",
    "SYSTEM_PROMPT",
    "cancel_session",
    "delete_idle_session",
    "is_session_running",
    "session_phase",
    "register_transport",
    "run_agent_round",
    "shutdown_agent_rounds",
    "start_agent_round",
]
