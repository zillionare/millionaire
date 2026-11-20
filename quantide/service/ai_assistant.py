"""Optional OpenAI-compatible assistant configuration and credential masking."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

import httpx
from loguru import logger

from quantide.config.paths import ensure_app_config_dir
from quantide.core.atomic_files import write_json
from quantide.service.ai_protocol import (
    PROTOCOL_LABELS,
    DetectedProtocol,
    Protocol,
    chat_payload,
    chat_url,
    model_ids,
    models_url,
    normalize_api_key,
    normalize_protocol,
    parse_chat_message,
    parse_responses_message,
    rank_models,
    request_headers,
    response_error_detail,
    responses_payload,
    responses_url,
    unsupported_protocol,
)

ProviderPreset = Literal["deepseek", "dashscope", "openai", "ollama", "custom"]
PROVIDER_PRESETS: dict[ProviderPreset, dict[str, Any]] = {
    "deepseek": {
        "label": "DeepSeek",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "api_key_required": True,
    },
    "dashscope": {
        "label": "通义千问 DashScope",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
        "api_key_required": True,
    },
    "openai": {
        "label": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "api_key_required": True,
    },
    "ollama": {
        "label": "本地 Ollama",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "llama3.1",
        "api_key_required": False,
    },
    "custom": {
        "label": "自定义 OpenAI 兼容端点",
        "base_url": "",
        "model": "",
        "api_key_required": False,
    },
}
PROVIDER_CHOICES: tuple[ProviderPreset, ...] = (
    "deepseek",
    "dashscope",
    "openai",
    "ollama",
    "custom",
)
DEFAULT_PROVIDER: ProviderPreset = "custom"
CONFIG_FILENAME = "ai_assistant.json"
_KEY_PATTERN = re.compile(r"sk-[A-Za-z0-9_-]{6,}")
_BEARER_PATTERN = re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s,;]+")


def default_base_url(provider: str) -> str:
    """Return the recommended base URL for a provider preset."""
    return str(PROVIDER_PRESETS.get(_provider(provider), {}).get("base_url") or "")


def default_model(provider: str) -> str:
    """Return the recommended model name for a provider preset."""
    return str(PROVIDER_PRESETS.get(_provider(provider), {}).get("model") or "")


def _provider(value: str) -> ProviderPreset:
    normalized = str(value or DEFAULT_PROVIDER).strip().lower()
    return normalized if normalized in PROVIDER_CHOICES else DEFAULT_PROVIDER


def mask_api_key(api_key: str) -> str:
    """Return a display-safe key mask that never contains the full secret."""
    key = str(api_key or "").strip()
    if not key:
        return ""
    if len(key) <= 4:
        return "****"
    prefix = "sk-" if key.startswith("sk-") else ""
    return f"{prefix}****{key[-4:]}"


def redact_secrets(text: object, *secrets: str) -> str:
    """Redact configured keys and generic OpenAI-style tokens from text."""
    redacted = str(text or "")
    for secret in secrets:
        if secret:
            redacted = redacted.replace(secret, mask_api_key(secret))
    redacted = _KEY_PATTERN.sub(lambda match: mask_api_key(match.group(0)), redacted)
    return _BEARER_PATTERN.sub(r"\1****", redacted)


@dataclass(frozen=True)
class AIAssistantConfig:
    """Durable assistant settings; ``api_key`` is never logged by repr."""

    provider_preset: ProviderPreset = DEFAULT_PROVIDER
    base_url: str = field(default_factory=lambda: default_base_url(DEFAULT_PROVIDER))
    model: str = field(default_factory=lambda: default_model(DEFAULT_PROVIDER))
    api_key: str = field(default="", repr=False)
    timeout_seconds: int = 60
    max_repair_rounds: int = 3
    max_tool_steps: int = 12
    api_protocol: Protocol = "auto"

    def __post_init__(self) -> None:
        provider = _provider(self.provider_preset)
        base_url = str(self.base_url or default_base_url(provider)).strip().rstrip("/")
        model = str(self.model or default_model(provider)).strip()
        if not base_url:
            raise ValueError("AI 助手 base_url 不能为空")
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("AI 助手 base_url 必须以 http:// 或 https:// 开头")
        if not 1 <= int(self.timeout_seconds) <= 600:
            raise ValueError("AI 助手 timeout_seconds 必须在 1~600 秒之间")
        if not 1 <= int(self.max_repair_rounds) <= 10:
            raise ValueError("AI 助手 max_repair_rounds 必须在 1~10 之间")
        if not 1 <= int(self.max_tool_steps) <= 64:
            raise ValueError("AI 助手 max_tool_steps 必须在 1~64 之间")
        object.__setattr__(self, "provider_preset", provider)
        object.__setattr__(self, "base_url", base_url)
        object.__setattr__(self, "model", model)
        object.__setattr__(self, "api_key", normalize_api_key(self.api_key))
        object.__setattr__(self, "timeout_seconds", int(self.timeout_seconds))
        object.__setattr__(self, "max_repair_rounds", int(self.max_repair_rounds))
        object.__setattr__(self, "max_tool_steps", int(self.max_tool_steps))
        object.__setattr__(self, "api_protocol", normalize_protocol(self.api_protocol))

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> AIAssistantConfig:
        provider = _provider(str(payload.get("provider_preset") or DEFAULT_PROVIDER))
        return cls(
            provider_preset=provider,
            base_url=str(payload.get("base_url") or default_base_url(provider)),
            model=str(payload.get("model") or default_model(provider)),
            api_key=str(payload.get("api_key") or ""),
            timeout_seconds=int(payload.get("timeout_seconds") or 60),
            max_repair_rounds=int(payload.get("max_repair_rounds") or 3),
            max_tool_steps=int(payload.get("max_tool_steps") or 12),
            api_protocol=normalize_protocol(payload.get("api_protocol")),
        )

    def as_dict(self) -> dict[str, Any]:
        """Return the durable payload, including the key for persistence only."""
        return asdict(self)

    def public_view(self) -> AIAssistantPublicView:
        return AIAssistantPublicView(
            configured=bool(self.base_url and self.model),
            provider_preset=self.provider_preset,
            base_url=self.base_url,
            model=self.model,
            api_key_masked=mask_api_key(self.api_key),
            timeout_seconds=self.timeout_seconds,
            max_repair_rounds=self.max_repair_rounds,
            max_tool_steps=self.max_tool_steps,
            api_protocol=self.api_protocol,
        )

    def with_api_key(self, api_key: str) -> AIAssistantConfig:
        return replace(self, api_key=str(api_key or "").strip())


@dataclass(frozen=True)
class AIAssistantPublicView:
    """Front-end safe assistant settings without plaintext credentials."""

    configured: bool
    provider_preset: ProviderPreset
    base_url: str
    model: str
    api_key_masked: str
    timeout_seconds: int = 60
    max_repair_rounds: int = 3
    max_tool_steps: int = 12
    api_protocol: Protocol = "auto"

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AIConnectivityResult:
    """Typed, credential-safe connectivity probe result."""

    ok: bool
    code: str
    message: str
    status_code: int | None = None
    protocol: str = ""
    model: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AIModelsResult:
    """Credential-safe result of a ``/models`` catalogue request."""

    ok: bool
    code: str
    message: str
    models: list[str] = field(default_factory=list)
    status_code: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _empty_public_view() -> AIAssistantPublicView:
    return AIAssistantPublicView(
        configured=False,
        provider_preset=DEFAULT_PROVIDER,
        base_url="",
        model="",
        api_key_masked="",
    )


def get_ai_assistant_config_path() -> Path:
    """Return the durable, user-private assistant config path."""
    return ensure_app_config_dir() / CONFIG_FILENAME


def load_ai_assistant_config() -> AIAssistantConfig | None:
    """Load persisted settings; malformed or absent files are treated as unconfigured."""
    path = get_ai_assistant_config_path()
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return None
        return AIAssistantConfig.from_dict(payload)
    except (OSError, ValueError, TypeError):
        logger.warning("AI 助手配置读取失败；请重新填写。")
        return None


def save_ai_assistant_config(config: AIAssistantConfig) -> AIAssistantPublicView:
    """Persist settings atomically with owner-only permissions on POSIX."""
    if not config.model.strip():
        raise ValueError(
            "AI 助手模型名不能为空；请填写模型名，或点击「测试连接并保存」自动从 /models 选择"
        )
    path = get_ai_assistant_config_path()
    write_json(path, config.as_dict())
    if os.name != "nt":
        os.chmod(path, 0o600)
    return config.public_view()


def save_ai_assistant_settings(
    *,
    provider_preset: str = "custom",
    base_url: str,
    model: str,
    api_key: str = "",
    timeout_seconds: int = 60,
    max_repair_rounds: int = 3,
    max_tool_steps: int = 12,
    api_protocol: str = "auto",
) -> AIAssistantPublicView:
    """Validate and persist one settings form submission."""
    config = AIAssistantConfig(
        provider_preset=_provider(provider_preset),
        base_url=base_url,
        model=model,
        api_key=api_key,
        timeout_seconds=timeout_seconds,
        max_repair_rounds=max_repair_rounds,
        max_tool_steps=max_tool_steps,
        api_protocol=normalize_protocol(api_protocol),
    )
    return save_ai_assistant_config(config)


def _effective_base_url(value: object, provider: ProviderPreset) -> str:
    """Normalize an optional form value the same way AIAssistantConfig does."""
    return str(value or default_base_url(provider)).strip().rstrip("/")


def config_from_form(
    values: Mapping[str, Any], *, existing: AIAssistantConfig | None = None
) -> AIAssistantConfig:
    """Build config from form values, reusing a saved key only for the same URL.

    A blank key means "keep the saved credential" only when the submitted
    endpoint is the one that credential belongs to.  Changing Base URL (or the
    provider default it resolves to) must never forward the old key to a new
    host.
    """
    provider = _provider(str(values.get("provider_preset") or DEFAULT_PROVIDER))
    base_url = _effective_base_url(values.get("base_url"), provider)
    saved_key = ""
    if existing is not None:
        existing_url = _effective_base_url(existing.base_url, _provider(existing.provider_preset))
        if existing_url == base_url:
            saved_key = existing.api_key
    protocol = values.get("api_protocol")
    if protocol is None and existing is not None:
        protocol = existing.api_protocol
    return AIAssistantConfig(
        provider_preset=provider,
        base_url=base_url,
        model=str(values.get("model") or "").strip(),
        api_key=str(values.get("api_key") or "").strip() or saved_key,
        timeout_seconds=int(str(values.get("timeout_seconds") or 60)),
        max_repair_rounds=int(str(values.get("max_repair_rounds") or 3)),
        max_tool_steps=int(str(values.get("max_tool_steps") or 12)),
        api_protocol=normalize_protocol(protocol),
    )


def public_view(config: AIAssistantConfig | None = None) -> AIAssistantPublicView:
    """Return a safe view for an explicit config or the persisted config."""
    resolved = config if config is not None else load_ai_assistant_config()
    if resolved is None:
        return _empty_public_view()
    return resolved.public_view()


def resolved_config(config: AIAssistantConfig, result: AIConnectivityResult) -> AIAssistantConfig:
    """Apply the probed model and protocol to a draft config before saving."""
    protocol = normalize_protocol(result.protocol or config.api_protocol)
    if protocol == "auto":
        protocol = config.api_protocol
    return replace(
        config,
        model=result.model or config.model,
        api_protocol=protocol,
    )


def save_successful_probe(
    config: AIAssistantConfig, result: AIConnectivityResult
) -> AIAssistantPublicView | None:
    """Persist only successful probes, including the detected protocol."""
    if not result.ok:
        return None
    return save_ai_assistant_config(resolved_config(config, result))


def _chat_url(base_url: str) -> str:
    return chat_url(base_url)


def _headers(config: AIAssistantConfig) -> dict[str, str]:
    return request_headers(config.api_key)


def _json_message(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise ValueError("响应不是合法 JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("响应 JSON 不是对象")
    return payload


def _error_detail(response: httpx.Response, api_key: str) -> str:
    return redact_secrets(response_error_detail(response), api_key).strip()


def _classify_status(
    status_code: int, config: AIAssistantConfig, detail: str = ""
) -> tuple[str, str]:
    if status_code in {401, 403}:
        if config.api_key:
            suffix = f" {detail}" if detail else ""
            return (
                "auth_failed",
                f"鉴权失败：请检查 API Key 是否有效以及是否有模型权限。{suffix}".strip(),
            )
        return (
            "auth_required",
            "端点要求鉴权：请填写该网关的 API Key，或将网关配置为允许无密钥访问。",
        )
    suffix = f" {detail}" if detail else ""
    if status_code == 404:
        return "model_not_found", f"模型名不存在或端点路径错误（404）。{suffix}".strip()
    if status_code == 429:
        return "rate_limited", "请求被限流（429），请稍后重试或检查额度。"
    return "http_error", f"端点返回 HTTP {status_code}。{suffix}".strip()


def _unreachable(config: AIAssistantConfig, exc: Exception) -> AIConnectivityResult:
    message = redact_secrets(str(exc), config.api_key)
    target = redact_secrets(chat_url(config.base_url), config.api_key)
    hint = "请确认服务端主机可访问该地址。"
    if "No route to host" in message or "Errno 65" in message:
        hint = (
            "若服务端是 macOS，请在「系统设置 > 隐私与安全性 > 本地网络」中"
            "允许 MillionaireService，然后重试。"
        )
    return AIConnectivityResult(
        False,
        "unreachable",
        f"网络不可达：{message}（目标 {target}）。{hint}",
    )


def _get_headers(config: AIAssistantConfig) -> dict[str, str]:
    return request_headers(config.api_key, json_body=False)


def _read_model_catalogue(
    response: httpx.Response, config: AIAssistantConfig
) -> tuple[list[str], AIConnectivityResult | None]:
    if response.status_code >= 400:
        detail = _error_detail(response, config.api_key)
        code, message = _classify_status(response.status_code, config, detail)
        return [], AIConnectivityResult(
            False, code, f"自动获取模型失败：{message}", response.status_code
        )
    try:
        payload = _json_message(response)
    except ValueError as exc:
        return [], AIConnectivityResult(
            False, "incompatible", f"模型列表格式不兼容：{exc}", response.status_code
        )
    models = rank_models(model_ids(payload))
    if not models:
        return [], AIConnectivityResult(
            False,
            "model_required",
            "未填写模型，且端点 /models 未返回可用模型；请手动填写模型名。",
            response.status_code,
        )
    return models, None


def _models_candidates(
    client: httpx.Client, config: AIAssistantConfig
) -> tuple[list[str], AIConnectivityResult | None]:
    if config.model:
        return [config.model], None
    response = client.get(models_url(config.base_url), headers=_get_headers(config))
    models, failure = _read_model_catalogue(response, config)
    return models[:5], failure


def fetch_ai_models(
    config: AIAssistantConfig,
    *,
    transport: httpx.BaseTransport | None = None,
) -> AIModelsResult:
    """Fetch the endpoint's model catalogue without leaking credentials."""
    try:
        with httpx.Client(
            timeout=float(config.timeout_seconds),
            trust_env=False,
            transport=transport,
        ) as client:
            response = client.get(models_url(config.base_url), headers=_get_headers(config))
            if response.status_code >= 400:
                detail = _error_detail(response, config.api_key)
                code, message = _classify_status(response.status_code, config, detail)
                return AIModelsResult(
                    False,
                    code,
                    redact_secrets(message, config.api_key),
                    status_code=response.status_code,
                )
            try:
                payload = _json_message(response)
            except ValueError as exc:
                return AIModelsResult(
                    False,
                    "incompatible",
                    f"模型列表格式不兼容：{exc}",
                    status_code=response.status_code,
                )
            models = rank_models(model_ids(payload))
            if not models:
                return AIModelsResult(
                    False,
                    "no_models",
                    "端点 /models 未返回可用模型；请手动填写模型名。",
                    status_code=response.status_code,
                )
            return AIModelsResult(
                True,
                "ok",
                f"已获取 {len(models)} 个模型。",
                models=models,
                status_code=response.status_code,
            )
    except httpx.TimeoutException:
        return AIModelsResult(False, "timeout", "拉取模型列表超时，请检查网络或端点地址。")
    except httpx.RequestError as exc:
        failure = _unreachable(config, exc)
        return AIModelsResult(False, failure.code, failure.message)
    except Exception as exc:  # pragma: no cover - defensive boundary
        return AIModelsResult(
            False, "error", redact_secrets(f"拉取模型列表失败：{exc}", config.api_key)
        )


