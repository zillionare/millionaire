"""missing_env -> awaiting_input session loop and credential resume."""

from __future__ import annotations

import json
import textwrap
from typing import Any

import httpx
import lxml.html
import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.data.datasets import provider_secrets as secrets
from quantide.service import ai_agent
from quantide.service.ai_agent import register_transport, run_agent_round
from quantide.service.ai_studio_store import (
    append_message,
    create_session,
    ensure_ai_studio_tables,
    get_session,
    latest_assistant_cards,
)
from quantide.web.pages.studio_cards import card
from tests.support.provider_fixture import adapt_provider_source, write_dataset_parquet
from tests.unit.quantide.service.test_ai_workbench import (
    _config,
    _text_response,
    _tool_response,
)

_PROVIDER = """
import pathlib

import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = pathlib.Path(__file__).resolve().parent


def read(request: DatasetRequest) -> pl.DataFrame:
    frame = pl.read_parquet(_HERE / "st_status.parquet")
    if request.markets:
        frame = frame.filter(
            pl.col("asset").str.split(".").list.last().is_in(list(request.markets))
        )
    return frame


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="env_st",
    display_name="env st_status",
    version="1.0.0",
    env_requirements=("MY_API_KEY",),
    capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
    read=read,
)
"""


@pytest.fixture
def studio(tmp_path, monkeypatch):
    from quantide.data.datasets.samples import read_sample
    from quantide.data.sqlite import db

    config = tmp_path / "config"
    market = tmp_path / "market"
    providers = config / "providers"
    providers.mkdir(parents=True)
    previous = set_app_config_dir_override(config)
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(market))
    monkeypatch.delenv("MY_API_KEY", raising=False)
    db._initialized = False
    db.init(tmp_path / "app.db")
    ensure_ai_studio_tables()
    write_dataset_parquet(providers, "st_status", read_sample("st_status"))
    yield config, providers
    set_app_config_dir_override(previous)


def _session(kind: str = "data_provider") -> str:
    return str(create_session("接入需凭证数据源", artifact_kind=kind)["session_id"])


def test_missing_env_enters_awaiting_input_with_settings_link(studio, monkeypatch):
    session_id = _session()
    executor_calls: list[str] = []

    def executor(name: str, arguments: dict[str, Any], cancel=None, **_kwargs) -> dict[str, Any]:
        executor_calls.append(name)
        if name == "write_provider_plugin":
            return {
                "ok": True,
                "provider_id": "env_st",
                "source_hash": "hash1",
                "smoke_check": {"passed": True},
            }
        return {
            "ok": False,
            "code": "missing_env",
            "provider_id": "env_st",
            "missing_env": ["MY_API_KEY"],
            "message": "缺少环境变量 MY_API_KEY",
        }

    monkeypatch.setattr(ai_agent, "_execute", executor)
    responses = [
        _tool_response([("write_provider_plugin", {"provider_id": "env_st", "code": "X"})]),
        _tool_response([("run_provider_wind_tunnel", {"provider_id": "env_st"})]),
        _text_response("不应继续。"),
    ]
    register_transport(session_id, httpx.MockTransport(lambda request: responses.pop(0)))
    try:
        result = run_agent_round(session_id, "接入数据源", _config(max_repair_rounds=3))
    finally:
        ai_agent._TRANSPORTS.pop(session_id, None)

    assert result["status"] == "awaiting_input"
    assert get_session(session_id)["status"] == "awaiting_input"
    assert "MY_API_KEY" in result["content"]
    assert "/system/datasource/?secret_names=MY_API_KEY#provider-secrets" in result["content"]
    assert "已保存" in result["content"] and "不消耗自动修复轮次" in result["content"]
    assert executor_calls == ["write_provider_plugin", "run_provider_wind_tunnel"]
    cards = latest_assistant_cards(session_id)
    assert not any(item.get("stage") == "repair" for item in cards)
    wind = next(item for item in cards if item.get("stage") == "wind_tunnel")
    assert wind["code"] == "missing_env"
    assert wind["missing_env"] == ["MY_API_KEY"]
    assert wind["settings_url"] == "/system/datasource/?secret_names=MY_API_KEY#provider-secrets"
    assert wind["status_text"] == "待配置凭证"
    html = lxml.html.fromstring(str(card(wind, session_id, "", 0)))
    links = html.xpath('.//a[@data-missing-env-link="1"]/@href')
    assert links == ["/system/datasource/?secret_names=MY_API_KEY#provider-secrets"]
    assert "q-btn q-btn--sm q-btn--ghost" in html.xpath(".//a/@class")[0]


