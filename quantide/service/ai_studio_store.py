"""SQLite persistence for AI factor studio sessions and messages."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any

from quantide.core.market_time import market_now
from quantide.data.sqlite import db

SESSION_TABLE = "ai_studio_sessions"
MESSAGE_TABLE = "ai_studio_messages"
SESSION_STATUSES = {
    "idle",
    "running",
    "cancelling",
    "cancelled",
    "failed",
    "completed",
    "awaiting_confirmation",
    "awaiting_input",
}
#: Workbench artifact families; a session keeps its kind for its whole life.
ARTIFACT_KINDS = {"factor", "data_provider", "quote_provider", "strategy"}
MESSAGE_ROLES = {"system", "user", "assistant", "tool"}


def _now() -> str:
    return market_now().isoformat(timespec="seconds")


def ensure_ai_studio_tables() -> None:
    """Create the two durable studio tables if they do not exist."""
    sessions = db[SESSION_TABLE]
    sessions.create(
        {
            "session_id": str,
            "title": str,
            "active_factor_id": str,
            "status": str,
            "artifact_kind": str,
            "created_at": str,
            "updated_at": str,
        },
        pk="session_id",
        if_not_exists=True,
    )
    messages = db[MESSAGE_TABLE]
    messages.create(
        {
            "message_id": str,
            "session_id": str,
            "role": str,
            "content": str,
            "step_cards_json": str,
            "run_id": str,
            "created_at": str,
        },
        pk="message_id",
        if_not_exists=True,
    )
    messages.create_index(["session_id", "created_at"], if_not_exists=True)


def create_session(
    title: str = "新的 AI 因子会话",
    *,
    active_factor_id: str = "",
    artifact_kind: str = "factor",
) -> dict[str, Any]:
    ensure_ai_studio_tables()
    if artifact_kind not in ARTIFACT_KINDS:
        raise ValueError(f"非法工作台类型: {artifact_kind}")
    stamp = _now()
    row = {
        "session_id": uuid.uuid4().hex[:16],
        "title": str(title or "新的 AI 因子会话").strip()[:80],
        "active_factor_id": str(active_factor_id or "").strip(),
        "status": "idle",
        "artifact_kind": artifact_kind,
        "created_at": stamp,
        "updated_at": stamp,
    }
    db[SESSION_TABLE].insert(row)
    return row


def list_sessions(*, limit: int = 30) -> list[dict[str, Any]]:
    ensure_ai_studio_tables()
    rows = db[SESSION_TABLE].rows_where(order_by="updated_at desc", limit=max(1, int(limit)))
    return [dict(row) for row in rows]


def get_session(session_id: str) -> dict[str, Any] | None:
    ensure_ai_studio_tables()
    rows = db[SESSION_TABLE].rows_where("session_id = ?", (str(session_id),), limit=1)
    return next(iter(rows), None)


def delete_session(session_id: str) -> None:
    """Remove the conversation atomically. Artifacts and their ledgers are independent."""
    ensure_ai_studio_tables()
    with db.db.conn as conn:
        conn.execute(f"DELETE FROM {MESSAGE_TABLE} WHERE session_id = ?", (session_id,))
        conn.execute(f"DELETE FROM {SESSION_TABLE} WHERE session_id = ?", (session_id,))


def quote_sessions() -> dict[str, str]:
    """Include sessions outside the visible sidebar when checking ownership of a plan."""
    ensure_ai_studio_tables()
    return {
        row["active_factor_id"] or "quote_" + row["session_id"]: row["session_id"]
        for row in db[SESSION_TABLE].rows_where("artifact_kind = ?", ("quote_provider",))
    }


def update_session(session_id: str, **fields: Any) -> dict[str, Any] | None:
    ensure_ai_studio_tables()
    # ``artifact_kind`` is deliberately not updatable: a session never changes
    # family mid-flight, so its template, tools and gates stay coherent.
    allowed = {"title", "active_factor_id", "status"}
    payload = {key: value for key, value in fields.items() if key in allowed}
    if "status" in payload and payload["status"] not in SESSION_STATUSES:
        raise ValueError(f"非法 AI 会话状态: {payload['status']}")
    payload["updated_at"] = _now()
    if get_session(session_id) is None:
        return None
    db[SESSION_TABLE].update(str(session_id), payload)
    return get_session(session_id)


def append_message(
    session_id: str,
    role: str,
    content: str,
    *,
    step_cards: list[dict[str, Any]] | None = None,
    run_id: str = "",
) -> dict[str, Any]:
    ensure_ai_studio_tables()
    if role not in MESSAGE_ROLES:
        raise ValueError(f"非法 AI 消息角色: {role}")
    row = {
        "message_id": uuid.uuid4().hex,
        "session_id": str(session_id),
        "role": role,
        "content": str(content or ""),
        "step_cards_json": json.dumps(step_cards or [], ensure_ascii=False),
        "run_id": str(run_id or ""),
        "created_at": _now(),
    }
    # A late action from a stale tab must not recreate a deleted conversation's messages.
    with db.db.conn as conn:
        changed = conn.execute(
            f"UPDATE {SESSION_TABLE} SET updated_at = ? WHERE session_id = ?",
            (row["created_at"], session_id),
        )
        if not changed.rowcount:
            raise KeyError(f"AI 会话不存在: {session_id}")
        columns = ", ".join(row)
        placeholders = ", ".join("?" for _ in row)
        conn.execute(
            f"INSERT INTO {MESSAGE_TABLE} ({columns}) VALUES ({placeholders})", tuple(row.values())
        )
    return row


def list_messages(session_id: str) -> list[dict[str, Any]]:
    ensure_ai_studio_tables()
    rows = db[MESSAGE_TABLE].rows_where(
        "session_id = ?", (str(session_id),), order_by="created_at, rowid"
    )
    messages = []
    for row in rows:
        item = dict(row)
        try:
            cards = json.loads(item.get("step_cards_json") or "[]")
        except ValueError:
            cards = []
        item["step_cards"] = cards if isinstance(cards, list) else []
        item.pop("step_cards_json", None)
        messages.append(item)
    return messages


def latest_assistant_cards(session_id: str) -> list[dict[str, Any]]:
    for message in reversed(list_messages(session_id)):
        if message.get("role") == "assistant" and message.get("step_cards"):
            return list(message["step_cards"])
    return []


def _artifact_cards(messages: list[dict[str, Any]], active: bool) -> Iterator[dict[str, Any]]:
    """Ignore progress-only snapshots from an unfinished or superseded round."""
    for row in reversed(messages):
        if row.get("role") != "assistant":
            continue
        cards = [c for c in row.get("step_cards") or [] if isinstance(c, dict)]
        if active or row.get("content") or any(c.get("stage") == "generate" for c in cards):
            yield from reversed(cards)


def factor_history(
    messages: list[dict[str, Any]], factor_id: str = ""
) -> tuple[str, dict[str, Any] | None]:
    """Read past text-only turns, but never attach a verdict across a rewrite or another factor."""
    for card in _artifact_cards(messages, bool(factor_id)):
        stage = card.get("stage")
        if stage not in {"generate", "wind_tunnel", "study"}:
            continue
        key = str(card.get("factor_id") or "")
        if key and factor_id and key != factor_id:
            return factor_id, None
        factor_id = factor_id or key
        if stage == "wind_tunnel":
            return factor_id, card
        if stage == "generate":
            return factor_id, None
    return factor_id, None


def active_artifact(session: dict[str, Any], messages: list[dict[str, Any]]) -> str:
    """Legacy wind reports named the class; tools and source files need the file stem."""
    active = str(session.get("active_factor_id") or "")
    kind = session.get("artifact_kind")
    if kind == "factor":
        return factor_history(messages, active)[0]
    if kind != "strategy" or active.islower():
        return active
    cards = _artifact_cards(messages, True)
    card = next((item for item in cards if item.get("stage") == "generate"), {})
    smoke = card.get("smoke_check") or {}
    stem = str(card.get("strategy_id") or "")
    if (not active or smoke.get("class_name") == active) and stem.isidentifier():
        return stem
    return active


def latest_factor_id(session_id: str) -> str:
    """Recover a legacy factor even after a text-only reply or search."""
    return factor_history(list_messages(session_id))[0]


def current_factor_id(session_id: str) -> str:
    """Keep the active factor linked when a round fails outside the tool loop."""
    session = get_session(session_id) or {}
    current = str(session.get("active_factor_id") or "")
    if not current and session.get("artifact_kind") == "factor":
        return latest_factor_id(session_id)
    return current


__all__ = [
    "current_factor_id",
    "ARTIFACT_KINDS",
    "MESSAGE_TABLE",
    "SESSION_TABLE",
    "append_message",
    "create_session",
    "delete_session",
    "ensure_ai_studio_tables",
    "factor_history",
    "get_session",
    "latest_assistant_cards",
    "latest_factor_id",
    "list_messages",
    "list_sessions",
    "quote_sessions",
    "update_session",
]
