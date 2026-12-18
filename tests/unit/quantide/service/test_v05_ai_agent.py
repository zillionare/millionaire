"""Bounded tool-calling repair loop for the Web AI factor studio."""

from __future__ import annotations

import json
import threading
from typing import Any

import httpx
import pytest

from quantide.service import ai_agent, ai_round_context
from quantide.service.ai_agent import register_transport, run_agent_round
from quantide.service.ai_assistant import AIAssistantConfig
from quantide.service.ai_studio_store import (
    append_message,
    create_session,
    ensure_ai_studio_tables,
    get_session,
    latest_assistant_cards,
    list_messages,
    update_session,
)


def _tool_response(calls: list[tuple[str, dict[str, Any]]], content: str = "") -> httpx.Response:
    tool_calls = [
        {
            "id": f"call_{index}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }
        for index, (name, arguments) in enumerate(calls, 1)
    ]
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": content,
                        "tool_calls": tool_calls,
                    }
                }
            ]
        },
    )


def _config(repair_rounds: int = 3) -> AIAssistantConfig:
    return AIAssistantConfig(
        provider_preset="custom",
        base_url="http://127.0.0.1:9/v1",
        model="mock-model",
        api_key="sk-agent-secret-1234",
        max_repair_rounds=repair_rounds,
        max_tool_steps=12,
    )


class _Recorder:
    def __init__(self) -> None:
        self.requests: list[list[dict[str, Any]]] = []
        self.writes: list[str] = []
        self.wind_calls = 0
        self.ic_calls = 0

    def execute(self, name: str, arguments: dict[str, Any], *, cancel=None) -> dict[str, Any]:
        if name == "write_factor_plugin":
            self.writes.append(str(arguments.get("code") or ""))
            return {
                "ok": True,
                "factor_id": arguments.get("factor_id"),
                "source_hash": f"hash{len(self.writes)}",
                "smoke_check": {"passed": True},
            }
        if name == "run_factor_wind_tunnel":
            self.wind_calls += 1
            if self.wind_calls == 1:
                return {
                    "ok": False,
                    "status": "FAIL",
                    "factor_id": arguments.get("factor_id"),
                    "first_difference": {
                        "date": "2024-01-03",
                        "asset": "000001.SZ",
                        "expected": 0.0,
                        "actual": 1.5,
                    },
                    "diagnostics": [
                        {
                            "code": "cross_section_isolation",
                            "message": "missing .over('asset')",
                            "first_difference": {"asset": "000001.SZ"},
                        }
                    ],
                    "orthogonality": {"max_abs_rank_corr": 0.3},
                }
            return {
                "ok": True,
                "status": "PASS",
                "factor_id": arguments.get("factor_id"),
                "first_difference": None,
                "diagnostics": [],
                "orthogonality": {
                    "max_abs_rank_corr": 0.25,
                    "nearest_peer_id": "bias_5",
                    "high_collinearity": False,
                },
            }
        if name == "run_factor_ic_study":
            self.ic_calls += 1
            return {
                "ok": True,
                "factor_id": arguments.get("factor_id"),
                "data_cutoff": "2024-12-31",
                "results": [
                    {
                        "holding_days": 5,
                        "rank_ic": {"mean": 0.031, "icir": 0.42, "n_days": 100},
                        "deciles": {"d1_minus_d10": -0.12},
                        "as_of_date": "2024-12-31",
                    }
                ],
            }
        return {"ok": True}


def test_agent_repairs_bad_factor_after_first_difference(db, monkeypatch) -> None:
    ensure_ai_studio_tables()
    session = create_session("修复闭环")
    recorder = _Recorder()
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        recorder.requests.append(json.loads(request.content)["messages"])
        if calls == 1:
            return _tool_response(
                [("write_factor_plugin", {"factor_id": "ai_momentum", "code": "bad"})]
            )
        if calls == 2:
            return _tool_response([("run_factor_wind_tunnel", {"factor_id": "ai_momentum"})])
        if calls == 3:
            return _tool_response(
                [
                    (
                        "write_factor_plugin",
                        {"factor_id": "ai_momentum", "code": "fixed .over('asset')"},
                    )
                ]
            )
        if calls == 4:
            return _tool_response([("run_factor_wind_tunnel", {"factor_id": "ai_momentum"})])
        return _tool_response([], "因子已通过风洞并完成检验。")

    monkeypatch.setattr(ai_agent, "execute_tool", recorder.execute)
    register_transport(session["session_id"], httpx.MockTransport(handler))
    try:
        result = run_agent_round(session["session_id"], "写一个动量因子", _config())
    finally:
        ai_agent._TRANSPORTS.pop(session["session_id"], None)

    assert result["status"] == "completed"
    assert recorder.writes == ["bad", "fixed .over('asset')"]
    assert recorder.wind_calls == 2
    assert recorder.ic_calls == 1
    assert calls == 5
    assert any(
        "first_difference" in json.dumps(message, ensure_ascii=False)
        for message in recorder.requests[2]
    )
    stages = {card["stage"] for card in latest_assistant_cards(session["session_id"])}
    assert {"understand", "generate", "wind_tunnel", "repair", "study"} <= stages
    stored = get_session(session["session_id"])
    assert stored is not None and stored["active_factor_id"] == "ai_momentum"