def _probe_protocol(
    client: httpx.Client,
    config: AIAssistantConfig,
    model: str,
    protocol: DetectedProtocol,
    *,
    allow_fallback: bool,
) -> AIConnectivityResult | None:
    """Return a probe result; None means automatic mode should try the next protocol."""
    if protocol == "chat_completions":
        response = client.post(
            chat_url(config.base_url),
            headers=_headers(config),
            json=chat_payload(
                model,
                [{"role": "user", "content": "只回复 ok"}],
                max_tokens=1,
                temperature=0,
            ),
        )
    else:
        response = client.post(
            responses_url(config.base_url),
            headers=_headers(config),
            json=responses_payload(
                model,
                [{"role": "user", "content": "只回复 ok"}],
                max_output_tokens=16,
                temperature=0,
            ),
        )
    if response.status_code >= 400:
        if allow_fallback and unsupported_protocol(response, protocol):
            return None
        detail = _error_detail(response, config.api_key)
        code, message = _classify_status(response.status_code, config, detail)
        return AIConnectivityResult(False, code, message, response.status_code, protocol, model)
    try:
        body = _json_message(response)
        if protocol == "chat_completions":
            parse_chat_message(body)
        else:
            parse_responses_message(body)
    except ValueError as exc:
        return AIConnectivityResult(
            False,
            "incompatible",
            f"响应格式不兼容：{exc}",
            response.status_code,
            protocol,
            model,
        )
    label = PROTOCOL_LABELS[protocol]
    return AIConnectivityResult(
        True,
        "ok",
        f"连接成功：{model}（{label}）",
        response.status_code,
        protocol,
        model,
    )


