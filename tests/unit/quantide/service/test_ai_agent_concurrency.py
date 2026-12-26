"""Concurrency, cancellation, and shutdown regression tests for ai_agent."""

from __future__ import annotations

import threading
from typing import Any

import pytest

from quantide.service import ai_agent
from quantide.service.ai_assistant import AIAssistantConfig
from quantide.service.ai_studio_store import (
    create_session,
    ensure_ai_studio_tables,
    get_session,
    list_messages,
    update_session,
)


def _config() -> AIAssistantConfig:
    return AIAssistantConfig(
        provider_preset="custom",
        base_url="http://127.0.0.1:9/v1",
        model="mock-model",
        api_key="sk-agent-secret-1234",
        max_repair_rounds=2,
        max_tool_steps=8,
    )


def _assistant_texts(session_id: str) -> list[str]:
    return [
        str(item.get("content") or "")
        for item in list_messages(session_id)
        if item.get("role") == "assistant"
    ]


def test_cancel_before_run_agent_round_entry_commits_cancelled(
    db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling after thread start but before _commit_if_current must not stick in cancelling."""
    ensure_ai_studio_tables()
    session_id = str(create_session("early cancel", active_factor_id="keep_factor")["session_id"])
    entered = threading.Event()
    release = threading.Event()
    real_run = ai_agent.run_agent_round

    def gated_run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        entered.set()
        assert release.wait(5)
        return real_run(*args, **kwargs)

    monkeypatch.setattr(ai_agent, "run_agent_round", gated_run)
    thread: threading.Thread | None = None
    try:
        with ai_agent._ACTIVE_LOCK:
            ai_agent.start_agent_round(session_id, "写因子", _config())
            thread = ai_agent._ROUND_THREADS.get(session_id)
        assert thread is not None
        assert entered.wait(3)

        assert ai_agent.cancel_session(session_id) is True
        assert (get_session(session_id) or {}).get("status") == "cancelling"

        release.set()
        thread.join(3)
        assert not thread.is_alive()

        stored = get_session(session_id) or {}
        assert ai_agent.is_session_running(session_id) is False
        assert stored.get("status") == "cancelled"
        assert stored.get("active_factor_id") == "keep_factor"
        with ai_agent._ACTIVE_LOCK:
            assert session_id not in ai_agent._ACTIVE
            assert session_id not in ai_agent._ROUND_THREADS
            assert thread not in ai_agent._LIVE_THREADS
    finally:
        release.set()
        if thread is not None and thread.ident is not None:
            thread.join(3)


def test_cancel_during_thread_construction_never_leaves_running(
    db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cancel_session interleaving with Thread construction must not leave status stuck."""
    ensure_ai_studio_tables()
    session_id = str(create_session("thread ctor cancel")["session_id"])
    real_thread_cls = threading.Thread
    created: list[threading.Thread] = []
    cancel_called = False

    def spy_thread(*args: Any, **kwargs: Any) -> threading.Thread:
        nonlocal cancel_called
        thread = real_thread_cls(*args, **kwargs)
        if str(kwargs.get("name") or "").startswith("ai-studio-"):
            if not cancel_called:
                cancel_called = True
                assert ai_agent.cancel_session(session_id) is False
            created.append(thread)
        return thread

    monkeypatch.setattr(ai_agent.threading, "Thread", spy_thread)
    monkeypatch.setattr(ai_agent.AIChatClient, "chat", lambda *_a, **_kw: {"content": "完成"})
    try:
        ai_agent.start_agent_round(session_id, "写因子", _config())
        assert len(created) == 1
        created[0].join(3)
        assert not created[0].is_alive()
        assert (get_session(session_id) or {}).get("status") == "completed"
        assert ai_agent.is_session_running(session_id) is False
    finally:
        for thread in created:
            if thread.ident is not None:
                thread.join(3)


def test_concurrent_start_agent_round_preserves_active_thread_for_shutdown(
    db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent start_agent_round calls must not lose the winning thread in _ROUND_THREADS."""
    ensure_ai_studio_tables()
    session_id = str(create_session("concurrent start")["session_id"])
    real_thread_cls = threading.Thread
    barrier = threading.Barrier(2, timeout=3)
    created: list[threading.Thread] = []
    created_lock = threading.Lock()
    errors: list[BaseException] = []

    def barrier_thread(*args: Any, **kwargs: Any) -> threading.Thread:
        is_studio = str(kwargs.get("name") or "").startswith("ai-studio-")
        if is_studio:
            barrier.wait()
        thread = real_thread_cls(*args, **kwargs)
        if is_studio:
            with created_lock:
                created.append(thread)
        return thread

    def blocking_chat(
        _self: Any, _messages: list[dict[str, Any]], cancel: threading.Event | None = None
    ) -> dict[str, Any]:
        if cancel is not None:
            cancel.wait(5)
        raise ai_agent.AIClientError("cancelled", "cancelled")

    def starter(text: str) -> None:
        try:
            ai_agent.start_agent_round(session_id, text, _config())
        except BaseException as exc:  # pragma: no cover - asserted empty below
            errors.append(exc)

    monkeypatch.setattr(ai_agent.threading, "Thread", barrier_thread)
    monkeypatch.setattr(ai_agent.AIChatClient, "chat", blocking_chat)
    c1 = real_thread_cls(target=starter, args=("轮次A",))
    c2 = real_thread_cls(target=starter, args=("轮次B",))
    try:
        c1.start()
        c2.start()
        c1.join(3)
        c2.join(3)
        assert errors == []
        assert len(created) == 2

        with ai_agent._ACTIVE_LOCK:
            active_thread = ai_agent._ROUND_THREADS.get(session_id)
        assert active_thread is not None
        loser = next(t for t in created if t is not active_thread)
        loser.join(3)
        assert not loser.is_alive()

        assert active_thread.is_alive()
        with ai_agent._ACTIVE_LOCK:
            assert ai_agent._ROUND_THREADS.get(session_id) is active_thread

        assert ai_agent.shutdown_agent_rounds(timeout=5) == []
        assert not active_thread.is_alive()
        assert (get_session(session_id) or {}).get("status") == "cancelled"
    finally:
        ai_agent.shutdown_agent_rounds(timeout=3)
        for thread in created:
            if thread.ident is not None:
                thread.join(3)


def test_cancelled_then_superseded_old_round_cannot_overwrite_new_result(
    db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An old round that was cancelled and then superseded must not overwrite the new result."""
    ensure_ai_studio_tables()
    session_id = str(create_session("cancel then supersede")["session_id"])
    entered_old = threading.Event()
    release_old = threading.Event()
    real_run = ai_agent.run_agent_round

    def gated_run(sid: str, user_text: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        if user_text == "旧任务":
            entered_old.set()
            assert release_old.wait(5)
        return real_run(sid, user_text, *args, **kwargs)

    monkeypatch.setattr(ai_agent, "run_agent_round", gated_run)
    monkeypatch.setattr(ai_agent.AIChatClient, "chat", lambda *_a, **_kw: {"content": "NEW RESULT"})
    old_thread: threading.Thread | None = None
    new_thread: threading.Thread | None = None
    try:
        with ai_agent._ACTIVE_LOCK:
            ai_agent.start_agent_round(session_id, "旧任务", _config())
            old_thread = ai_agent._ROUND_THREADS.get(session_id)
        assert old_thread is not None
        assert entered_old.wait(3)

        assert ai_agent.cancel_session(session_id) is True

        with ai_agent._ACTIVE_LOCK:
            ai_agent.start_agent_round(session_id, "新任务", _config())
            new_thread = ai_agent._ROUND_THREADS.get(session_id)
        assert new_thread is not None
        new_thread.join(3)
        assert not new_thread.is_alive()
        assert (get_session(session_id) or {}).get("status") == "completed"

        release_old.set()
        old_thread.join(3)
        assert not old_thread.is_alive()

        assert (get_session(session_id) or {}).get("status") == "completed"
        texts = _assistant_texts(session_id)
        assert texts and texts[-1] == "NEW RESULT"
    finally:
        release_old.set()
        for thread in (old_thread, new_thread):
            if thread is not None and thread.ident is not None:
                thread.join(3)


def test_shutdown_joins_superseded_thread_without_clobbering_completed_result(
    db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """shutdown_agent_rounds must wait for a lingering superseded thread and keep new status."""
    ensure_ai_studio_tables()
    session_id = str(create_session("superseded shutdown")["session_id"])
    entered_tool = threading.Event()
    release_tool = threading.Event()
    chat_calls = 0

    def fake_chat(
        _self: Any, _messages: list[dict[str, Any]], cancel: threading.Event | None = None
    ) -> dict[str, Any]:
        nonlocal chat_calls
        chat_calls += 1
        if chat_calls == 1:
            return {
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "function": {
                            "name": "run_factor_wind_tunnel",
                            "arguments": {"factor_id": "ai_old"},
                        },
                    }
                ],
            }
        return {"content": "NEW COMPLETED"}

    def slow_tool(name: str, _args: dict[str, Any], *, cancel: Any = None) -> dict[str, Any]:
        assert name == "run_factor_wind_tunnel"
        entered_tool.set()
        release_tool.wait(5)
        return {"ok": True, "status": "PASS"}

    monkeypatch.setattr(ai_agent.AIChatClient, "chat", fake_chat)
    monkeypatch.setattr(ai_agent, "execute_tool", slow_tool)
    old_thread: threading.Thread | None = None
    new_thread: threading.Thread | None = None
    try:
        with ai_agent._ACTIVE_LOCK:
            ai_agent.start_agent_round(session_id, "旧任务", _config())
            old_thread = ai_agent._ROUND_THREADS.get(session_id)
        assert old_thread is not None
        assert entered_tool.wait(3)

        with ai_agent._ACTIVE_LOCK:
            ai_agent.start_agent_round(session_id, "新任务", _config())
            new_thread = ai_agent._ROUND_THREADS.get(session_id)
        assert new_thread is not None
        new_thread.join(3)
        assert not new_thread.is_alive()
        assert old_thread.is_alive()
        assert (get_session(session_id) or {}).get("status") == "completed"

        assert ai_agent.shutdown_agent_rounds(timeout=0.1) == [session_id]
        assert (get_session(session_id) or {}).get("status") == "completed"

        release_tool.set()
        assert ai_agent.shutdown_agent_rounds(timeout=5) == []
        assert not old_thread.is_alive()
        assert (get_session(session_id) or {}).get("status") == "completed"
        texts = _assistant_texts(session_id)
        assert texts and texts[-1] == "NEW COMPLETED"
    finally:
        release_tool.set()
        for thread in (old_thread, new_thread):
            if thread is not None and thread.ident is not None:
                thread.join(3)


@pytest.mark.parametrize("terminal_status", ["awaiting_input", "awaiting_confirmation"])
def test_cancel_after_waiting_terminal_status_does_not_overwrite(
    db: Any, terminal_status: str
) -> None:
    """Late cancel_session before _release_round must not clobber awaiting_* terminal states."""
    ensure_ai_studio_tables()
    session_id = str(create_session(f"late cancel {terminal_status}")["session_id"])
    event = threading.Event()
    generation = object()
    with ai_agent._ACTIVE_LOCK:
        ai_agent._ACTIVE[session_id] = event
        ai_agent._GENERATION[session_id] = generation
        ai_agent._RUNNING[session_id] = generation
    update_session(session_id, status=terminal_status)
    try:
        assert ai_agent.cancel_session(session_id) is False
        assert (get_session(session_id) or {}).get("status") == terminal_status
    finally:
        with ai_agent._ACTIVE_LOCK:
            ai_agent._ACTIVE.pop(session_id, None)
            ai_agent._GENERATION.pop(session_id, None)
            ai_agent._RUNNING.pop(session_id, None)
            ai_agent._CANCELLED.pop(session_id, None)


def test_superseded_url_gate_cannot_overwrite_new_result(
    db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An old round reaching the URL confirmation gate must not overwrite a newer round."""
    ensure_ai_studio_tables()
    session_id = str(create_session("url gate race", artifact_kind="data_provider")["session_id"])
    entered_old = threading.Event()
    release_old = threading.Event()
    real_new_state = ai_agent._new_round_state

    def gated_state(sid: str, user_text: str, *args: Any, **kwargs: Any) -> Any:
        state = real_new_state(sid, user_text, *args, **kwargs)
        if "https://example.com/api" in user_text:
            entered_old.set()
            assert release_old.wait(5)
        return state

    monkeypatch.setattr(ai_agent, "_new_round_state", gated_state)
    monkeypatch.setattr(
        ai_agent.AIChatClient, "chat", lambda *_a, **_kw: {"content": "NEW PROVIDER RESULT"}
    )
    old_thread: threading.Thread | None = None
    new_thread: threading.Thread | None = None
    try:
        with ai_agent._ACTIVE_LOCK:
            ai_agent.start_agent_round(session_id, "请参考 https://example.com/api", _config())
            old_thread = ai_agent._ROUND_THREADS.get(session_id)
        assert old_thread is not None
        assert entered_old.wait(3)

        with ai_agent._ACTIVE_LOCK:
            ai_agent.start_agent_round(session_id, "直接总结", _config())
            new_thread = ai_agent._ROUND_THREADS.get(session_id)
        assert new_thread is not None
        new_thread.join(3)
        assert not new_thread.is_alive()
        assert (get_session(session_id) or {}).get("status") == "completed"

        release_old.set()
        old_thread.join(3)
        assert not old_thread.is_alive()
        assert (get_session(session_id) or {}).get("status") == "completed"
        texts = _assistant_texts(session_id)
        assert texts and texts[-1] == "NEW PROVIDER RESULT"
    finally:
        release_old.set()
        for thread in (old_thread, new_thread):
            if thread is not None and thread.ident is not None:
                thread.join(3)


def test_restart_closes_only_orphaned_rounds(tmp_path, monkeypatch):
    import sqlite3
    from types import SimpleNamespace

    from quantide.service import lifecycle

    conn = sqlite3.connect(tmp_path / "startup.sqlite")
    try:
        conn.execute("CREATE TABLE ai_studio_sessions(status TEXT)")
        states = ["running", "cancelling", "completed", "awaiting_confirmation", "awaiting_input"]
        conn.executemany("INSERT INTO ai_studio_sessions VALUES (?)", [(s,) for s in states])
        fake = SimpleNamespace(
            db=SimpleNamespace(conn=conn), table_names=lambda: ["ai_studio_sessions"]
        )
        monkeypatch.setattr(lifecycle, "db", fake)
        lifecycle.recover_interrupted_tasks()
        lifecycle.recover_interrupted_tasks()
        rows = conn.execute("SELECT status FROM ai_studio_sessions ORDER BY rowid")
        assert [r[0] for r in rows] == ["failed", "cancelled", *states[2:]]
    finally:
        conn.close()