def test_agent_stops_after_max_repair_rounds(db, monkeypatch) -> None:
    ensure_ai_studio_tables()
    session = create_session("修复上限")
    recorder = _Recorder()

    def handler(request: httpx.Request) -> httpx.Response:
        messages = json.loads(request.content)["messages"]
        recorder.requests.append(messages)
        last = messages[-1] if messages else {}
        if last.get("role") == "tool" and last.get("name") == "run_factor_wind_tunnel":
            return _tool_response(
                [("write_factor_plugin", {"factor_id": "ai_momentum", "code": "still bad"})]
            )
        if last.get("role") == "tool" and last.get("name") == "write_factor_plugin":
            return _tool_response([("run_factor_wind_tunnel", {"factor_id": "ai_momentum"})])
        return _tool_response(
            [("write_factor_plugin", {"factor_id": "ai_momentum", "code": "bad"})]
        )

    def always_fail(name: str, arguments: dict[str, Any], *, cancel=None) -> dict[str, Any]:
        if name == "run_factor_wind_tunnel":
            recorder.wind_calls += 1
            return {
                "ok": False,
                "status": "FAIL",
                "factor_id": arguments.get("factor_id"),
                "first_difference": {"date": "2024-01-03", "asset": "000001.SZ"},
                "diagnostics": [],
            }
        if name == "write_factor_plugin":
            recorder.writes.append("bad")
            return {"ok": True, "factor_id": arguments.get("factor_id"), "source_hash": "x"}
        return {"ok": True}

    monkeypatch.setattr(ai_agent, "execute_tool", always_fail)
    register_transport(session["session_id"], httpx.MockTransport(handler))
    try:
        result = run_agent_round(session["session_id"], "写一个坏因子", _config(repair_rounds=3))
    finally:
        ai_agent._TRANSPORTS.pop(session["session_id"], None)

    assert result["status"] == "failed"
    assert recorder.wind_calls == 3
    assert "连续 3 轮未通过" in result["content"]
    stored = get_session(session["session_id"])
    assert stored is not None and stored["status"] == "failed"
    # A failed round must keep the factor it wrote so repair can continue.
    assert stored["active_factor_id"] == "ai_momentum"


def test_agent_cancel_stops_next_step(db, monkeypatch) -> None:
    ensure_ai_studio_tables()
    session = create_session("取消")
    event = threading.Event()

    def handler(_request: httpx.Request) -> httpx.Response:
        return _tool_response(
            [("write_factor_plugin", {"factor_id": "ai_momentum", "code": "draft"})]
        )

    def execute(name: str, arguments: dict[str, Any], *, cancel=None) -> dict[str, Any]:
        event.set()
        return {"ok": True, "factor_id": arguments.get("factor_id"), "source_hash": "x"}

    monkeypatch.setattr(ai_agent, "execute_tool", execute)
    register_transport(session["session_id"], httpx.MockTransport(handler))
    try:
        result = run_agent_round(session["session_id"], "写因子", _config(), cancel=event)
    finally:
        ai_agent._TRANSPORTS.pop(session["session_id"], None)

    assert result["status"] == "cancelled"
    stored = get_session(session["session_id"])
    assert stored is not None and stored["status"] == "cancelled"


def test_model_error_message_never_contains_api_key(db) -> None:
    ensure_ai_studio_tables()
    session = create_session("鉴权失败")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "bad sk-agent-secret-1234"}})

    register_transport(session["session_id"], httpx.MockTransport(handler))
    try:
        result = run_agent_round(session["session_id"], "写因子", _config())
    finally:
        ai_agent._TRANSPORTS.pop(session["session_id"], None)

    assert result["status"] == "failed"
    assert "sk-agent-secret-1234" not in result["content"]
    assert "sk-****1234" in result["content"]


def _run_slow_http_cancel(mode: str) -> None:
    import select
    import socket
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    started = threading.Event()
    closed = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            started.set()
            if mode == "body":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b'{"choices":')
                self.wfile.flush()
            while True:
                ready, _, _ = select.select([self.connection], [], [], 0.05)
                if ready:
                    try:
                        data = self.connection.recv(1, socket.MSG_PEEK)
                    except OSError:
                        data = b""
                    if data == b"":
                        closed.set()
                        return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    cancel = threading.Event()
    result: list[str] = []
    config = AIAssistantConfig(
        provider_preset="custom",
        base_url=f"http://127.0.0.1:{server.server_port}/v1",
        model="offline",
        timeout_seconds=6,
    )
    client = ai_agent.AIChatClient(config)

    def call() -> None:
        try:
            client.chat([{"role": "user", "content": "test"}], cancel=cancel)
        except ai_agent.AIClientError as exc:
            result.append(exc.code)

    worker = threading.Thread(target=call)
    worker.start()
    try:
        assert started.wait(3)
        began = time.monotonic()
        cancel.set()
        worker.join(2)
        elapsed = time.monotonic() - began
        assert result == ["cancelled"]
        assert not worker.is_alive()
        assert elapsed < 1.5
        assert closed.wait(1)
        assert not [item for item in threading.enumerate() if item.name == "ai-model-request"]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("mode", ["headers", "body"])