def test_ai_connection(
    config: AIAssistantConfig,
    *,
    transport: httpx.BaseTransport | None = None,
) -> AIConnectivityResult:
    """Probe Chat Completions, then Responses, and classify failures safely."""
    protocols: list[DetectedProtocol]
    if config.api_protocol == "auto":
        protocols = ["chat_completions", "responses"]
    else:
        protocols = [config.api_protocol]
    try:
        with httpx.Client(
            timeout=float(config.timeout_seconds),
            trust_env=False,
            transport=transport,
        ) as client:
            candidates, failure = _models_candidates(client, config)
            if failure is not None:
                return failure
            result = _probe_candidates(client, config, candidates, protocols)
            if result is None:
                return AIConnectivityResult(False, "incompatible", "端点未返回可用的模型响应。")
            if result.ok or config.model:
                return result
            attempted = "、".join(candidates)
            return AIConnectivityResult(
                False,
                result.code,
                f"已尝试模型：{attempted}。{result.message} "
                "请从模型下拉框中选择当前 API Key 有权限的模型。",
                result.status_code,
            )
    except httpx.TimeoutException:
        return AIConnectivityResult(False, "timeout", "连接超时，请检查网络或端点地址。")
    except httpx.RequestError as exc:
        return _unreachable(config, exc)
    return AIConnectivityResult(False, "incompatible", "端点未返回可用的模型响应。")


