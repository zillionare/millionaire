"""Bounded OpenAI-compatible tool-calling agent for the Web factor studio."""

from __future__ import annotations

import contextvars
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from loguru import logger

from quantide.service import ai_url_gate, source_references, source_url_confirm
from quantide.service.ai_assistant import (
    AIAssistantConfig,
    load_ai_assistant_config,
)
from quantide.service.ai_cards import build_card as _card
from quantide.service.ai_chat_client import (
    _PROTOCOL_CACHE as _PROTOCOL_CACHE,
)
from quantide.service.ai_chat_client import (
    AIChatClient as AIChatClient,
)
from quantide.service.ai_chat_client import (
    AIClientError as AIClientError,
)
from quantide.service.ai_chat_client import (
    _await_request as _await_request,
)
from quantide.service.ai_factor_tools import AIToolError, execute_tool
from quantide.service.ai_progress import (
    MODEL_BUDGET_STOP,
    append_repair_cards,
    completed_study,
    phase_name,
    smoke_blocked_result,
    smoke_rejected,
    tool_message,
)
from quantide.service.ai_protocol import tool_call_parts as _tool_call_parts
from quantide.service.ai_provider_context import (
    REALTIME_GUIDANCE,
    missing_env_names,
    no_comparable_rows,
    provider_secrets_url,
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

#: The factor prompt is the default for every factor-kind session; the
#: workbench module owns it so all profiles live in one place.
SYSTEM_PROMPT = FACTOR_PROMPT

_ACTIVE: dict[str, threading.Event] = {}
_GENERATION: dict[str, object] = {}
_RUNNING: dict[str, object] = {}
_CANCELLED: dict[str, object] = {}
_ROUND_THREADS: dict[str, threading.Thread] = {}
_LIVE_THREADS: dict[threading.Thread, str] = {}
_ACTIVE_LOCK = threading.RLock()
_PHASE: dict[str, str] = {}
_TERMINAL_STATUSES = frozenset(
    {"completed", "failed", "cancelled", "awaiting_input", "awaiting_confirmation"}
)
#: The profile of the round running on this thread; set once per round.
_CURRENT_PROFILE: contextvars.ContextVar[WorkbenchProfile | None] = contextvars.ContextVar(
    "workbench_profile", default=None
)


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


def _blocked_commit(
    session_id: str, token: object | None, *, factor_id: str | None = None
) -> dict[str, Any]:
    with _ACTIVE_LOCK:
        if _round_is_current(session_id, token) and _cancellation_pending(session_id, token):
            active = _current_factor_id(session_id) if factor_id is None else factor_id
            return _finish(
                session_id, "cancelled", "已停止本轮 AI 工作。", [], factor_id=active, token=token
            )
    return _superseded_result()


def _blocked_result(state: _RoundState) -> dict[str, Any]:
    return _blocked_commit(state.session_id, state.round_token, factor_id=state.active_factor_id)


def _finish(
    session_id: str,
    status: str,
    content: str,
    cards: list[dict[str, Any]],
    *,
    factor_id: str = "",
    token: object | None = None,
) -> dict[str, Any]:
    result = _commit_terminal(session_id, token, status, content, cards, factor_id=factor_id)
    return _superseded_result() if result is None else result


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
    return _superseded_result() if result is None else result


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
    #: A minor-only provider diff was already shown; stop looping the tunnel.
    minor_diff_shown: bool = False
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


def _provider_failure_note(result: dict[str, Any]) -> str:
    """Return a trader-friendly explanation of a provider tunnel error."""
    code = str(result.get("code") or "")
    message = str(result.get("message") or "").strip()
    if code == "missing_env":
        detail = message or "缺少必要的环境变量"
        return (
            f"{detail}。请在「系统维护 → 数据源」保存后回复“已保存”，"
            "不要把 token 直接发在对话里；我会继续校验。"
        )
    if code in {"missing_credential", "invalid_credential", "no_permission"}:
        return "需要先补齐数据源所需的凭证或配置后再继续。"
    if code == "cancelled":
        return "本轮已停止，可稍后重试。"
    detail = message or code or "未知原因"
    return f"原因：{detail}。"


#: Provider tunnel errors that no code change in the plugin can resolve.
_PROVIDER_BLOCKING_CODES = frozenset(
    {
        "cancelled",
        "missing_env",
        "missing_credential",
        "invalid_credential",
        "no_permission",
    }
)


def _missing_env_state(state: _RoundState, result: dict[str, Any]) -> dict[str, Any]:
    """Enter awaiting_input without spending a repair round or marking failure."""
    names = missing_env_names(result)
    url = provider_secrets_url(names)
    detail = str(result.get("message") or "").strip()
    listed = "、".join(names) if names else "（未返回具体变量名）"
    note = f"{detail}。" if detail and names and all(name in detail for name in names) else ""
    content = (
        f"风洞未能开始有效校验：缺少数据源凭证 {listed}，已停止本轮而不消耗自动修复轮次。"
        f"{note}"
        f"请点击前往设置页填写凭证：[前往设置自定义数据源凭证]({url})。"
        "保存后请回到本会话回复“已保存”（也可以点下方按钮），我会自动带上最新凭证继续校验。"
        "请勿在对话中发送 token 或密码明文。"
    )
    return _finish_state(state, "awaiting_input", content)


def _invalid_wind_message(result: dict[str, Any]) -> str:
    return (
        "风洞未能给出有效结论，已停止本轮而不消耗自动修复轮次。"
        f"{_provider_failure_note(result)}"
        "请核对数据或配置后再让我继续。"
    )


def _provider_wind_error(
    state: _RoundState, result: dict[str, Any], arguments: dict[str, Any]
) -> dict[str, Any] | None:
    """Repair runtime provider failures; stop early on environment/config blockers."""
    code = str(result.get("code") or "")
    if code == "missing_env":
        return _missing_env_state(state, result)
    if code in _PROVIDER_BLOCKING_CODES:
        return _fail_state(
            state,
            "风洞未能开始有效校验，已停止本轮而不消耗自动修复轮次。"
            f"{_provider_failure_note(result)}",
        )
    if state.recheck_only:
        return _fail_state(
            state,
            f"数据源校验未通过，请查看诊断。本次未修改数据源。{_provider_failure_note(result)}",
        )
    state.active_factor_id = state.profile.active_id(result, arguments) or state.active_factor_id
    return _repair_after_wind(state, result)


def _provider_minor_diff(
    state: _RoundState, result: dict[str, Any], arguments: dict[str, Any]
) -> dict[str, Any] | None:
    """Let the model explain a minor-only FAIL instead of spending repair rounds."""
    if state.minor_diff_shown:
        return _finish_state(
            state,
            "completed",
            "风洞仅有轻微跨源取整差异，已停止重复校验；请查看差异摘要并在页面确认接受。",
        )
    state.minor_diff_shown = True
    state.active_factor_id = state.profile.active_id(result, arguments) or state.active_factor_id
    # Returning None lets the next model turn summarize the differences for the
    # trader; the prompt asks it not to call the tunnel again merely to force PASS.
    return None


def _needs_missing_env(state: _RoundState, result: dict[str, Any]) -> bool:
    return result.get("code") == "missing_env" and state.profile.kind in {
        "data_provider",
        "quote_provider",
    }


def _maybe_auto_study(state: _RoundState) -> None:
    """Run the profile's follow-up tool once while the per-round tool budget lasts."""
    if (
        state.profile.followup_tool
        and not state.ic_done
        and state.used_steps < state.config.max_tool_steps
    ):
        _auto_study(state, state.active_factor_id)


def _wind_followup(
    state: _RoundState, result: dict[str, Any], arguments: dict[str, Any]
) -> dict[str, Any] | None:
    if _needs_missing_env(state, result):
        return _missing_env_state(state, result)
    if (
        state.profile.kind == "data_provider"
        and result.get("status") == "FAIL"
        and result.get("minor_only") is True
    ):
        return _provider_minor_diff(state, result, arguments)
    if result.get("status") not in state.profile.verdicts:
        if state.profile.kind == "data_provider":
            return _provider_wind_error(state, result, arguments)
        # Load/syntax/env failure: not a strategy finding, so no repair budget is spent.
        return _fail_state(state, _invalid_wind_message(result))
    state.active_factor_id = state.profile.active_id(result, arguments) or state.active_factor_id
    if result.get("status") == "PASS":
        _maybe_auto_study(state)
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
            "请查看首次差异与诊断后调整需求或稍后重试。",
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
    if (
        state.minor_diff_shown
        and state.profile.kind == "data_provider"
        and name == state.profile.wind_tool
    ):
        return _finish_state(
            state,
            "completed",
            "风洞仅有轻微跨源取整差异，已停止重复校验；请查看差异摘要并在页面确认接受。",
        )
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
        if message.startswith("模型调用失败："):
            return _fail_state(state, message)
        if summary := checked_draft_summary(state.active_factor_id, state.cards):
            return _finish_state(state, "completed", summary)
        return _fail_state(state, "实时行情源未生成并验证可写入的行情接入方案，不能报告为完成。")
    if completed_study(state.cards):
        return _finish_state(
            state, "completed", "风洞已通过，IC 研究已完成。模型未能总结，请查看结果卡片。"
        )
    return _fail_state(state, message)


def _allow_quote_summary_turn(state: _RoundState, model_limit: int) -> bool:
    """Allow one plain-text summary after the last quote schema check passed."""
    return (
        state.profile.kind == "quote_provider"
        and state.model_rounds == model_limit
        and bool(state.cards)
        and state.cards[-1].get("stage") == "wind_tunnel"
        and state.cards[-1].get("status") == "passed"
    )


def _model_turn(
    state: _RoundState,
    client: AIChatClient,
    cancel: threading.Event,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if cancel.is_set():
        return None, _finish_state(state, "cancelled", "已停止本轮 AI 工作。")
    model_limit = max(1, int(state.config.max_tool_steps))
    if (
        state.model_rounds >= model_limit and not _allow_quote_summary_turn(state, model_limit)
    ) or time.monotonic() >= state.deadline:
        return None, _summary_stop(state, MODEL_BUDGET_STOP)
    state.model_rounds += 1
    started = time.monotonic()
    try:
        message = client.chat(state.messages, cancel=cancel)
    except AIClientError as exc:
        if exc.code == "cancelled" or cancel.is_set():
            return None, _finish_state(state, "cancelled", "已停止本轮 AI 工作。")
        return None, _summary_stop(state, f"模型调用失败：{exc}")
    # `_ROUND_BUDGET_SECONDS` bounds tool workflow time, not HTTP latency;
    # timeout_seconds already bounds each model request.
    state.deadline += max(0.0, time.monotonic() - started)
    if cancel.is_set():
        return None, _finish_state(state, "cancelled", "已停止本轮 AI 工作。")
    return message, None


def _new_round_state(
    session_id: str,
    user_text: str,
    config: AIAssistantConfig,
    cancel: threading.Event,
    *,
    generation: object | None,
    autorounds: int | None,
    retry_wind: bool,
    replay: Repair | None,
    profile: WorkbenchProfile,
) -> _RoundState:
    return _RoundState(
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
        references=source_references.ReferenceDesk(
            approved_urls=source_url_confirm.approved_urls(session_id)
        ),
    )


def _round_client(
    config: AIAssistantConfig, session_id: str, profile: WorkbenchProfile, replay: Repair | None
) -> AIChatClient:
    schemas = profile.schemas
    if replay:
        schemas = [s for s in schemas if s["function"]["name"] == profile.write_tool]
    return AIChatClient(config, transport=_TRANSPORTS.get(session_id), schemas=schemas)


def _url_gate(state: _RoundState, user_text: str) -> dict[str, Any] | None:
    with _ACTIVE_LOCK:
        if not _round_is_current(state.session_id, state.round_token):
            return _superseded_result()
        if _cancellation_pending(state.session_id, state.round_token) or state.cancel.is_set():
            return _finish_state(state, "cancelled", "已停止本轮 AI 工作。")
        return ai_url_gate.url_confirmation_gate(state, user_text)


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
    profile = profile_for((get_session(session_id) or {}).get("artifact_kind"))
    _CURRENT_PROFILE.set(profile)
    client = _round_client(config, session_id, profile, replay)
    state = _new_round_state(
        session_id,
        user_text,
        config,
        cancel,
        generation=generation,
        autorounds=autorounds,
        retry_wind=retry_wind,
        replay=replay,
        profile=profile,
    )
    gate = _url_gate(state, user_text)
    if gate is not None:
        return gate
    if profile.kind == "data_provider" and realtime_request(state.messages):
        return _finish_state(state, "completed", REALTIME_GUIDANCE)
    if retry_wind and profile.kind == "factor":
        return _retry_wind(state)
    model_limit = max(1, int(config.max_tool_steps))
    while state.used_steps < config.max_tool_steps or _allow_quote_summary_turn(state, model_limit):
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
    resume: bool = False,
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
            _begin_round(session_id, generation, text, append_user=not resume)

    started = _commit_if_current(session_id, generation, _start)
    if not started:
        return _blocked_commit(session_id, generation)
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
        if thread is not None:
            _LIVE_THREADS.pop(thread, None)
        if thread is not None and _ROUND_THREADS.get(session_id) is thread:
            _ROUND_THREADS.pop(session_id, None)
        if _GENERATION.get(session_id) is generation:
            _GENERATION.pop(session_id, None)
        if _RUNNING.get(session_id) is generation:
            _RUNNING.pop(session_id, None)
        if _CANCELLED.get(session_id) is generation:
            _CANCELLED.pop(session_id, None)


def _begin_round(
    session_id: str, generation: object, text: str, *, append_user: bool = True
) -> None:
    _RUNNING[session_id] = generation
    update_session(session_id, status="running")
    if append_user:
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
    resume: bool = False,
) -> threading.Event:
    """Start one background agent round and return its cancellation event."""
    event = threading.Event()
    generation = object()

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
                resume=resume,
            )
        finally:
            _release_round(session_id, event, generation, thread)

    thread = threading.Thread(target=_target, name=f"ai-studio-{session_id}", daemon=True)
    # Register, persist initial status, and start under one lock so neither
    # cancel_session nor a concurrent start_agent_round can interleave.
    with _ACTIVE_LOCK:
        if get_session(session_id) is None:
            raise KeyError(f"AI 会话不存在: {session_id}")
        previous = _ACTIVE.get(session_id)
        if require_idle and previous is not None:
            raise ValueError("AI 正在工作，请等待本轮结束。")
        if previous is not None:
            previous.set()
        _PHASE.pop(session_id, None)
        _CANCELLED.pop(session_id, None)
        _ACTIVE[session_id] = event
        _GENERATION[session_id] = generation
        _ROUND_THREADS[session_id] = thread
        _LIVE_THREADS[thread] = session_id
        try:
            _begin_round(session_id, generation, user_text, append_user=not resume)
            thread.start()
        except BaseException:
            _release_round(session_id, event, generation, thread)
            raise
    return event