def test_real_slow_http_cancel_reclaims_request_thread(mode: str) -> None:
    _run_slow_http_cancel(mode)


def test_cancel_before_request_holder_is_ready_is_retried() -> None:
    import asyncio
    import queue
    import time

    results: queue.Queue[tuple[str, Any]] = queue.Queue()
    holder: dict[str, Any] = {}
    cancel = threading.Event()

    def run_request() -> None:
        time.sleep(0.2)
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        holder["loop"] = loop

        async def wait_forever() -> None:
            await asyncio.sleep(2)

        task = loop.create_task(wait_forever())
        holder["task"] = task
        try:
            loop.run_until_complete(task)
        except asyncio.CancelledError:
            results.put(("error", asyncio.CancelledError()))
        finally:
            loop.close()

    worker = threading.Thread(target=run_request, daemon=True)
    worker.start()
    cancel.set()
    started = time.monotonic()
    with pytest.raises(ai_agent.AIClientError) as exc:
        ai_agent._await_request(worker, results, holder, cancel)

    assert exc.value.code == "cancelled"
    assert time.monotonic() - started < 1.5
    assert not worker.is_alive()


def test_superseded_round_cannot_overwrite_new_completed_state(db, monkeypatch) -> None:
    import time

    ensure_ai_studio_tables()
    session = create_session("round identity")
    session_id = session["session_id"]
    started = threading.Event()
    release = threading.Event()
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _tool_response([("run_factor_wind_tunnel", {"factor_id": "owned_factor"})])
        return _tool_response([], "NEW COMPLETED")

    def execute(name: str, _arguments: dict[str, Any], *, cancel=None) -> dict[str, Any]:
        if name == "run_factor_wind_tunnel":
            return {"ok": True, "status": "PASS"}
        if name == "run_factor_ic_study":
            started.set()
            assert release.wait(5)
            return {"ok": True, "results": []}
        raise AssertionError(name)

    monkeypatch.setattr(ai_agent, "execute_tool", execute)
    register_transport(session_id, httpx.MockTransport(handler))
    try:
        ai_agent.start_agent_round(session_id, "old", _config())
        assert started.wait(3)
        ai_agent.start_agent_round(session_id, "new", _config())
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if (get_session(session_id) or {}).get("status") == "completed":
                break
            time.sleep(0.01)
        assert (get_session(session_id) or {}).get("status") == "completed"
        release.set()
        time.sleep(0.3)

        assert (get_session(session_id) or {}).get("status") == "completed"
        assert (get_session(session_id) or {}).get("active_factor_id") is None
        cards = latest_assistant_cards(session_id)
        assert cards and cards[-1].get("status") != "running"
    finally:
        release.set()
        ai_agent._TRANSPORTS.pop(session_id, None)


def test_superseded_round_cannot_persist_late_start(db, monkeypatch) -> None:
    ensure_ai_studio_tables()
    session_id = create_session("late start")["session_id"]
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    real_run = ai_agent.run_agent_round

    def delayed(session_id, user_text, *args, **kwargs):
        if user_text == "old":
            started.set()
            assert release.wait(5)
        try:
            return real_run(session_id, user_text, *args, **kwargs)
        finally:
            if user_text == "old":
                finished.set()

    def handler(_request: httpx.Request) -> httpx.Response:
        return _tool_response([], "NEW COMPLETED")

    monkeypatch.setattr(ai_agent, "execute_tool", lambda *args, **kwargs: {"ok": True})
    register_transport(session_id, httpx.MockTransport(handler))
    try:
        with monkeypatch.context() as patch:
            patch.setattr(ai_agent, "run_agent_round", delayed)
            ai_agent.start_agent_round(session_id, "old", _config())
            assert started.wait(3)
            ai_agent.start_agent_round(session_id, "new", _config())
            deadline = __import__("time").monotonic() + 3
            while __import__("time").monotonic() < deadline:
                if (get_session(session_id) or {}).get("status") == "completed":
                    break
                __import__("time").sleep(0.01)
            release.set()
            assert finished.wait(2)

        stored = get_session(session_id) or {}
        assert stored.get("status") == "completed"
        assert stored.get("active_factor_id") is None
        cards = latest_assistant_cards(session_id)
        assert cards
        assert {card.get("stage") for card in cards} == {"understand"}
    finally:
        release.set()
        ai_agent._TRANSPORTS.pop(session_id, None)


def test_cancel_without_active_round_preserves_completed_result(db) -> None:
    from quantide.service.ai_studio_store import update_session

    session_id = create_session("completed stop")["session_id"]
    update_session(session_id, status="completed")
    assert ai_agent.cancel_session(session_id) is False
    assert get_session(session_id)["status"] == "completed"