def _probe_candidates(
    client: httpx.Client,
    config: AIAssistantConfig,
    candidates: list[str],
    protocols: list[DetectedProtocol],
) -> AIConnectivityResult | None:
    """Probe auto-selected models, skipping permission failures to find a usable one."""
    failures: AIConnectivityResult | None = None
    for model in candidates:
        for index, protocol in enumerate(protocols):
            result = _probe_protocol(
                client,
                config,
                model,
                protocol,
                allow_fallback=index + 1 < len(protocols),
            )
            if result is None:
                continue
            if result.ok:
                return result
            failures = result
            if config.model or result.code not in {"auth_failed", "model_not_found"}:
                return result
            break
    return failures


check_ai_connection = test_ai_connection


def test_saved_ai_connection() -> AIConnectivityResult:
    """Probe the persisted assistant settings."""
    config = load_ai_assistant_config()
    if config is None:
        return AIConnectivityResult(False, "not_configured", "尚未配置 AI 助手。")
    return test_ai_connection(config)


__all__ = [
    "AIAssistantConfig",
    "AIAssistantPublicView",
    "AIConnectivityResult",
    "AIModelsResult",
    "PROVIDER_CHOICES",
    "PROVIDER_PRESETS",
    "check_ai_connection",
    "config_from_form",
    "default_base_url",
    "default_model",
    "fetch_ai_models",
    "get_ai_assistant_config_path",
    "load_ai_assistant_config",
    "mask_api_key",
    "public_view",
    "redact_secrets",
    "resolved_config",
    "save_ai_assistant_config",
    "save_ai_assistant_settings",
    "save_successful_probe",
    "test_ai_connection",
    "test_saved_ai_connection",
]


# These are library APIs, not pytest test cases when imported into test modules.
test_ai_connection.__test__ = False  # type: ignore[attr-defined]
test_saved_ai_connection.__test__ = False  # type: ignore[attr-defined]
