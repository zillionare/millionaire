"""OpenAI-compatible protocol payloads shared by settings probes and the agent."""

from __future__ import annotations

from typing import Any, Literal

import httpx

Protocol = Literal["auto", "chat_completions", "responses"]
DetectedProtocol = Literal["chat_completions", "responses"]
PROTOCOLS: tuple[Protocol, ...] = ("auto", "chat_completions", "responses")
PROTOCOL_LABELS: dict[str, str] = {
    "chat_completions": "Chat Completions",
    "responses": "Responses",
}
_UNSUPPORTED_HINTS = (
    "unsupported",
    "not supported",
    "does not support",
    "unknown endpoint",
    "invalid url",
    "no such endpoint",
    "chat completions",
    "responses api",
    "requires a native responses target",
)
_MODEL_EXCLUDES = (
    "embed",
    "whisper",
    "tts",
    "audio",
    "moderation",
    "rerank",
    "dall-e",
    "image",
)


def normalize_protocol(value: object) -> Protocol:
    """Return a supported protocol, defaulting to automatic detection."""
    normalized = str(value or "auto").strip().lower().replace("-", "_")
    aliases = {"chat": "chat_completions", "completions": "chat_completions"}
    normalized = aliases.get(normalized, normalized)
    return normalized if normalized in PROTOCOLS else "auto"


def response_error_detail(response: httpx.Response) -> str:
    """Return a short provider error message without credentials."""
    try:
        payload = response.json()
    except ValueError:
        try:
            return str(response.text or "").strip()[:300]
        except Exception:
            return ""
    if not isinstance(payload, dict):
        return ""
    error = payload.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or "")[:300]
    if error:
        return str(error)[:300]
    return str(payload.get("message") or "")[:300]


def chat_url(base_url: str) -> str:
    base = str(base_url or "").strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


def responses_url(base_url: str) -> str:
    base = str(base_url or "").strip().rstrip("/")
    if base.endswith("/responses"):
        return base
    return f"{base}/responses"


def models_url(base_url: str) -> str:
    base = str(base_url or "").strip().rstrip("/")
    if base.endswith("/models"):
        return base
    return f"{base}/models"


def request_headers(api_key: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def chat_payload(
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    *,
    max_tokens: int | None = None,
    temperature: float | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"model": model, "messages": messages}
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    if temperature is not None:
        payload["temperature"] = temperature
    return payload


def _responses_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function") if tool.get("type") == "function" else tool
        if not isinstance(function, dict) or not function.get("name"):
            continue
        converted.append(
            {
                "type": "function",
                "name": function.get("name"),
                "description": function.get("description") or "",
                "parameters": function.get("parameters") or {"type": "object"},
            }
        )
    return converted


def _text_content(text: object, *, output: bool = False) -> list[dict[str, Any]]:
    part_type = "output_text" if output else "input_text"
    return [{"type": part_type, "text": str(text or "")}]


def _assistant_items(message: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    text = str(message.get("content") or "").strip()
    if text:
        items.append(
            {
                "type": "message",
                "role": "assistant",
                "content": _text_content(text, output=True),
            }
        )
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        function = call.get("function")
        if not isinstance(function, dict):
            continue
        items.append(
            {
                "type": "function_call",
                "call_id": str(call.get("id") or ""),
                "name": str(function.get("name") or ""),
                "arguments": function.get("arguments") or "{}",
            }
        )
    return items


def responses_input(
    messages: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    """Translate chat-style history into Responses input items."""
    instructions: list[str] = []
    items: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "")
        content = message.get("content")
        if role == "system":
            instructions.append(str(content or ""))
        elif role == "user":
            items.append({"type": "message", "role": "user", "content": _text_content(content)})
        elif role == "assistant":
            items.extend(_assistant_items(message))
        elif role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": str(message.get("tool_call_id") or ""),
                    "output": str(content or ""),
                }
            )
    return "\n\n".join(part for part in instructions if part).strip(), items