def test_cancel_commit_cannot_overwrite_new_generation(db, monkeypatch) -> None:
    from quantide.service.ai_studio_store import update_session

    session_id = create_session("cancel generation race")["session_id"]
    old_event, new_event = threading.Event(), threading.Event()
    old_generation, new_generation = object(), object()
    entered, release = threading.Event(), threading.Event()
    attempted, committed = threading.Event(), threading.Event()
    real_update = ai_agent.update_session
    with ai_agent._ACTIVE_LOCK:
        ai_agent._ACTIVE[session_id] = old_event
        ai_agent._GENERATION[session_id] = old_generation
    update_session(session_id, status="running")

    def delayed_update(target, **values):
        if (
            threading.current_thread().name == "owned-cancel"
            and values.get("status") == "cancelling"
        ):
            entered.set()
            assert release.wait(3)
        return real_update(target, **values)

    def complete_new():
        attempted.set()
        with ai_agent._ACTIVE_LOCK:
            ai_agent._ACTIVE[session_id] = new_event
            ai_agent._GENERATION[session_id] = new_generation
        ai_agent._finish(session_id, "completed", "NEW", [], token=new_generation)
        committed.set()

    monkeypatch.setattr(ai_agent, "update_session", delayed_update)
    old_thread = threading.Thread(
        target=ai_agent.cancel_session, args=(session_id,), name="owned-cancel"
    )
    new_thread = threading.Thread(target=complete_new, name="owned-new")
    try:
        old_thread.start()
        assert entered.wait(2)
        new_thread.start()
        assert attempted.wait(2)
        committed.wait(0.2)
        release.set()
        old_thread.join(2)
        new_thread.join(2)
        assert not old_thread.is_alive() and not new_thread.is_alive()
        assert committed.is_set()
        assert get_session(session_id)["status"] == "completed"
    finally:
        release.set()
        old_thread.join(2)
        if new_thread.ident is not None:
            new_thread.join(2)
        with ai_agent._ACTIVE_LOCK:
            ai_agent._ACTIVE.pop(session_id, None)
            ai_agent._GENERATION.pop(session_id, None)


def test_same_generation_late_finish_cannot_override_cancelled(db) -> None:
    from quantide.service.ai_studio_store import update_session

    session_id = create_session("late finish")["session_id"]
    generation = object()
    event = threading.Event()
    with ai_agent._ACTIVE_LOCK:
        ai_agent._ACTIVE[session_id] = event
        ai_agent._GENERATION[session_id] = generation
        ai_agent._RUNNING[session_id] = generation
    update_session(session_id, status="running")

    assert ai_agent.cancel_session(session_id) is True
    assert get_session(session_id)["status"] == "cancelling"

    result = ai_agent._finish(session_id, "completed", "迟到的成功", [], token=generation)
    assert result["status"] == "cancelled"
    stored = get_session(session_id)
    assert stored is not None and stored["status"] == "cancelled"
    assert latest_assistant_cards(session_id) == []
    with ai_agent._ACTIVE_LOCK:
        ai_agent._ACTIVE.pop(session_id, None)
        ai_agent._GENERATION.pop(session_id, None)
        ai_agent._RUNNING.pop(session_id, None)
        ai_agent._CANCELLED.pop(session_id, None)


def test_old_generation_late_finish_cannot_override_new_result(db) -> None:
    from quantide.service.ai_studio_store import update_session

    session_id = create_session("old generation")["session_id"]
    old_generation, new_generation = object(), object()
    with ai_agent._ACTIVE_LOCK:
        ai_agent._GENERATION[session_id] = old_generation
    update_session(session_id, status="running")
    with ai_agent._ACTIVE_LOCK:
        ai_agent._GENERATION[session_id] = new_generation

    result = ai_agent._finish(session_id, "completed", "旧结果", [], token=old_generation)
    assert result["status"] == "superseded"
    assert get_session(session_id)["status"] == "running"
    with ai_agent._ACTIVE_LOCK:
        ai_agent._GENERATION.pop(session_id, None)


def test_agent_falls_back_to_responses_endpoint(db) -> None:
    ensure_ai_studio_tables()
    session = create_session("协议回退")
    ai_agent._PROTOCOL_CACHE.clear()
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
                        "content": [{"type": "output_text", "text": "完成"}],
                    }
                ]
            },
        )

    register_transport(session["session_id"], httpx.MockTransport(handler))
    try:
        result = run_agent_round(session["session_id"], "写因子", _config())
    finally:
        ai_agent._TRANSPORTS.pop(session["session_id"], None)
        ai_agent._PROTOCOL_CACHE.clear()

    assert result["status"] == "completed"
    assert paths == ["/v1/chat/completions", "/v1/responses"]


def test_agent_runs_tools_through_responses_protocol(db, monkeypatch) -> None:
    from dataclasses import replace

    ensure_ai_studio_tables()
    session = create_session("Responses 工具")
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.url.path == "/v1/responses"
        body = json.loads(request.content)
        assert body["tools"][0]["type"] == "function"
        if calls == 1:
            return httpx.Response(
                200,
                json={
                    "output": [
                        {
                            "type": "function_call",
                            "call_id": "call_1",
                            "name": "write_factor_plugin",
                            "arguments": json.dumps({"factor_id": "ai_response", "code": "x"}),
                        }
                    ]
                },
            )
        assert any(item.get("type") == "function_call_output" for item in body["input"])
        return httpx.Response(
            200,
            json={
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "完成"}],
                    }
                ]
            },
        )

    def execute(name: str, arguments: dict[str, Any], *, cancel=None) -> dict[str, Any]:
        return {"ok": True, "factor_id": arguments.get("factor_id"), "source_hash": "x"}

    monkeypatch.setattr(ai_agent, "execute_tool", execute)
    register_transport(session["session_id"], httpx.MockTransport(handler))
    try:
        result = run_agent_round(
            session["session_id"],
            "写因子",
            replace(_config(), api_protocol="responses"),
        )
    finally:
        ai_agent._TRANSPORTS.pop(session["session_id"], None)

    assert result["status"] == "completed"
    assert calls == 2


