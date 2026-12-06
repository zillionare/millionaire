"""Credential masking, persistence and connectivity probes for WP-4."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import httpx
import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.service.ai_assistant import (
    AIAssistantConfig,
    config_from_form,
    get_ai_assistant_config_path,
    load_ai_assistant_config,
    mask_api_key,
    public_view,
    redact_secrets,
    save_ai_assistant_config,
)
from quantide.service.ai_assistant import (
    test_ai_connection as probe_ai_connection,
)


@pytest.fixture
def config_home(tmp_path: Path):
    previous = set_app_config_dir_override(tmp_path / "config")
    yield tmp_path / "config"
    set_app_config_dir_override(previous)


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("", ""),
        ("abcd", "****"),
        ("sk-abcdefghijkl9a1f", "sk-****9a1f"),
        ("plainsecret", "****cret"),
    ],
)
def test_mask_api_key_never_returns_the_full_secret(key: str, expected: str) -> None:
    masked = mask_api_key(key)
    assert masked == expected
    if key:
        assert key not in masked


def test_config_public_view_and_repr_hide_key(config_home: Path) -> None:
    config = AIAssistantConfig(
        provider_preset="openai",
        base_url="https://api.openai.com/v1",
        model="gpt-4o-mini",
        api_key="sk-super-secret-1234",
    )
    view = config.public_view()

    assert view.api_key_masked == "sk-****1234"
    assert "sk-super-secret-1234" not in repr(config)
    assert "api_key" not in view.as_dict()
    assert "sk-super-secret-1234" not in json.dumps(view.as_dict(), ensure_ascii=False)


def test_config_persists_with_owner_only_permissions(config_home: Path) -> None:
    config = AIAssistantConfig(
        base_url="https://api.example.com/v1",
        model="mock-model",
        api_key="sk-secret-9876",
    )
    save_ai_assistant_config(config)

    path = get_ai_assistant_config_path()
    assert path.is_file()
    assert path.read_text(encoding="utf-8").find("sk-secret-9876") >= 0
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    loaded = load_ai_assistant_config()
    assert loaded is not None
    assert loaded.api_key == "sk-secret-9876"
    assert public_view(loaded).api_key_masked == "sk-****9876"


def test_save_rejects_an_empty_model_without_touching_the_file(config_home: Path) -> None:
    with pytest.raises(ValueError, match="模型名不能为空"):
        save_ai_assistant_config(
            AIAssistantConfig(base_url="https://api.example.com/v1", model="   ", api_key="sk-a")
        )

    assert not get_ai_assistant_config_path().exists()


def test_blank_form_key_keeps_existing_secret_for_the_same_url(config_home: Path) -> None:
    save_ai_assistant_config(
        AIAssistantConfig(
            base_url="https://api.example.com/v1",
            model="saved-model",
            api_key="sk-existing-9999",
        )
    )

    config = config_from_form(
        {
            "base_url": "https://api.example.com/v1/",
            "model": "deepseek-chat",
            "api_key": "",
            "timeout_seconds": "30",
            "max_repair_rounds": "2",
            "max_tool_steps": "9",
        },
        existing=load_ai_assistant_config(),
    )

    assert config.api_key == "sk-existing-9999"
    assert config.timeout_seconds == 30
    assert config.max_repair_rounds == 2
    assert config.max_tool_steps == 9


def test_blank_form_key_is_not_forwarded_to_a_different_url(config_home: Path) -> None:
    save_ai_assistant_config(
        AIAssistantConfig(
            base_url="https://api.example.com/v1",
            model="saved-model",
            api_key="sk-existing-9999",
        )
    )

    config = config_from_form(
        {
            "base_url": "https://other.example.net/v1",
            "model": "other-model",
            "api_key": "",
        },
        existing=load_ai_assistant_config(),
    )

    assert config.api_key == ""
    assert config.base_url == "https://other.example.net/v1"


def test_redact_secrets_handles_bearer_and_generic_tokens() -> None:
    text = "Authorization: Bearer sk-abcdefghijkl and key sk-super-secret-1234"
    redacted = redact_secrets(text, "sk-super-secret-1234")

    assert "sk-super-secret-1234" not in redacted
    assert "sk-abcdefghijkl" not in redacted


def _config() -> AIAssistantConfig:
    return AIAssistantConfig(
        provider_preset="openai",
        base_url="http://127.0.0.1:9/v1",
        model="mock-model",
        api_key="sk-test-secret-9999",
        timeout_seconds=5,
    )


@pytest.mark.parametrize(
    ("status_code", "code"),
    [
        (401, "auth_failed"),
        (403, "auth_failed"),
        (404, "model_not_found"),
        (429, "rate_limited"),
        (500, "http_error"),
    ],
)
def test_connectivity_classifies_http_failures_without_leaking_key(
    status_code: int, code: str
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"error": {"message": "bad sk-test-secret-9999"}})

    result = probe_ai_connection(_config(), transport=httpx.MockTransport(handler))

    assert result.ok is False
    assert result.code == code
    assert "sk-test-secret-9999" not in result.message
    assert "sk-test-secret-9999" not in result.message


def test_connectivity_distinguishes_network_timeout() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("cannot connect sk-test-secret-9999")

    result = probe_ai_connection(_config(), transport=httpx.MockTransport(handler))

    assert result.ok is False
    assert result.code == "unreachable"
    assert "sk-test-secret-9999" not in result.message
    assert "http://127.0.0.1:9/v1/chat/completions" in result.message


def test_connectivity_reports_missing_key_separately_from_invalid_key() -> None:
    config = AIAssistantConfig(
        provider_preset="custom",
        base_url="http://127.0.0.1:9/v1",
        model="mock-model",
        api_key="",
        timeout_seconds=5,
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "missing key"}})

    result = probe_ai_connection(config, transport=httpx.MockTransport(handler))

    assert result.ok is False
    assert result.code == "auth_required"
    assert "API Key" in result.message


def test_connectivity_rejects_incompatible_json() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not json")

    result = probe_ai_connection(_config(), transport=httpx.MockTransport(handler))

    assert result.ok is False
    assert result.code == "incompatible"


def test_connectivity_accepts_openai_compatible_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]},
        )

    result = probe_ai_connection(_config(), transport=httpx.MockTransport(handler))

    assert result.ok is True
    assert result.code == "ok"
    assert result.protocol == "chat_completions"


def test_connectivity_falls_back_to_responses_protocol() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                404, json={"error": {"message": "chat completions not supported"}}
            )
        return httpx.Response(
            200,
            json={
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "ok"}],
                    }
                ]
            },
        )

    result = probe_ai_connection(_config(), transport=httpx.MockTransport(handler))

    assert result.ok is True
    assert result.protocol == "responses"
    assert "Responses" in result.message
    assert paths == ["/v1/chat/completions", "/v1/responses"]


def test_connectivity_uses_stored_responses_protocol_directly() -> None:
    config = AIAssistantConfig(
        base_url="http://127.0.0.1:9/v1",
        model="mock-model",
        api_key="sk-test-secret-9999",
        api_protocol="responses",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/responses"
        return httpx.Response(
            200,
            json={
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "ok"}],
                    }
                ]
            },
        )

    result = probe_ai_connection(config, transport=httpx.MockTransport(handler))

    assert result.ok is True
    assert result.protocol == "responses"


def test_connectivity_discovers_a_chat_model_when_model_is_blank() -> None:
    config = AIAssistantConfig(
        base_url="http://127.0.0.1:9/v1",
        model="",
        api_key="sk-test-secret-9999",
        api_protocol="chat_completions",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(
                200,
                json={"data": [{"id": "text-embedding-3"}, {"id": "dsf"}]},
            )
        assert request.url.path == "/v1/chat/completions"
        assert json.loads(request.content)["model"] == "dsf"
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]},
        )

    result = probe_ai_connection(config, transport=httpx.MockTransport(handler))

    assert result.ok is True
    assert result.model == "dsf"


def test_unreachable_message_suggests_local_network_permission() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[Errno 65] No route to host")

    result = probe_ai_connection(_config(), transport=httpx.MockTransport(handler))

    assert result.code == "unreachable"
    assert "本地网络" in result.message


def test_bearer_prefix_is_stripped_from_the_saved_config_and_headers() -> None:
    from quantide.service.ai_protocol import request_headers

    config = AIAssistantConfig(
        base_url="https://api.example.com/v1",
        model="model-a",
        api_key="Bearer sk-prefixed-secret",
    )

    assert config.api_key == "sk-prefixed-secret"
    assert request_headers(config.api_key)["Authorization"] == "Bearer sk-prefixed-secret"
    assert request_headers(config.api_key, json_body=False).get("Content-Type") is None


def test_endpoint_suffixes_are_normalized_before_building_paths() -> None:
    from quantide.service.ai_protocol import chat_url, models_url, responses_url

    assert models_url("https://api.example.com/v1/chat/completions") == (
        "https://api.example.com/v1/models"
    )
    assert chat_url("https://api.example.com/v1/responses") == (
        "https://api.example.com/v1/chat/completions"
    )
    assert responses_url("https://api.example.com/v1/models") == (
        "https://api.example.com/v1/responses"
    )


def test_fetch_ai_models_ranks_chat_models_first_and_uses_get_headers() -> None:
    from quantide.service.ai_assistant import fetch_ai_models

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["headers"] = dict(request.headers)
        return httpx.Response(
            200,
            json={"data": [{"id": "text-embedding-3"}, {"id": "dsf"}, {"id": "dsf"}]},
        )

    config = AIAssistantConfig(
        base_url="https://api.example.com/v1",
        model="",
        api_key="Bearer sk-models-secret",
    )
    result = fetch_ai_models(config, transport=httpx.MockTransport(handler))

    assert result.ok is True
    assert result.models == ["dsf", "text-embedding-3"]
    assert seen["path"] == "/v1/models"
    assert seen["headers"]["authorization"] == "Bearer sk-models-secret"
    assert "content-type" not in seen["headers"]


def test_fetch_ai_models_redacts_secrets_from_denied_responses() -> None:
    from quantide.service.ai_assistant import fetch_ai_models

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={"error": {"message": "bad key sk-models-secret"}},
        )

    result = fetch_ai_models(
        AIAssistantConfig(
            base_url="https://api.example.com/v1",
            model="",
            api_key="sk-models-secret",
        ),
        transport=httpx.MockTransport(handler),
    )

    assert result.ok is False
    assert result.code == "auth_failed"
    assert "sk-models-secret" not in result.message
    assert "sk-****cret" in result.message


def test_blank_model_probe_skips_forbidden_candidates_until_one_works() -> None:
    attempted = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "model-a"}, {"id": "model-b"}]})
        payload = json.loads(request.content)
        attempted.append(payload["model"])
        if payload["model"] == "model-a":
            return httpx.Response(403, json={"error": {"message": "no permission"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    result = probe_ai_connection(
        AIAssistantConfig(
            base_url="https://api.example.com/v1",
            model="",
            api_key="sk-candidates-secret",
            api_protocol="chat_completions",
        ),
        transport=httpx.MockTransport(handler),
    )

    assert result.ok is True
    assert result.model == "model-b"
    assert attempted == ["model-a", "model-b"]


def test_blank_model_probe_names_every_attempted_model_on_permission_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "model-a"}, {"id": "model-b"}]})
        return httpx.Response(403, json={"error": {"message": "no permission"}})

    result = probe_ai_connection(
        AIAssistantConfig(
            base_url="https://api.example.com/v1",
            model="",
            api_key="sk-candidates-secret",
            api_protocol="chat_completions",
        ),
        transport=httpx.MockTransport(handler),
    )

    assert result.ok is False
    assert result.code == "auth_failed"
    assert "已尝试模型：model-a、model-b" in result.message
    assert "请从模型下拉框中选择当前 API Key 有权限的模型" in result.message