def test_missing_env_without_names_links_to_generic_secrets_anchor(studio, monkeypatch):
    session_id = _session()
    monkeypatch.setattr(
        ai_agent,
        "_execute",
        lambda name, arguments, cancel=None, **_kwargs: {
            "ok": False,
            "code": "missing_env",
            "provider_id": "env_st",
            "message": "缺少环境变量",
        },
    )
    responses = [
        _tool_response([("run_provider_wind_tunnel", {"provider_id": "env_st"})]),
    ]
    register_transport(session_id, httpx.MockTransport(lambda request: responses.pop(0)))
    try:
        result = run_agent_round(session_id, "跑风洞", _config())
    finally:
        ai_agent._TRANSPORTS.pop(session_id, None)
    assert result["status"] == "awaiting_input"
    assert "/system/datasource/#provider-secrets" in result["content"]


def test_saved_credential_resumes_the_same_session(studio, monkeypatch):
    """After saving the credential, replying “已保存” injects it into the child."""
    config, providers = studio
    from quantide.service import ai_provider_tools

    source = adapt_provider_source(textwrap.dedent(_PROVIDER), providers).replace(
        'env_requirements=("MY_API_KEY",),\n    capabilities=',
        'env_requirements=("MY_API_KEY",),\n    capabilities=',
    )
    # adapt_provider_source wraps capabilities and preserves env_requirements.
    assert 'env_requirements=("MY_API_KEY",)' in source
    session_id = _session()
    monkeypatch.setattr(
        ai_agent,
        "_execute",
        lambda name, arguments, cancel=None, **kw: ai_provider_tools.execute_tool(
            name, arguments, cancel=cancel
        ),
    )
    responses = [
        _tool_response([("write_provider_plugin", {"provider_id": "env_st", "code": source})]),
        _tool_response([("run_provider_wind_tunnel", {"provider_id": "env_st"})]),
    ]
    register_transport(session_id, httpx.MockTransport(lambda request: responses.pop(0)))
    try:
        first = run_agent_round(session_id, "接入数据源", _config())
    finally:
        ai_agent._TRANSPORTS.pop(session_id, None)
    assert first["status"] == "awaiting_input", first
    assert "MY_API_KEY" in first["content"]
    assert "MY_API_KEY" not in json.dumps(secrets.load_secrets())
    assert get_session(session_id)["status"] == "awaiting_input"

    secrets.save_secret("MY_API_KEY", "resume-secret-7777")
    # The next round is a fresh generation; awaiting_input must not lock it.
    follow_calls: list[dict[str, Any]] = []

    def send(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        follow_calls.append(body)
        return _text_response("已带上最新凭证完成风洞校验。")

    register_transport(session_id, httpx.MockTransport(send))
    try:
        second = run_agent_round(session_id, "已保存", _config())
    finally:
        ai_agent._TRANSPORTS.pop(session_id, None)
    assert second["status"] in {"completed", "failed", "awaiting_input"}
    assert follow_calls, "the resumed round must reach the model"
    assert "resume-secret-7777" not in json.dumps(follow_calls)

    # Running the tunnel after saving now injects the credential (not missing_env).
    summary = ai_provider_tools.run_provider_wind_tunnel({"provider_id": "env_st"})
    assert summary["code"] != "missing_env", summary
    assert summary["status"] == "PASS", summary.get("diagnostics")
    assert "resume-secret-7777" not in json.dumps(summary, ensure_ascii=False)
    assert (config / "provider_secrets.json").is_file()


def test_awaiting_input_session_is_not_treated_as_failed(studio):
    from quantide.web.pages.studio_status import status_text

    session_id = _session()
    append_message(session_id, "assistant", "缺少凭证")
    from quantide.service.ai_studio_store import update_session

    update_session(session_id, status="awaiting_input")
    session = get_session(session_id)
    assert session is not None
    assert status_text(session, []) == "待配置凭证"


def test_ai_tunnel_summary_surfaces_missing_env_without_plaintext(studio, monkeypatch):
    """Real tunnel path: missing fixture credential becomes missing_env + names."""
    from quantide.service import ai_provider_tools

    config, providers = studio
    from quantide.data.datasets.samples import read_sample
    from tests.support.provider_fixture import write_dataset_parquet

    write_dataset_parquet(providers, "st_status", read_sample("st_status"))
    source = adapt_provider_source(textwrap.dedent(_PROVIDER), providers)
    # Point at a credential that is guaranteed absent.
    source = source.replace(
        'env_requirements=("MY_API_KEY",)', 'env_requirements=("FIXTURE_ABSENT_KEY",)'
    )
    monkeypatch.delenv("FIXTURE_ABSENT_KEY", raising=False)
    written = ai_provider_tools.write_provider_plugin(
        {"provider_id": "env_st", "code": source}
    )
    assert written["smoke_check"]["passed"], written
    summary = ai_provider_tools.run_provider_wind_tunnel({"provider_id": "env_st"})
    assert summary["code"] == "missing_env", summary
    assert summary["missing_env"] == ["FIXTURE_ABSENT_KEY"]
    assert summary["ok"] is False
    assert "FIXTURE_ABSENT_KEY" in str(summary["message"])