def test_agent_blocks_gated_tools_after_failed_smoke_check(db, monkeypatch) -> None:
    ensure_ai_studio_tables()
    ai_agent._PROTOCOL_CACHE.clear()
    session = create_session("烟雾预检拦截")
    recorder = _Recorder()
    calls = 0

    def execute(name: str, arguments: dict[str, Any], *, cancel=None) -> dict[str, Any]:
        if name == "write_factor_plugin":
            return {
                "ok": True,
                "factor_id": arguments.get("factor_id"),
                "smoke_check": {"passed": False, "stage": "warmup", "message": "预热期非空"},
            }
        return recorder.execute(name, arguments, cancel=cancel)

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _tool_response([("write_factor_plugin", {"factor_id": "ai_bad", "code": "x"})])
        if calls == 2:
            return _tool_response([("run_factor_wind_tunnel", {"factor_id": "ai_bad"})])
        return _tool_response([], "已按 smoke_check 提示停止调用风洞。")

    monkeypatch.setattr(ai_agent, "execute_tool", execute)
    register_transport(session["session_id"], httpx.MockTransport(handler))
    try:
        result = run_agent_round(session["session_id"], "写一个因子", _config())
    finally:
        ai_agent._TRANSPORTS.pop(session["session_id"], None)

    assert recorder.wind_calls == 0
    assert result["status"] == "completed"
    tool_rows = [str(row.get("content")) for row in list_messages(session["session_id"])]
    assert any("smoke_check_failed" in row for row in tool_rows)


def test_agent_reports_invalid_wind_status_without_spending_repair_budget(db, monkeypatch) -> None:
    ensure_ai_studio_tables()
    ai_agent._PROTOCOL_CACHE.clear()
    session = create_session("风洞无效状态")
    calls = 0

    def execute(name: str, arguments: dict[str, Any], *, cancel=None) -> dict[str, Any]:
        if name == "write_factor_plugin":
            return {
                "ok": True,
                "factor_id": arguments.get("factor_id"),
                "smoke_check": {"passed": True},
            }
        return {"ok": False, "code": "worker_failed", "message": "plugin import failed"}

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _tool_response([("write_factor_plugin", {"factor_id": "ai_bad", "code": "x"})])
        if calls == 2:
            return _tool_response([("run_factor_wind_tunnel", {"factor_id": "ai_bad"})])
        return _tool_response([], "不应继续。")

    monkeypatch.setattr(ai_agent, "execute_tool", execute)
    register_transport(session["session_id"], httpx.MockTransport(handler))
    try:
        result = run_agent_round(session["session_id"], "写一个因子", _config())
    finally:
        ai_agent._TRANSPORTS.pop(session["session_id"], None)

    assert result["status"] == "failed"
    assert "不消耗自动修复轮次" in result["content"]
    assert "插件文件" not in result["content"] and "运行环境" not in result["content"]
    assert calls == 2
    stages = [card["stage"] for card in latest_assistant_cards(session["session_id"])]
    assert "repair" not in stages


def test_round_messages_inject_previous_source_and_wind_diagnosis(
    db, tmp_path, monkeypatch
) -> None:
    ensure_ai_studio_tables()
    session = create_session("跨轮次续修")
    session_id = str(session["session_id"])
    (tmp_path / "ai_ctx.py").write_text("FACTOR_PLUGIN = 'here'\n", encoding="utf-8")
    monkeypatch.setattr(ai_round_context, "get_factor_dir", lambda: str(tmp_path))
    update_session(session_id, active_factor_id="ai_ctx", status="failed")
    append_message(
        session_id,
        "assistant",
        "",
        step_cards=[
            {
                "stage": "wind_tunnel",
                "status": "failed",
                "status_text": "FAIL",
                "first_difference": {"date": "2024-01-03", "asset": "000001.SZ"},
                "diagnostics": [
                    {"code": "cross_section_isolation", "message": "missing over asset"}
                ],
            }
        ],
    )

    messages = ai_agent._round_messages(session_id, "继续修复")
    system = str(messages[0]["content"])

    assert "FACTOR_PLUGIN = 'here'" in system
    assert "ai_ctx.py 当前源码" in system
    assert "first_difference" in system
    assert "cross_section_isolation" in system


