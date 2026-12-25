"""OpenAI-compatible model HTTP client with cancellable requests and protocol detection."""

from __future__ import annotations

import asyncio
import ipaddress
import queue
import threading
from typing import Any, cast
from urllib.parse import urlsplit

import httpx

from quantide.service.ai_assistant import AIAssistantConfig, redact_secrets
from quantide.service.ai_factor_tools import TOOL_SCHEMAS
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

_PROTOCOL_CACHE: dict[tuple[str, str], str] = {}


def _exception_chain(exc: BaseException) -> list[BaseException]:
    """Walk explicit and implicit causes without looping on shared exceptions."""
    seen: set[int] = set()
    chain: list[BaseException] = []
    pending: list[BaseException] = [exc]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        chain.append(current)
        for child in _child_exceptions(current):
            pending.append(child)
    return chain


def _child_exceptions(exc: BaseException) -> list[BaseException]:
    children = [child for child in (exc.__cause__, exc.__context__) if child is not None]
    nested = getattr(exc, "exceptions", None)
    if isinstance(nested, (list, tuple)):
        children.extend(item for item in nested if isinstance(item, BaseException))
    return children


def _chain_hits_local_network(exc: BaseException) -> bool:
    for item in _exception_chain(exc):
        errno = getattr(item, "errno", None)
        text = str(item)
        if errno == 65 or "No route to host" in text or "Errno 65" in text:
            return True
    return False


def _targets_local_network(base_url: str) -> bool:
    try:
        host = (urlsplit(str(base_url or "")).hostname or "").strip().lower()
    except ValueError:
        return False
    if not host:
        return False
    if host == "localhost" or host.endswith(".local"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # A bare hostname is not provably local; only explicit local names and IPs get this hint.
        return False
    return bool(
        address.is_private or address.is_loopback or address.is_link_local or address.is_unspecified
    )


def _unreachable_hint(exc: BaseException, base_url: str) -> str:
    hits_local = _chain_hits_local_network(exc) or (
        "All connection attempts failed" in str(exc) and _targets_local_network(base_url)
    )
    if not hits_local:
        return ""
    return (
        " 若服务端是 macOS，请在「系统设置 > 隐私与安全性 > 本地网络」中"
        "允许 MillionaireService，然后重试。"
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
            response = self._connect(url, headers, payload, cancel)
        except httpx.TimeoutException as exc:
            raise AIClientError("timeout", "模型请求超时。") from exc
        except httpx.RequestError as exc:
            message = redact_secrets(str(exc), self.config.api_key)
            hint = _unreachable_hint(exc, self.config.base_url)
            raise AIClientError("unreachable", f"模型端点不可达：{message}{hint}") from exc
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

    def _connect(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        cancel: threading.Event | None,
    ) -> httpx.Response:
        """Retry only connection setup, never a potentially accepted model request."""
        stop = cancel or threading.Event()
        for delay in (1, 4):
            if stop.is_set():
                raise AIClientError("cancelled", "模型请求已取消。")
            try:
                return self._post(url, headers, payload, cancel)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                if stop.wait(delay):
                    raise AIClientError("cancelled", "模型请求已取消。") from exc
        return self._post(url, headers, payload, cancel)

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
