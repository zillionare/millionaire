"""The workbench kernel is shared: profiles pick tools, templates and policies.

These tests exercise the session kernel itself — kind selection, the repair cap,
cancellation, evidence cards and the "no shell, no token" contract — with the
tool executors replaced, so they do not pay the subprocess cost of the real
wind tunnels (which ``test_ai_provider_tools``/``test_ai_strategy_tools`` cover).
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from quantide.service import ai_agent
from quantide.service.ai_agent import register_transport, run_agent_round
from quantide.service.ai_assistant import AIAssistantConfig
from quantide.service.ai_studio_store import (
    create_session,
    ensure_ai_studio_tables,
    get_session,
    latest_assistant_cards,
    list_messages,
)
from quantide.service.ai_workbench import PROFILES, profile_for


def _tool_response(calls: list[tuple[str, dict[str, Any]]]) -> httpx.Response:
    tool_calls = [
        {
            "id": f"call_{index}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }
        for index, (name, arguments) in enumerate(calls, 1)
    ]
    return httpx.Response(
        200, json={"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": tool_calls}}]}
    )


def _text_response(text: str) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": text}}]})


def _config(**overrides: Any) -> AIAssistantConfig:
    payload = {
        "provider_preset": "custom",
        "base_url": "http://127.0.0.1:9/v1",
        "model": "mock-model",
        "api_key": "sk-workbench-secret-4321",
        "max_repair_rounds": 3,
        "max_tool_steps": 12,
    }
    payload.update(overrides)
    return AIAssistantConfig(**payload)


def _session(kind: str) -> str:
    ensure_ai_studio_tables()
    return str(create_session("工坊会话", artifact_kind=kind)["session_id"])


class _Scripted:
    """A scripted tool executor recording every call for the assertions."""

    def __init__(self, script: list[dict[str, Any]]) -> None:
        self.script = script
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, name: str, arguments: dict[str, Any], cancel=None, **_kwargs) -> dict[str, Any]:
        self.calls.append((name, arguments))
        return self.script[min(len(self.calls) - 1, len(self.script) - 1)]


@pytest.fixture
def studio_db(tmp_path, monkeypatch):
    from quantide.config.paths import set_app_config_dir_override
    from quantide.data.sqlite import db

    previous = set_app_config_dir_override(tmp_path)
    db._initialized = False
    db.init(tmp_path / "app.db")
    ensure_ai_studio_tables()
    yield tmp_path
    set_app_config_dir_override(previous)


def test_every_profile_exposes_only_its_own_tool_set():
    names = {
        kind: {item["function"]["name"] for item in profile.schemas}
        for kind, profile in PROFILES.items()
    }
    assert names["factor"] == {
        "inspect_market_schema",
        "search_registered_factors",
        "write_factor_plugin",
        "run_factor_wind_tunnel",
        "run_factor_ic_study",
        "save_preset_and_run_ablation",
    }
    assert names["data_provider"] == {
        "read_user_source_url",
        "install_provider_dependencies",
        "write_provider_plugin",
        "run_provider_wind_tunnel",
        "register_provider",
        "enable_provider",
        "sync_provider_sample",
    }
    assert names["strategy"] == {
        "write_strategy_plugin",
        "run_strategy_wind_tunnel",
        "run_strategy_backtest",
    }


def test_no_profile_offers_a_shell_or_arbitrary_url_tool():
    for profile in PROFILES.values():
        for item in profile.schemas:
            name = item["function"]["name"]
            properties = item["function"]["parameters"].get("properties", {})
            assert "url" not in properties or name == "read_user_source_url"
            assert "path" not in properties
            assert "shell" not in name and "command" not in name


def test_profile_for_unknown_kind_is_refused():
    from quantide.service.ai_tool_support import AIToolError

    with pytest.raises(AIToolError):
        profile_for("portfolio")


def test_provider_prompt_only_names_variables_never_values(studio_db, monkeypatch):
    session_id = _session("data_provider")
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return _text_response("完成。")

    register_transport(session_id, httpx.MockTransport(handler))
    try:
        run_agent_round(session_id, "接入一个只提供 st_status 的数据源", _config())
    finally:
        ai_agent._TRANSPORTS.pop(session_id, None)

    system = seen["body"]["messages"][0]["content"]
    assert "数据源接入助手" in system
    assert "env_requirements" in system
    assert "read_user_source_url" in system and "install_provider_dependencies" in system
    assert "会话页面会先请用户确认" in system
    assert "sk-workbench-secret-4321" not in json.dumps(seen["body"])
    tool_names = {item["function"]["name"] for item in seen["body"]["tools"]}
    assert tool_names == set(PROFILES["data_provider"].handlers)


def test_strategy_session_uses_the_strategy_tool_set(studio_db, monkeypatch):
    session_id = _session("strategy")
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return _text_response("完成。")

    register_transport(session_id, httpx.MockTransport(handler))
    try:
        run_agent_round(session_id, "写一个 30 分钟动量策略", _config())
    finally:
        ai_agent._TRANSPORTS.pop(session_id, None)

    system = seen["body"]["messages"][0]["content"]
    assert "策略编写助手" in system
    assert "include_forming_bar=False" in system
    assert 'bars["close"]' in system and "self.positions.get(asset)" in system
    assert 'bars["close"].to_list()' in system and "S2.smoke.details" in system
    assert "position.shares" in system and "position.avail" in system
    assert "await self.buy(" in system and "await self.sell(" in system
    tool_names = {item["function"]["name"] for item in seen["body"]["tools"]}
    assert tool_names == set(PROFILES["strategy"].handlers)


def test_provider_repairs_at_most_three_rounds_then_stops(studio_db, monkeypatch):
    """The three-round cap is shared with the factor studio, not re-implemented."""
    session_id = _session("data_provider")
    executor = _Scripted(
        [
            {
                "ok": True,
                "provider_id": "ai_st",
                "source_hash": "hash1",
                "smoke_check": {"passed": True},
            },
            {"ok": False, "status": "FAIL", "provider_id": "ai_st", "first_difference": {"field": "volume"}},
        ]
    )
    monkeypatch.setattr(ai_agent, "_execute", executor)
    responses = [
        _tool_response([("write_provider_plugin", {"provider_id": "ai_st", "code": "X"})]),
        *[
            _tool_response([("run_provider_wind_tunnel", {"provider_id": "ai_st"})])
            for _ in range(6)
        ],
        _text_response("should not be reached"),
    ]
    transport = httpx.MockTransport(lambda request: responses.pop(0))
    register_transport(session_id, transport)
    try:
        result = run_agent_round(session_id, "接入数据源", _config(max_repair_rounds=3))
    finally:
        ai_agent._TRANSPORTS.pop(session_id, None)

    assert result["status"] == "failed"
    wind_calls = [name for name, _ in executor.calls if name == "run_provider_wind_tunnel"]
    assert len(wind_calls) == 3
    assert "3 轮" in result["content"]
    cards = latest_assistant_cards(session_id)
    repair_cards = [card for card in cards if card.get("stage") == "repair"]
    assert len(repair_cards) == 3


def test_provider_session_records_evidence_cards_with_the_fingerprint(studio_db, monkeypatch):
    session_id = _session("data_provider")
    executor = _Scripted(
        [
            {
                "ok": True,
                "provider_id": "ai_st",
                "source_hash": "hash1",
                "smoke_check": {"passed": True},
            },
            {
                "ok": True,
                "status": "PASS",
                "provider_id": "ai_st",
                "fingerprint": "fp-abc",
                "coverage": {"rows_compared": 120},
                "diagnostics": [],
            },
            {"ok": True, "registered": True, "provider_id": "ai_st", "status": "PASS"},
            {"ok": True, "provider_id": "ai_st", "rows_written": 42, "allowed": ["st_status|SH"]},
        ]
    )
    monkeypatch.setattr(ai_agent, "_execute", executor)
    responses = [
        _tool_response([("write_provider_plugin", {"provider_id": "ai_st", "code": "X"})]),
        _tool_response([("run_provider_wind_tunnel", {"provider_id": "ai_st"})]),
        _tool_response([("register_provider", {"provider_id": "ai_st"})]),
        _tool_response([("sync_provider_sample", {"provider_id": "ai_st"})]),
        _text_response("数据源已接入并通过风洞。"),
    ]
    transport = httpx.MockTransport(lambda request: responses.pop(0))
    register_transport(session_id, transport)
    try:
        result = run_agent_round(session_id, "接入数据源", _config())
    finally:
        ai_agent._TRANSPORTS.pop(session_id, None)

    assert result["status"] == "completed"
    stages = [card["stage"] for card in result["cards"]]
    assert stages == ["understand", "generate", "wind_tunnel", "register", "sync"]
    wind = next(card for card in result["cards"] if card["stage"] == "wind_tunnel")
    assert wind["fingerprint"] == "fp-abc"
    assert wind["status_text"] == "PASS"
    sync = next(card for card in result["cards"] if card["stage"] == "sync")
    assert sync["rows_written"] == 42


def test_failed_smoke_check_blocks_the_provider_followup_tools(studio_db, monkeypatch):
    session_id = _session("data_provider")
    executor = _Scripted(
        [
            {
                "ok": True,
                "provider_id": "ai_st",
                "source_hash": "hash1",
                "smoke_check": {"passed": False, "message": "provider_id 不一致"},
            },
            {"ok": True, "status": "PASS", "provider_id": "ai_st"},
        ]
    )
    monkeypatch.setattr(ai_agent, "_execute", executor)
    responses = [
        _tool_response([("write_provider_plugin", {"provider_id": "ai_st", "code": "X"})]),
        _tool_response([("run_provider_wind_tunnel", {"provider_id": "ai_st"})]),
        _text_response("已停止。"),
    ]
    transport = httpx.MockTransport(lambda request: responses.pop(0))
    register_transport(session_id, transport)
    try:
        run_agent_round(session_id, "接入数据源", _config())
    finally:
        ai_agent._TRANSPORTS.pop(session_id, None)

    # The gated wind tunnel was refused before it ever reached the executor.
    assert [name for name, _ in executor.calls] == ["write_provider_plugin"]
    tool_messages = [row for row in list_messages(session_id) if row.get("role") == "tool"]
    assert any("smoke_check_failed" in str(row.get("content") or "") for row in tool_messages)


def test_strategy_round_explains_missing_sample_without_rewriting(studio_db, monkeypatch):
    session_id = _session("strategy")
    message = "该区间的离线样本未完整覆盖 999999.SZ。"
    executor = _Scripted([
        {"status": "INCONCLUSIVE", "diagnostics": [{"code": "S2.smoke", "message": message}]}
    ])
    monkeypatch.setattr(ai_agent, "_execute", executor)
    response = _tool_response([("run_strategy_wind_tunnel", {"strategy_id": "ai_breakout"})])
    register_transport(session_id, httpx.MockTransport(lambda request: response))
    try:
        result = run_agent_round(session_id, "验证现有策略", _config())
    finally:
        ai_agent._TRANSPORTS.pop(session_id, None)
    assert message in result["content"]
    assert [name for name, _ in executor.calls] == ["run_strategy_wind_tunnel"]


def test_strategy_session_does_not_run_a_factor_followup(studio_db, monkeypatch):
    """A strategy PASS must not trigger the factor-only IC study."""
    session_id = _session("strategy")
    executor = _Scripted(
        [
            {
                "ok": True,
                "strategy_id": "ai_breakout",
                "source_hash": "hash1",
                "smoke_check": {"passed": True},
            },
            {
                "ok": True,
                "status": "PASS",
                "strategy_id": "AiBreakoutStrategy",
                "badge": "通过",
                "fingerprint": "fp-s",
                "paper_eligible": True,
                "checks": [],
            },
        ]
    )
    monkeypatch.setattr(ai_agent, "_execute", executor)
    responses = [
        _tool_response([("write_strategy_plugin", {"strategy_id": "ai_breakout", "code": "X"})]),
        _tool_response([("run_strategy_wind_tunnel", {"strategy_id": "ai_breakout"})]),
        _text_response("策略已通过风洞。"),
    ]
    transport = httpx.MockTransport(lambda request: responses.pop(0))
    register_transport(session_id, transport)
    try:
        result = run_agent_round(session_id, "写策略", _config())
    finally:
        ai_agent._TRANSPORTS.pop(session_id, None)

    assert result["status"] == "completed"
    assert [name for name, _ in executor.calls] == [
        "write_strategy_plugin",
        "run_strategy_wind_tunnel",
    ]


def test_cancel_stops_a_provider_round_before_the_next_tool(studio_db, monkeypatch):
    import threading

    session_id = _session("data_provider")
    cancel = threading.Event()

    def executor(name: str, arguments: dict[str, Any], cancel=None, **_kwargs) -> dict[str, Any]:
        return {"ok": True, "status": "FAIL", "provider_id": "ai_st", "first_difference": {}}

    monkeypatch.setattr(ai_agent, "_execute", executor)

    def handler(request: httpx.Request) -> httpx.Response:
        cancel.set()
        return _tool_response([("run_provider_wind_tunnel", {"provider_id": "ai_st"})])

    register_transport(session_id, httpx.MockTransport(handler))
    try:
        result = run_agent_round(session_id, "跑风洞", _config(), cancel=cancel)
    finally:
        ai_agent._TRANSPORTS.pop(session_id, None)

    assert result["status"] == "cancelled"
    assert get_session(session_id)["status"] == "cancelled"


def test_tencent_demo_request_is_not_a_history_plugin(studio_db, monkeypatch):
    from quantide.service.ai_studio_store import append_message
    from quantide.data.datasets.schema import SCHEMAS

    session_id = _session("data_provider")
    executor = _Scripted([{"ok": True}])
    monkeypatch.setattr(ai_agent, "_execute", executor)
    monkeypatch.setattr(
        ai_agent.AIChatClient, "chat", lambda *a, **kw: pytest.fail("model request")
    )
    for prompt in [
        "现在使用的腾讯数据源会在30天后关闭，请复制成为自己的数据源",
        "这是 millionaire 的限制，腾讯数据源只是试用，服务仍然有效",
        "请根据上一次风洞失败的 first_difference 和诊断，继续修复当前因子",
    ]:
        result = run_agent_round(session_id, prompt, _config())
        assert result["status"] == "completed"
        assert (
            "实时行情源会话" in result["content"] and "对照历史日线" in result["content"]
        )
    assert not executor.calls and not list((studio_db / "providers").glob("*.py"))
    append_message(session_id, "user", "改为接入本地历史日线 CSV")
    from quantide.service.ai_provider_context import realtime_request

    assert not realtime_request(list_messages(session_id))
    prompt = PROFILES["data_provider"].prompt
    assert "assets=()" in prompt and 'interval="30m"' in prompt and "600000.SH" in prompt
    for name, schema in SCHEMAS.items():
        assert name in prompt and all(field in prompt for field in schema.required_columns())


def test_provider_zero_evidence_stops_without_rewriting(studio_db, monkeypatch):
    session_id = _session("data_provider")
    executor = _Scripted([{"status": "INCONCLUSIVE", "coverage": {"rows_compared": 0}}])
    monkeypatch.setattr(ai_agent, "_execute", executor)
    response = _tool_response([("run_provider_wind_tunnel", {"provider_id": "local_daily"})])
    register_transport(session_id, httpx.MockTransport(lambda request: response))
    try:
        result = run_agent_round(session_id, "检查我的历史日线", _config())
    finally:
        ai_agent._TRANSPORTS.pop(session_id, None)
    assert len(executor.calls) == 1 and result["status"] == "failed"
    assert "没有可比的历史样本" in result["content"] and "因子" not in result["content"]


def test_provider_worker_failure_enters_repair_then_passes(studio_db, monkeypatch):
    """A crash/load error in the provider tunnel is diagnosable and repairable."""
    session_id = _session("data_provider")
    script = [
        {
            "ok": True,
            "provider_id": "ai_st",
            "source_hash": "hash1",
            "smoke_check": {"passed": True},
        },
        {
            "ok": False,
            "code": "worker_failed",
            "message": "worker exited without a result; stderr: native abort",
        },
        {
            "ok": True,
            "provider_id": "ai_st",
            "source_hash": "hash2",
            "smoke_check": {"passed": True},
        },
        {
            "ok": True,
            "status": "PASS",
            "provider_id": "ai_st",
            "fingerprint": "fp-ok",
            "diagnostics": [],
        },
    ]
    executor = _Scripted(script)
    monkeypatch.setattr(ai_agent, "_execute", executor)
    responses = [
        _tool_response([("write_provider_plugin", {"provider_id": "ai_st", "code": "edge"})]),
        _tool_response([("run_provider_wind_tunnel", {"provider_id": "ai_st"})]),
        _tool_response([("write_provider_plugin", {"provider_id": "ai_st", "code": "fixed"})]),
        _tool_response([("run_provider_wind_tunnel", {"provider_id": "ai_st"})]),
        _text_response("数据源已通过风洞。"),
    ]
    register_transport(session_id, httpx.MockTransport(lambda request: responses.pop(0)))
    try:
        result = run_agent_round(session_id, "接入数据源", _config(max_repair_rounds=3))
    finally:
        ai_agent._TRANSPORTS.pop(session_id, None)

    assert result["status"] == "completed"
    wind_names = [name for name, _ in executor.calls if name == "run_provider_wind_tunnel"]
    assert len(wind_names) == 2
    cards = latest_assistant_cards(session_id)
    repair = [card for card in cards if card.get("stage") == "repair"]
    assert len(repair) == 1
    assert "worker exited without a result" in repair[0]["message"]
    assert "native abort" in repair[0]["message"]
    tool_rows = [row for row in list_messages(session_id) if row.get("role") == "tool"]
    assert any("native abort" in str(row.get("content") or "") for row in tool_rows)


def test_provider_environment_blocker_stops_without_spending_repair(studio_db, monkeypatch):
    """A missing credential is not a code defect, so no repair round is consumed."""
    session_id = _session("data_provider")
    executor = _Scripted(
        [
            {
                "ok": True,
                "provider_id": "ai_st",
                "source_hash": "hash1",
                "smoke_check": {"passed": True},
            },
            {"ok": False, "code": "missing_env", "message": "缺少环境变量 MY_TOKEN"},
        ]
    )
    monkeypatch.setattr(ai_agent, "_execute", executor)
    responses = [
        _tool_response([("write_provider_plugin", {"provider_id": "ai_st", "code": "X"})]),
        _tool_response([("run_provider_wind_tunnel", {"provider_id": "ai_st"})]),
        _text_response("不应继续。"),
    ]
    register_transport(session_id, httpx.MockTransport(lambda request: responses.pop(0)))
    try:
        result = run_agent_round(session_id, "接入数据源", _config(max_repair_rounds=3))
    finally:
        ai_agent._TRANSPORTS.pop(session_id, None)

    assert result["status"] == "failed"
    assert "不消耗自动修复轮次" in result["content"]
    assert "插件文件" not in result["content"] and "worker" not in result["content"]
    assert [name for name, _ in executor.calls] == [
        "write_provider_plugin",
        "run_provider_wind_tunnel",
    ]
    cards = latest_assistant_cards(session_id)
    assert not any(card.get("stage") == "repair" for card in cards)


def test_provider_repeated_crashes_stop_at_repair_limit(studio_db, monkeypatch):
    session_id = _session("data_provider")
    executor = _Scripted(
        [
            {
                "ok": True,
                "provider_id": "ai_st",
                "source_hash": "hash1",
                "smoke_check": {"passed": True},
            },
            {
                "ok": False,
                "code": "worker_failed",
                "message": "worker exited without a result (signal SIGABRT (-6))",
            },
        ]
    )
    monkeypatch.setattr(ai_agent, "_execute", executor)
    responses = [
        _tool_response([("write_provider_plugin", {"provider_id": "ai_st", "code": "X"})]),
        *[
            _tool_response([("run_provider_wind_tunnel", {"provider_id": "ai_st"})])
            for _ in range(6)
        ],
        _text_response("should not be reached"),
    ]
    register_transport(session_id, httpx.MockTransport(lambda request: responses.pop(0)))
    try:
        result = run_agent_round(session_id, "接入数据源", _config(max_repair_rounds=3))
    finally:
        ai_agent._TRANSPORTS.pop(session_id, None)

    assert result["status"] == "failed"
    assert "连续 3 轮未通过" in result["content"]
    assert [name for name, _ in executor.calls].count("run_provider_wind_tunnel") == 3
    repair_cards = [
        card for card in latest_assistant_cards(session_id) if card.get("stage") == "repair"
    ]
    assert len(repair_cards) == 3
    assert all("SIGABRT" in str(card.get("message") or "") for card in repair_cards)


def test_provider_prompt_requires_sequential_requests_with_fallback():
    prompt = PROFILES["data_provider"].prompt
    assert "顺序请求" in prompt
    assert "轻度重试" in prompt
    assert "避免盲目并发" in prompt
    assert "其他可用接口" in prompt
    for vendor in ("AkShare", "akshare", "新浪", "Tencent", "AxData"):
        assert vendor not in prompt


def test_quote_prompt_prefers_exact_amount_field():
    prompt = PROFILES["quote_provider"].prompt
    assert "成交额" in prompt and "amount" in prompt
    assert "0.01 千元" in prompt
    assert "精确" in prompt
    for vendor in ("AkShare", "akshare", "新浪", "Tencent", "AxData"):
        assert vendor not in prompt


def test_append_repair_cards_tolerates_result_without_diagnostics():
    from quantide.service.ai_progress import append_repair_cards

    cards: list[dict[str, Any]] = []
    append_repair_cards(cards, {"ok": False, "code": "worker_failed", "message": ""}, 1)
    append_repair_cards(cards, {"ok": False}, 2)

    assert [card["stage"] for card in cards] == ["repair", "repair"]
    assert cards[0]["code"] == "worker_failed"
    assert "worker_failed" in cards[0]["message"]
    assert cards[1]["diagnostics"] == []
    assert cards[1]["message"]


def test_legacy_strategy_retries_resolve_original_stem(studio_db, monkeypatch):
    from quantide.service.ai_studio_store import append_message, update_session
    from quantide.service.ai_round_context import round_messages
    key = _session("strategy")
    stem = "weekly_dual_ma_strategy_v3"
    name = "WeeklyDualMaStrategyV3"
    monkeypatch.setattr("quantide.config.settings.get_strategy_dir",lambda:str(studio_db))
    (studio_db / f"{stem}.py").write_text("# original-version", encoding="utf-8")
    append_message(key,"assistant","failed",step_cards=[
        {"stage":"generate","strategy_id":stem,"smoke_check":{"class_name":name}},
        {"stage":"wind_tunnel","strategy_id":name,"status_text":"FAIL"}])
    update_session(key,status="failed",active_factor_id=name)
    system = round_messages(key,"继续")[0]["content"]
    assert "original-version" in system and stem in system
    assert PROFILES["strategy"].active_id({"strategy_id":name},{"strategy_id":stem}) == stem


def test_provider_minor_difference_summarizes_without_consuming_repair_rounds(
    studio_db, monkeypatch
):
    """minor_only FAIL lets the model summarize; a repeated tunnel is stopped."""
    session_id = _session("data_provider")
    summary = {
        "diff_count": 3,
        "rows_compared": 1000,
        "diff_ratio": 0.003,
        "fields": {"volume": {"count": 3, "max_abs_diff": 0.02, "max_rel_diff": 0.00002}},
        "samples": [
            {
                "date": "2024-05-06",
                "asset": "600519.SH",
                "field": "volume",
                "expected": 17349.69,
                "got": 17349.71,
            }
        ],
        "minor_only": True,
    }
    executor = _Scripted(
        [
            {
                "ok": True,
                "provider_id": "ai_st",
                "source_hash": "hash1",
                "smoke_check": {"passed": True},
            },
            {
                "ok": False,
                "status": "FAIL",
                "minor_only": True,
                "provider_id": "ai_st",
                "difference_summary": summary,
                "first_difference": {"field": "volume"},
                "diagnostics": [],
            },
        ]
    )
    monkeypatch.setattr(ai_agent, "_execute", executor)
    responses = [
        _tool_response([("write_provider_plugin", {"provider_id": "ai_st", "code": "X"})]),
        _tool_response([("run_provider_wind_tunnel", {"provider_id": "ai_st"})]),
        _text_response("仅有轻微跨源取整差异，建议在页面确认接受。"),
    ]
    register_transport(session_id, httpx.MockTransport(lambda request: responses.pop(0)))
    try:
        result = run_agent_round(session_id, "接入数据源", _config(max_repair_rounds=3))
    finally:
        ai_agent._TRANSPORTS.pop(session_id, None)

    assert result["status"] == "completed"
    assert "轻微" in result["content"]
    wind_calls = [name for name, _ in executor.calls if name == "run_provider_wind_tunnel"]
    assert len(wind_calls) == 1
    cards = latest_assistant_cards(session_id)
    assert not any(card.get("stage") == "repair" for card in cards)
    wind = next(card for card in cards if card.get("stage") == "wind_tunnel")
    assert wind["minor_only"] is True
    assert wind["difference_summary"]["diff_count"] == 3


def test_provider_minor_difference_repeat_call_stops_without_loop(studio_db, monkeypatch):
    session_id = _session("data_provider")
    script = [
        {
            "ok": True,
            "provider_id": "ai_st",
            "source_hash": "hash1",
            "smoke_check": {"passed": True},
        },
        {
            "ok": False,
            "status": "FAIL",
            "minor_only": True,
            "provider_id": "ai_st",
            "difference_summary": {"diff_count": 1, "rows_compared": 100, "minor_only": True},
        },
    ]
    executor = _Scripted(script)
    monkeypatch.setattr(ai_agent, "_execute", executor)
    responses = [
        _tool_response([("write_provider_plugin", {"provider_id": "ai_st", "code": "X"})]),
        _tool_response([("run_provider_wind_tunnel", {"provider_id": "ai_st"})]),
        _tool_response([("run_provider_wind_tunnel", {"provider_id": "ai_st"})]),
        _text_response("should not be reached"),
    ]
    register_transport(session_id, httpx.MockTransport(lambda request: responses.pop(0)))
    try:
        result = run_agent_round(session_id, "接入数据源", _config(max_repair_rounds=3))
    finally:
        ai_agent._TRANSPORTS.pop(session_id, None)
    assert result["status"] == "completed"
    assert "停止重复校验" in result["content"]
    assert [name for name, _ in executor.calls].count("run_provider_wind_tunnel") == 1