def test_agent_stops_on_execution_budget_without_rewriting_code(db, monkeypatch) -> None:
    """A memory/time budget failure must not burn repair rounds on correct code."""
    ensure_ai_studio_tables()
    session = create_session("预算不足")
    recorder = _Recorder()

    def handler(request: httpx.Request) -> httpx.Response:
        messages = json.loads(request.content)["messages"]
        recorder.requests.append(messages)
        last = messages[-1] if messages else {}
        if last.get("role") == "tool" and last.get("name") == "run_factor_wind_tunnel":
            return _tool_response(
                [("write_factor_plugin", {"factor_id": "ai_momentum", "code": "rewrite"})]
            )
        if last.get("role") == "tool" and last.get("name") == "write_factor_plugin":
            return _tool_response([("run_factor_wind_tunnel", {"factor_id": "ai_momentum"})])
        return _tool_response(
            [("write_factor_plugin", {"factor_id": "ai_momentum", "code": "correct"})]
        )

    def budget_limited(name: str, arguments: dict[str, Any], *, cancel=None) -> dict[str, Any]:
        if name == "run_factor_wind_tunnel":
            recorder.wind_calls += 1
            return {
                "ok": False,
                "status": "FAIL",
                "factor_id": arguments.get("factor_id"),
                "budget_limited": True,
                "diagnostics": [
                    {
                        "code": "plugin.contract",
                        "message": "执行预算不足（非因子代码缺陷）：插件计算超过内存预算",
                        "details": {"category": "resource_budget", "resource": "memory"},
                    }
                ],
            }
        if name == "write_factor_plugin":
            recorder.writes.append(str(arguments.get("code") or ""))
            return {"ok": True, "factor_id": arguments.get("factor_id"), "source_hash": "x"}
        return {"ok": True}

    monkeypatch.setattr(ai_agent, "execute_tool", budget_limited)
    register_transport(session["session_id"], httpx.MockTransport(handler))
    try:
        result = run_agent_round(session["session_id"], "写一个因子", _config(repair_rounds=3))
    finally:
        ai_agent._TRANSPORTS.pop(session["session_id"], None)

    assert result["status"] == "failed"
    assert recorder.wind_calls == 1
    assert recorder.writes == ["correct"]
    assert "预算" in result["content"]
    stages = {card["stage"] for card in latest_assistant_cards(session["session_id"])}
    assert "repair" not in stages


def test_wind_summary_marks_resource_budget_diagnostics() -> None:
    from quantide.service.ai_factor_tools import _wind_summary

    summary = _wind_summary(
        {
            "status": "FAIL",
            "report": {
                "checks": [
                    {
                        "check_id": "plugin.contract",
                        "status": "FAIL",
                        "message": "执行预算不足（非因子代码缺陷）：插件计算超过内存预算",
                        "details": {"category": "resource_budget", "resource": "memory"},
                    },
                    {
                        "check_id": "plugin.deterministic",
                        "status": "PASS",
                        "message": "",
                    },
                ]
            },
        },
        "accept_demo",
    )

    assert summary["budget_limited"] is True
    assert summary["diagnostics"] == [
        {
            "code": "plugin.contract",
            "message": "执行预算不足（非因子代码缺陷）：插件计算超过内存预算",
            "first_difference": None,
            "details": {"category": "resource_budget", "resource": "memory"},
        }
    ]


def test_wind_summary_keeps_repairing_when_a_real_fail_accompanies_a_budget_check() -> None:
    """A budget note must not hide a genuine future-invariance failure."""
    from quantide.service.ai_factor_tools import _wind_summary

    summary = _wind_summary(
        {
            "status": "FAIL",
            "report": {
                "checks": [
                    {
                        "check_id": "plugin.future_invariance",
                        "status": "FAIL",
                        "message": "look-ahead",
                        "first_difference": {"date": "2024-01-03", "asset": "000001.SZ"},
                        "details": {},
                    },
                    {
                        "check_id": "plugin.contract",
                        "status": "INCONCLUSIVE",
                        "message": "执行预算不足：插件计算超过内存预算",
                        "details": {"category": "resource_budget", "resource": "memory"},
                    },
                ]
            },
        },
        "ai_momentum",
    )

    assert summary["budget_limited"] is False
    assert summary["budget_checks"] == ["plugin.contract"]
    assert summary["failing_checks"] == ["plugin.future_invariance"]


def test_wind_followup_repairs_and_names_the_budget_blocked_check(db, monkeypatch) -> None:
    ensure_ai_studio_tables()
    from quantide.service import ai_agent as agent_module

    session = create_session("预算与真实缺陷并存")
    state = agent_module._RoundState(
        session_id=str(session["session_id"]),
        config=_config(repair_rounds=3),
        cancel=threading.Event(),
        messages=[],
        cards=[],
        used_steps=1,
    )
    state.active_factor_id = "ai_momentum"

    followup = agent_module._wind_followup(
        state,
        {
            "status": "FAIL",
            "budget_limited": False,
            "budget_checks": ["plugin.contract"],
            "failing_checks": ["plugin.future_invariance"],
            "first_difference": {"date": "2024-01-03", "asset": "000001.SZ"},
        },
        {"factor_id": "ai_momentum"},
    )

    assert followup is None
    assert state.repair_rounds == 1
    texts = [str(card.get("title") or "") for card in state.cards]
    assert any("plugin.contract" in text and "预算" in text for text in texts)
    stages = [card.get("stage") for card in state.cards]
    assert "repair" in stages