def delete_idle_session(session_id: str) -> bool:
    """Do not race an agent's start, cancellation or final write."""
    with _ACTIVE_LOCK:
        if session_id in _ACTIVE or session_id in _LIVE_THREADS.values():
            return False
        delete_session(session_id)
        return True


def shutdown_agent_rounds(timeout: float = 5.0) -> list[str]:
    """Join rounds before closing the profile, returning any still live at the deadline."""
    deadline = time.monotonic() + max(0.0, timeout)
    with _ACTIVE_LOCK:
        sessions = list(_ACTIVE)
        round_threads = [t for s in sessions if (t := _ROUND_THREADS.get(s)) is not None]
        threads = list(dict.fromkeys([*_LIVE_THREADS, *round_threads]))
        tracked = list(dict.fromkeys([*sessions, *_LIVE_THREADS.values()]))
    for session_id in sessions:
        try:
            cancel_session(session_id)
        except Exception:
            logger.exception("AI 工坊轮次取消失败: {}", session_id)
    for thread in threads:
        remaining = deadline - time.monotonic()
        if thread.ident is None or remaining <= 0:
            continue
        thread.join(remaining)
    with _ACTIVE_LOCK:
        live = set(_LIVE_THREADS.values())
        return [sid for sid in tracked if _ACTIVE.get(sid) is not None or sid in live]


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
        if _RUNNING.get(session_id) is generation and status in _TERMINAL_STATUSES:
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