def responses_payload(
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    *,
    max_output_tokens: int | None = None,
    temperature: float | None = None,
) -> dict[str, Any]:
    instructions, items = responses_input(messages)
    payload: dict[str, Any] = {"model": model, "input": items}
    if instructions:
        payload["instructions"] = instructions
    converted_tools = _responses_tools(tools)
    if converted_tools:
        payload["tools"] = converted_tools
        payload["tool_choice"] = "auto"
    if max_output_tokens is not None:
        payload["max_output_tokens"] = max_output_tokens
    if temperature is not None:
        payload["temperature"] = temperature
    return payload


def parse_chat_message(body: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a Chat Completions assistant message."""
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ValueError("响应缺少 choices。")
    message = choices[0].get("message")
    if not isinstance(message, dict):
        raise ValueError("响应缺少 message。")
    return message


def _message_text(item: dict[str, Any]) -> list[str]:
    parts: list[str] = []
    for part in item.get("content") or []:
        if not isinstance(part, dict):
            continue
        if str(part.get("type") or "") not in {"output_text", "text", "input_text"}:
            continue
        text = str(part.get("text") or "")
        if text:
            parts.append(text)
    return parts


def _function_call(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(item.get("call_id") or item.get("id") or ""),
        "type": "function",
        "function": {
            "name": str(item.get("name") or ""),
            "arguments": item.get("arguments") or "{}",
        },
    }


def _responses_parts(output: list[Any]) -> tuple[list[str], list[dict[str, Any]]]:
    text_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for item in output:
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("type") or "")
        if item_type == "message":
            text_parts.extend(_message_text(item))
        elif item_type == "output_text":
            text = str(item.get("text") or "")
            if text:
                text_parts.append(text)
        elif item_type == "function_call":
            tool_calls.append(_function_call(item))
    return text_parts, tool_calls


def parse_responses_message(body: dict[str, Any]) -> dict[str, Any]:
    """Normalize a Responses API result into a chat-style assistant message."""
    output = body.get("output")
    if not isinstance(output, list):
        raise ValueError("响应缺少 output。")
    text_parts, tool_calls = _responses_parts(output)
    if not text_parts and not tool_calls:
        top_level = body.get("output_text")
        if isinstance(top_level, str) and top_level:
            text_parts.append(top_level)
    if not text_parts and not tool_calls:
        raise ValueError("响应缺少文本或工具调用。")
    message: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts)}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return message


def unsupported_protocol(response: httpx.Response, protocol: str) -> bool:
    """Whether an error means this endpoint wants the other protocol."""
    status = int(response.status_code)
    if status in {404, 405, 501}:
        return protocol == "chat_completions" or status in {405, 501}
    if status != 400:
        return False
    try:
        detail = response.text.lower()
    except Exception:
        return False
    return any(hint in detail for hint in _UNSUPPORTED_HINTS)


def select_model(models: list[str]) -> str:
    """Pick a chat-capable model from an endpoint's model list."""
    usable = [
        model
        for model in (str(item).strip() for item in models)
        if model and not any(marker in model.lower() for marker in _MODEL_EXCLUDES)
    ]
    return usable[0] if usable else ""


def model_ids(payload: object) -> list[str]:
    """Extract model identifiers from common /models payload shapes."""
    if isinstance(payload, list):
        entries = payload
    elif isinstance(payload, dict):
        entries = payload.get("data") or payload.get("models") or []
    else:
        return []
    if not isinstance(entries, list):
        return []
    identifiers: list[str] = []
    for entry in entries:
        if isinstance(entry, str):
            identifiers.append(entry)
        elif isinstance(entry, dict):
            value = entry.get("id") or entry.get("name") or entry.get("model")
            if value:
                identifiers.append(str(value))
    return identifiers


__all__ = [
    "DetectedProtocol",
    "PROTOCOLS",
    "PROTOCOL_LABELS",
    "Protocol",
    "chat_payload",
    "chat_url",
    "model_ids",
    "models_url",
    "normalize_protocol",
    "parse_chat_message",
    "parse_responses_message",
    "request_headers",
    "response_error_detail",
    "responses_payload",
    "responses_url",
    "select_model",
    "unsupported_protocol",
]