def test_shutdown_cancels_and_joins_an_in_flight_round(db, monkeypatch) -> None:
    ensure_ai_studio_tables()
    session_id = create_session("shutdown round")["session_id"]
    entered = threading.Event()

    def handler(_request: httpx.Request) -> httpx.Response:
        return _tool_response([("run_factor_wind_tunnel", {"factor_id": "ai_owned"})])

    def execute(name: str, _arguments: dict[str, Any], *, cancel=None) -> dict[str, Any]:
        if name == "run_factor_wind_tunnel":
            entered.set()
            assert cancel is not None and cancel.wait(5)
            raise ai_agent.AIToolError("cancelled", "任务已取消。")
        raise AssertionError(name)

    monkeypatch.setattr(ai_agent, "execute_tool", execute)
    register_transport(session_id, httpx.MockTransport(handler))
    try:
        ai_agent.start_agent_round(session_id, "写一个因子", _config())
        assert entered.wait(3)

        lingering = ai_agent.shutdown_agent_rounds(timeout=5)

        assert lingering == []
        assert (get_session(session_id) or {}).get("status") == "cancelled"
        with ai_agent._ACTIVE_LOCK:
            assert session_id not in ai_agent._ACTIVE
            assert session_id not in ai_agent._ROUND_THREADS
    finally:
        ai_agent._TRANSPORTS.pop(session_id, None)


def test_shutdown_rounds_is_bounded_when_a_tool_ignores_cancel(db, monkeypatch) -> None:
    import time as time_module

    ensure_ai_studio_tables()
    session_id = create_session("shutdown deadline")["session_id"]
    entered = threading.Event()
    release = threading.Event()

    def handler(_request: httpx.Request) -> httpx.Response:
        return _tool_response([("run_factor_wind_tunnel", {"factor_id": "ai_owned"})])

    def execute(name: str, _arguments: dict[str, Any], *, cancel=None) -> dict[str, Any]:
        if name == "run_factor_wind_tunnel":
            entered.set()
            release.wait(5)
            raise ai_agent.AIToolError("cancelled", "任务已取消。")
        raise AssertionError(name)

    monkeypatch.setattr(ai_agent, "execute_tool", execute)
    register_transport(session_id, httpx.MockTransport(handler))
    try:
        ai_agent.start_agent_round(session_id, "写一个因子", _config())
        assert entered.wait(3)

        started = time_module.monotonic()
        lingering = ai_agent.shutdown_agent_rounds(timeout=0.2)
        elapsed = time_module.monotonic() - started

        assert lingering == [session_id]
        assert elapsed < 2.0
        release.set()
        assert ai_agent.shutdown_agent_rounds(timeout=5) == []
    finally:
        release.set()
        ai_agent._TRANSPORTS.pop(session_id, None)


def test_shutdown_never_joins_a_round_thread_that_has_not_started(db) -> None:
    """A registered-but-unstarted thread is reported, not joined."""
    ensure_ai_studio_tables()
    session_id = create_session("unstarted round")["session_id"]
    event = threading.Event()
    thread = threading.Thread(target=lambda: None, name="never-started", daemon=True)
    with ai_agent._ACTIVE_LOCK:
        ai_agent._ACTIVE[session_id] = event
        ai_agent._ROUND_THREADS[session_id] = thread
    try:
        lingering = ai_agent.shutdown_agent_rounds(timeout=0.1)

        assert lingering == [session_id]
        assert event.is_set()
    finally:
        with ai_agent._ACTIVE_LOCK:
            ai_agent._ACTIVE.pop(session_id, None)
            ai_agent._ROUND_THREADS.pop(session_id, None)


def test_legacy_memory_retry_never_edits_code_or_calls_model(db, monkeypatch):
    session_id = create_session("缩量反转")["session_id"]
    append_message(
        session_id,
        "assistant",
        "预算不足",
        step_cards=[
            {
                "stage": "wind_tunnel",
                "factor_id": "vol_shrink",
                "budget_limited": True,
                "status_text": "FAIL",
            }
        ],
    )
    append_message(session_id, "assistant", "没有改动", step_cards=[{"stage": "understand"}])
    monkeypatch.setenv("QUANTIDE_FACTOR_PLUGIN_MEMORY_MB", "4100")
    system = ai_agent._round_messages(session_id, "检查")[0]["content"]
    assert "vol_shrink" in system and "4100 MiB" in system
    called = []

    def tool(name, args, cancel):
        assert args["factor_id"] == "vol_shrink"
        called.append(name)
        if name == "run_factor_wind_tunnel":
            return {"ok": True, "status": "PASS"}
        return {"ok": True, "results": [{"holding_days": 1}]}

    monkeypatch.setattr(ai_agent, "_execute", tool)
    monkeypatch.setattr(
        ai_agent.AIChatClient, "chat", lambda *a, **kw: pytest.fail("model request")
    )
    result = run_agent_round(session_id, "重新运行风洞", _config(), retry_wind=True)
    assert called == ["run_factor_wind_tunnel", "run_factor_ic_study"]
    assert (
        result["status"] == "completed"
        and get_session(session_id)["active_factor_id"] == "vol_shrink"
    )


