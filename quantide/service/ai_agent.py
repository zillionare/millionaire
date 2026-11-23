"""Bounded OpenAI-compatible tool-calling agent for the Web factor studio."""

from __future__ import annotations

import asyncio
import json
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

import httpx
from loguru import logger

from quantide.config.settings import get_factor_dir
from quantide.service.ai_assistant import (
    AIAssistantConfig,
    load_ai_assistant_config,
    redact_secrets,
)
from quantide.service.ai_factor_tools import (
    TOOL_HANDLERS,
    TOOL_SCHEMAS,
    AIToolError,
    execute_tool,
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
from quantide.service.ai_round_context import round_context
from quantide.service.ai_studio_store import (
    append_message,
    get_session,
    list_messages,
    update_session,
)

# Checked before each model request; in-flight calls retain their own hard budgets.
_ROUND_BUDGET_SECONDS = 300.0
_PROTOCOL_CACHE: dict[tuple[str, str], str] = {}

SYSTEM_PROMPT = """你是 Millionaire 的 A 股因子研究助手。你必须遵守：
1. 只通过提供的白名单工具工作，绝不要求或模拟 Shell、任意路径文件读写。
2. 新因子必须先用 write_factor_plugin 写入 factor_dir，再调用 run_factor_wind_tunnel。
3. 风洞返回 FAIL 或 INCONCLUSIVE 时，读取 diagnostics/first_difference 修正代码并重检；
   若 diagnostics 标记为执行/数据预算不足（resource_budget），不得改写正确代码，
   应直接向用户报告预算或窗口限制并停止自动重试；禁止修改风洞阈值、禁止跳过失败项。
4. 只有当前指纹风洞 PASS 后，才可调用 run_factor_ic_study 或保存因子组合。
5. 因子计算必须按 asset 分组（例如 .over("asset")），禁止 shift(-n)、reverse、
   全样本未来均值/排名等未来函数。
6. 用简洁中文向不会编程的用户解释进度和结论，不夸大 IC 与收益。

写代码时必须直接套用以下黄金模板（导入路径与字段名不可改动）：

```python
import polars as pl

from quantide.factors.plugins import FactorPlugin


def compute(panel: pl.DataFrame) -> pl.Series:
    window = 1
    previous = pl.col("close").shift(1).over("asset")
    ready = pl.int_range(0, pl.len()).over("asset") >= window
    value = pl.when(ready).then(pl.col("close") - previous).otherwise(None)
    return panel.select(value.alias("my_factor")).to_series()


FACTOR_PLUGIN = FactorPlugin(
    factor_id="my_factor",
    display_name="示例因子",
    group="自定义因子",
    bar_interval="1d",
    scope="time_series",
    price_adjustment="hfq",
    required_columns=("open", "high", "low", "close", "volume"),
    warmup_bars=1,
    principle="一句话说明经济含义。",
    formula="用文字写明计算公式。",
    compute=compute,
)
```

硬性防错准则（违反会导致 smoke_check 或风洞失败）：
- required_columns 必须是字符串 tuple，例如 ("close", "volume")，不能写成 list。
- scope="time_series" 时所有滞后/滚动计算必须 .over("asset")，不得跨证券串行。
- 返回值不能含 NaN 或 Inf；除零/缺失必须 .fill_nan(None) 并过滤非有限值。
- warmup_bars=W 时每个 asset 的前 W 行（下标 0..W-1）必须严格为 null，推荐
  pl.int_range(0, pl.len()).over("asset") < W 置 None。
- write_factor_plugin 若返回 smoke_check.passed == False，必须先按
  smoke_check.message 修正代码并再次调用 write_factor_plugin；
  禁止带着 smoke_check 错误直接调用 run_factor_wind_tunnel 浪费风洞修复轮次。
  通过 smoke_check 不等于通过风洞：未来扰动等检查仍由真实风洞判定。
- 用户说“继续修复”时，优先使用上下文中注入的当前代码与最近一次风洞诊断，
  只改必要部分，不要从头重写。
"""

_ACTIVE: dict[str, threading.Event] = {}
_GENERATION: dict[str, object] = {}
_RUNNING: dict[str, object] = {}
_CANCELLED: dict[str, object] = {}
_ACTIVE_LOCK = threading.RLock()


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
    ) -> None:
        self.config = config
        self.transport = transport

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
            payload = chat_payload(self.config.model, messages, TOOL_SCHEMAS, temperature=0.2)
        else:
            url = responses_url(self.config.base_url)
            payload = responses_payload(self.config.model, messages, TOOL_SCHEMAS, temperature=0.2)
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