@pytest.mark.parametrize("ic_ok", [True, False])
def test_workflow_deadline_after_full_wind_and_ic_preserves_evidence(db, monkeypatch, ic_ok):
    from types import SimpleNamespace

    session_id = create_session("完整耗时计算")["session_id"]
    now = [0.0]
    monkeypatch.setattr(ai_agent, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def tool(name, args, cancel):
        if name == "run_factor_wind_tunnel":
            now[0] = 298.0
            return {"ok": True, "status": "PASS"}
        now[0] = 318.0
        return {"ok": ic_ok, "results": [{"holding_days": 1}] if ic_ok else []}

    monkeypatch.setattr(ai_agent, "_execute", tool)
    response = _tool_response([("run_factor_wind_tunnel", {"factor_id": "existing_factor"})])
    register_transport(session_id, httpx.MockTransport(lambda req: response))
    try:
        result = run_agent_round(session_id, "重跑", _config())
    finally:
        ai_agent._TRANSPORTS.pop(session_id, None)
    assert result["status"] == ("completed" if ic_ok else "failed")
    assert ("IC 研究已完成" in result["content"]) is ic_ok
    assert get_session(session_id)["active_factor_id"] == "existing_factor"


def test_background_phase_follows_real_round_and_clears_on_completion(db, monkeypatch):
    key = create_session("工作阶段")["session_id"]
    phases = []

    def chat(self, messages, cancel):
        phases.append(ai_agent.session_phase(key))
        if len(phases) == 1:
            return {
                "tool_calls": [
                    {
                        "id": "wind",
                        "function": {
                            "name": "run_factor_wind_tunnel",
                            "arguments": {"factor_id": "existing_factor"},
                        },
                    }
                ]
            }
        return {"content": "完成"}

    def execute(name, args, cancel):
        phases.append(ai_agent.session_phase(key))
        if name == "run_factor_wind_tunnel":
            return {"status": "PASS", "ok": True}
        return {"ok": True, "results": [{"holding_days": 1}]}

    monkeypatch.setattr(ai_agent.AIChatClient, "chat", chat)
    monkeypatch.setattr(ai_agent, "_execute", execute)
    ai_agent.start_agent_round(key, "运行风洞", _config())
    thread = ai_agent._ROUND_THREADS.get(key)
    if thread:
        thread.join(timeout=5)
    assert not ai_agent.session_phase(key)
    assert phases == ["思考中", "风洞校验中", "计算 IC 中", "思考中"]
    assert get_session(key)["status"] == "completed"


def test_quote_provider_keeps_real_model_failure_message(db, monkeypatch) -> None:
    ensure_ai_studio_tables()
    session_id = create_session("quote failure", artifact_kind="quote_provider")["session_id"]

    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("All connection attempts failed")

    register_transport(session_id, httpx.MockTransport(handler))
    try:
        result = run_agent_round(session_id, "帮我找实时行情替代方案", _config())
    finally:
        ai_agent._TRANSPORTS.pop(session_id, None)
    assert result["status"] == "failed"
    assert "模型调用失败：" in result["content"]
    assert "模型端点不可达" in result["content"]
    assert "未生成并验证可写入" not in result["content"]
    assert "未生成并验证可写入" not in str(latest_assistant_cards(session_id))
    assert get_session(session_id)["status"] == "failed"


def test_chat_client_unreachable_hint_detects_nested_errno_65() -> None:
    from quantide.service.ai_chat_client import AIChatClient, AIClientError

    inner = OSError(65, "No route to host")
    wrapped = httpx.ConnectError("All connection attempts failed")
    wrapped.__cause__ = inner

    def handler(_request: httpx.Request) -> httpx.Response:
        raise wrapped

    client = AIChatClient(
        AIAssistantConfig(
            provider_preset="custom",
            base_url="http://192.168.1.20:11434/v1",
            model="local",
            api_protocol="chat_completions",
        ),
        transport=httpx.MockTransport(handler),
        schemas=[],
    )
    with pytest.raises(AIClientError) as exc:
        client.chat([{"role": "user", "content": "hi"}])
    assert exc.value.code == "unreachable"
    assert "模型端点不可达" in str(exc.value)
    assert "本地网络" in str(exc.value) and "MillionaireService" in str(exc.value)

    plain = AIChatClient(
        AIAssistantConfig(
            provider_preset="custom",
            base_url="http://192.168.1.20:11434/v1",
            model="local",
            api_protocol="chat_completions",
        ),
        transport=httpx.MockTransport(
            lambda _request: (_ for _ in ()).throw(
                httpx.ConnectError("All connection attempts failed")
            )
        ),
        schemas=[],
    )
    with pytest.raises(AIClientError) as exc2:
        plain.chat([{"role": "user", "content": "hi"}])
    assert exc2.value.code == "unreachable"
    assert "本地网络" in str(exc2.value)
    remote = AIChatClient(
        AIAssistantConfig(
            provider_preset="custom",
            base_url="https://api.example.com/v1",
            model="remote",
            api_protocol="chat_completions",
        ),
        transport=httpx.MockTransport(
            lambda _request: (_ for _ in ()).throw(
                httpx.ConnectError("All connection attempts failed")
            )
        ),
        schemas=[],
    )
    with pytest.raises(AIClientError) as exc3:
        remote.chat([{"role": "user", "content": "hi"}])
    assert "本地网络" not in str(exc3.value)