def _history(session_id: str) -> list[dict[str, str]]:
    messages = []
    for row in list_messages(session_id):
        if row.get("role") not in {"user", "assistant"}:
            continue
        content = str(row.get("content") or "").strip()
        if content:
            messages.append({"role": row["role"], "content": content})
    return messages[-12:]


def _card(stage: str, status: str, title: str, **extra: Any) -> dict[str, Any]:
    return {"stage": stage, "status": status, "title": title, **extra}


def _tool_call_parts(call: dict[str, Any]) -> tuple[str, str, dict[str, Any], str]:
    function = call.get("function") if isinstance(call, dict) else None
    if not isinstance(function, dict):
        return "", "", {}, "missing function"
    name = str(function.get("name") or "")
    call_id = str(call.get("id") or "")
    raw = function.get("arguments") or "{}"
    try:
        arguments = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return name, call_id, {}, "arguments must be a JSON object"
    if not isinstance(arguments, dict):
        return name, call_id, {}, "arguments must be a JSON object"
    return name, call_id, arguments, ""


def _execute(name: str, arguments: dict[str, Any], cancel: threading.Event) -> dict[str, Any]:
    return execute_tool(name, arguments, cancel=cancel)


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


def _generate_card(result: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
    return _card(
        "generate",
        "done" if result.get("ok") else "failed",
        "生成因子代码",
        factor_id=arguments.get("factor_id") or result.get("factor_id"),
        code=arguments.get("code") or "",
        source_hash=result.get("source_hash"),
        smoke_check=result.get("smoke_check"),
    )


def _wind_card(result: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
    return _card(
        "wind_tunnel",
        "passed" if result.get("status") == "PASS" else "failed",
        "风洞体检",
        factor_id=arguments.get("factor_id"),
        status_text=result.get("status"),
        first_difference=result.get("first_difference"),
        diagnostics=result.get("diagnostics") or [],
        budget_limited=bool(result.get("budget_limited")),
        orthogonality=result.get("orthogonality") or {},
    )


def _study_card(result: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
    return _card(
        "study",
        "done" if result.get("ok") else "failed",
        "IC 与十分位结论",
        factor_id=arguments.get("factor_id") or result.get("factor_id"),
        results=result.get("results") or [],
        common_cohort=result.get("common_cohort"),
        universe_filter=result.get("universe_filter"),
        universe=result.get("universe"),
        data_cutoff=result.get("data_cutoff"),
        message=result.get("message"),
    )


def _preset_card(result: dict[str, Any], _arguments: dict[str, Any]) -> dict[str, Any]:
    return _card(
        "preset",
        "done" if result.get("ok") else "failed",
        "保存因子组合与消融回测",
        preset=result.get("preset"),
        ablation=result.get("ablation"),
        message=result.get("message") or result.get("ablation_error"),
    )


_TOOL_CARD_BUILDERS: dict[str, Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]] = {
    "write_factor_plugin": _generate_card,
    "run_factor_wind_tunnel": _wind_card,
    "run_factor_ic_study": _study_card,
    "save_preset_and_run_ablation": _preset_card,
}


def _tool_card(name: str, result: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
    builder = _TOOL_CARD_BUILDERS.get(name)
    if builder is not None:
        return builder(result, arguments)
    return _card(name, "done" if result.get("ok") else "failed", name, result=result)


def _record_tool(
    session_id: str,
    cards: list[dict[str, Any]],
    name: str,
    result: dict[str, Any],
    token: object | None = None,
) -> None:
    _commit_if_current(
        session_id,
        token,
        lambda: append_message(
            session_id,
            "tool",
            json.dumps(result, ensure_ascii=False, default=str)[:12000],
            step_cards=cards[-1:],
        ),
    )


@dataclass
class _RoundState:
    session_id: str
    config: AIAssistantConfig
    cancel: threading.Event
    messages: list[dict[str, Any]]
    cards: list[dict[str, Any]]
    active_factor_id: str = ""
    used_steps: int = 0
    repair_rounds: int = 0
    model_rounds: int = 0
    deadline: float = 0.0
    round_token: object | None = None
    ic_done: bool = False
    smoke_failed: bool = False
    # A one-click repair round gets a fresh budget instead of the global limit.
    repair_budget: int = 0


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


def _auto_study(state: _RoundState, factor_id: str) -> None:
    result = _execute(
        "run_factor_ic_study", {"factor_id": factor_id, "lookback": "1y"}, state.cancel
    )
    if not _round_is_current(state.session_id, state.round_token):
        return
    state.used_steps += 1
    state.ic_done = True
    state.cards.append(_tool_card("run_factor_ic_study", result, {"factor_id": factor_id}))
    _record_tool(
        state.session_id,
        state.cards,
        "run_factor_ic_study",
        result,
        state.round_token,
    )


def _repair_limit(state: _RoundState) -> int:
    return max(1, state.repair_budget or state.config.max_repair_rounds)


def _wind_followup(
    state: _RoundState, result: dict[str, Any], arguments: dict[str, Any]
) -> dict[str, Any] | None:
    if result.get("status") not in {"PASS", "FAIL", "INCONCLUSIVE"}:
        # Load/syntax/env failure: not a strategy finding, so no repair budget is spent.
        return _fail_state(
            state,
            "风洞未能给出有效结论，已停止本轮而不消耗自动修复轮次。"
            f"原因：{result.get('message') or result.get('code')}。"
            "请先修正因子文件或运行环境，再让我继续。",
        )
    if result.get("status") == "PASS":
        if not state.ic_done and state.used_steps < state.config.max_tool_steps:
            _auto_study(state, state.active_factor_id or str(arguments.get("factor_id") or ""))
        return None
    if result.get("budget_limited"):
        # Every unresolved check hit the execution budget, so there is no
        # evidence either way about the formula.
        return _fail_state(
            state,
            "风洞因执行/数据预算不足未完成，这次没有取得可判断因子对错的证据，"
            "已停止本轮且不消耗自动修复轮次。请调大插件预算或缩小窗口后重试，"
            "不要为了通过预算而改写正确的因子代码。",
        )
    budget_checks = [str(item) for item in result.get("budget_checks") or [] if item]
    if budget_checks:
        state.cards.append(
            _card(
                "diagnostic",
                "failed",
                "以下检查因执行预算不足未跑完：" + "、".join(budget_checks),
            )
        )
    limit = _repair_limit(state)
    state.repair_rounds += 1
    state.cards.append(
        _card(
            "repair",
            "running" if state.repair_rounds < limit else "failed",
            f"自动修复第 {state.repair_rounds} 轮",
            first_difference=result.get("first_difference"),
        )
    )
    if state.repair_rounds >= limit:
        return _fail_state(
            state,
            f"风洞连续 {limit} 轮未通过，已停止自动修复。"
            "请查看首次差异与诊断后调整需求，或手动编辑因子。",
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
    if name not in TOOL_HANDLERS:
        return {"ok": False, "code": "unknown_tool", "message": f"未知工具: {name}"}, None
    result = _execute(name, arguments, state.cancel)
    if not _round_is_current(state.session_id, state.round_token):
        return None, _superseded_result()
    if state.cancel.is_set():
        return None, _finish_state(state, "cancelled", "已停止本轮 AI 工作。")
    return result, None


_SMOKE_GATED_TOOLS = {
    "run_factor_wind_tunnel",
    "run_factor_ic_study",
    "save_preset_and_run_ablation",
}


def _smoke_rejected(result: dict[str, Any]) -> bool:
    smoke = result.get("smoke_check")
    return isinstance(smoke, dict) and smoke.get("passed") is False


def _append_tool_message(
    state: _RoundState, call_id: str, name: str, result: dict[str, Any]
) -> None:
    state.messages.append(
        {
            "role": "tool",
            "tool_call_id": call_id,
            "name": name,
            "content": json.dumps(result, ensure_ascii=False, default=str)[:12000],
        }
    )


def _persist_tool_result(
    state: _RoundState,
    name: str,
    call_id: str,
    arguments: dict[str, Any],
    result: dict[str, Any],
) -> bool:
    state.cards.append(_tool_card(name, result, arguments))
    _record_tool(state.session_id, state.cards, name, result, state.round_token)
    committed = _commit_if_current(
        state.session_id,
        state.round_token,
        lambda: append_message(state.session_id, "assistant", "", step_cards=state.cards),
    )
    if not committed:
        return False
    _append_tool_message(state, call_id, name, result)
    return True


def _smoke_blocked_result(arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": False,
        "factor_id": arguments.get("factor_id"),
        "code": "smoke_check_failed",
        "status": "FILE_NOT_READY",
        "message": (
            "write_factor_plugin 的 smoke_check 未通过，因子文件尚不可用。"
            "请按 smoke_check.message 修正代码并再次调用 write_factor_plugin，"
            "不要调用风洞/IC/因子组合工具消耗额度。"
        ),
    }


def _run_tool_call(state: _RoundState, call: dict[str, Any]) -> dict[str, Any] | None:
    if not _round_is_current(state.session_id, state.round_token):
        return _superseded_result()
    if state.used_steps >= state.config.max_tool_steps:
        return _fail_state(
            state,
            f"已达到单轮最多 {state.config.max_tool_steps} 个工具步数，受控停止。",
        )
    if state.cancel.is_set():
        return _finish_state(state, "cancelled", "已停止本轮 AI 工作。")
    name, call_id, arguments, argument_error = _tool_call_parts(call)
    if state.smoke_failed and name in _SMOKE_GATED_TOOLS:
        blocked = _smoke_blocked_result(arguments)
        if not _persist_tool_result(state, name, call_id, arguments, blocked):
            return _blocked_result(state)
        return None
    state.used_steps += 1
    result, terminal = _tool_result(state, name, arguments, argument_error)
    if terminal is not None:
        return terminal
    assert result is not None
    if name == "write_factor_plugin" and result.get("ok"):
        state.smoke_failed = _smoke_rejected(result)
        state.active_factor_id = str(result.get("factor_id") or "")
        committed = _commit_if_current(
            state.session_id,
            state.round_token,
            lambda: update_session(state.session_id, active_factor_id=state.active_factor_id),
        )
        if not committed:
            return _blocked_result(state)
    if not _persist_tool_result(state, name, call_id, arguments, result):
        return _blocked_result(state)
    if name == "run_factor_wind_tunnel":
        return _wind_followup(state, result, arguments)
    return None


def _handle_calls(state: _RoundState, tool_calls: list[dict[str, Any]]) -> dict[str, Any] | None:
    writes = [call for call in tool_calls if _tool_call_parts(call)[0] == "write_factor_plugin"]
    others = [call for call in tool_calls if _tool_call_parts(call)[0] != "write_factor_plugin"]
    for call in [*writes, *others]:
        # Repair writes first so a later wind tunnel in this batch sees fresh code.
        result = _run_tool_call(state, call)
        if result is not None:
            return result
    return None


def _model_turn(
    state: _RoundState,
    client: AIChatClient,
    cancel: threading.Event,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if cancel.is_set():
        return None, _finish_state(state, "cancelled", "已停止本轮 AI 工作。")
    model_limit = max(1, int(state.config.max_tool_steps))
    if state.model_rounds >= model_limit or time.monotonic() >= state.deadline:
        return None, _fail_state(state, "模型轮次或时间预算已耗尽，受控停止。")
    state.model_rounds += 1
    try:
        message = client.chat(state.messages, cancel=cancel)
    except AIClientError as exc:
        if exc.code == "cancelled" or cancel.is_set():
            return None, _finish_state(state, "cancelled", "已停止本轮 AI 工作。")
        return None, _fail_state(state, f"模型调用失败：{exc}")
    if cancel.is_set():
        return None, _finish_state(state, "cancelled", "已停止本轮 AI 工作。")
    return message, None


def _round_messages(session_id: str, user_text: str) -> list[dict[str, Any]]:
    history = _history(session_id)
    if history and history[-1].get("role") == "user" and history[-1].get("content") == user_text:
        history = history[:-1]
    context = round_context(get_session(session_id))
    system = SYSTEM_PROMPT + f"\n当前 factor_dir：{get_factor_dir()}" + context
    return [
        {"role": "system", "content": system},
        *history,
        {"role": "user", "content": user_text},
    ]


def _run_loop(
    session_id: str,
    user_text: str,
    config: AIAssistantConfig,
    cancel: threading.Event,
    generation: object | None = None,
    autorounds: int | None = None,
) -> dict[str, Any]:
    transport = _TRANSPORTS.get(session_id)
    client = AIChatClient(config, transport=transport)
    state = _RoundState(
        session_id=session_id,
        config=config,
        cancel=cancel,
        messages=_round_messages(session_id, user_text),
        cards=[_card("understand", "done", "理解需求", request=user_text)],
        deadline=time.monotonic() + _ROUND_BUDGET_SECONDS,
        round_token=generation or cancel,
        repair_budget=autorounds or 0,
    )
    while state.used_steps < config.max_tool_steps:
        message, terminal = _model_turn(state, client, cancel)
        if terminal is not None:
            return terminal
        if message is None:
            return _fail_state(state, "模型返回空响应，已受控停止。")
        content = str(message.get("content") or "").strip()
        tool_calls = message.get("tool_calls") or []
        state.messages.append({"role": "assistant", "content": content, "tool_calls": tool_calls})
        if not isinstance(tool_calls, list) or not tool_calls:
            return _finish_state(state, "completed", content or "本轮没有新的工具动作，已结束。")
        terminal = _handle_calls(state, tool_calls)
        if terminal is not None:
            return terminal
    return _fail_state(state, f"已达到单轮最多 {config.max_tool_steps} 个工具步数，受控停止。")


def run_agent_round(
    session_id: str,
    user_text: str,
    config: AIAssistantConfig | None = None,
    *,
    cancel: threading.Event | None = None,
    _generation: object | None = None,
    autorounds: int | None = None,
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
        _RUNNING[session_id] = generation
        update_session(session_id, status="running")
        append_message(session_id, "user", text)

    started = _commit_if_current(session_id, generation, _start)
    if not started:
        return _superseded_result()
    try:
        return _run_loop(session_id, text, resolved, event, generation, autorounds)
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


def _current_factor_id(session_id: str) -> str:
    """Keep the active factor linked when a round fails outside the tool loop."""
    return str((get_session(session_id) or {}).get("active_factor_id") or "")


def start_agent_round(
    session_id: str,
    user_text: str,
    config: AIAssistantConfig | None = None,
    *,
    auto_repair_rounds: int | None = None,
) -> threading.Event:
    """Start one background agent round and return its cancellation event."""
    if get_session(session_id) is None:
        raise KeyError(f"AI 会话不存在: {session_id}")
    event = threading.Event()
    generation = object()
    with _ACTIVE_LOCK:
        previous = _ACTIVE.get(session_id)
        if previous is not None:
            previous.set()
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
            )
        finally:
            with _ACTIVE_LOCK:
                if _ACTIVE.get(session_id) is event:
                    _ACTIVE.pop(session_id, None)

    threading.Thread(target=_target, name=f"ai-studio-{session_id}", daemon=True).start()
    return event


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
    "is_session_running",
    "register_transport",
    "run_agent_round",
    "start_agent_round",
]
