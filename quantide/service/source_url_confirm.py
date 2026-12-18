"""Durable one-time user confirmation gate and diagnostics for user-supplied URLs."""

from __future__ import annotations

import hashlib
from typing import Any

from quantide.core.market_time import market_now
from quantide.data.sqlite import db
from quantide.service.source_url_safety import diagnose_url, extract_urls, format_diagnostic

TABLE = "ai_studio_url_confirmations"
STATUSES = {"pending", "approved", "rejected"}


def ensure_table() -> None:
    db[TABLE].create(
        {
            "confirmation_id": str,
            "session_id": str,
            "url": str,
            "status": str,
            "message": str,
            "diagnostic": str,
            "created_at": str,
            "updated_at": str,
        },
        pk="confirmation_id",
        if_not_exists=True,
    )


def _stamp() -> str:
    return market_now().isoformat(timespec="seconds")


def _key(session_id: str, url: str) -> str:
    return hashlib.sha256(f"{session_id}\0{url}".encode()).hexdigest()[:16]


def _rows(session_id: str) -> list[dict[str, Any]]:
    ensure_table()
    rows = db[TABLE].rows_where("session_id = ?", (str(session_id),), order_by="created_at, rowid")
    return [dict(row) for row in list(rows)]


def pending_confirmations(session_id: str) -> list[dict[str, Any]]:
    return [row for row in _rows(session_id) if row.get("status") == "pending"]


def approved_urls(session_id: str) -> tuple[str, ...]:
    return tuple(row["url"] for row in _rows(session_id) if row.get("status") == "approved")


def has_pending(session_id: str) -> bool:
    return bool(pending_confirmations(session_id))


def request_confirmation(session_id: str, message: str) -> list[dict[str, Any]]:
    """Create pending rows for every not-yet-approved URL in the message, never starting work."""
    urls = extract_urls(message)
    if not urls or not str(session_id or "").strip():
        return []
    ensure_table()
    approved = set(approved_urls(session_id))
    stamp = _stamp()
    created = []
    for url in urls:
        if url in approved:
            continue
        key = _key(session_id, url)
        value = {
            "confirmation_id": key,
            "session_id": str(session_id),
            "url": url,
            "status": "pending",
            "message": str(message),
            "diagnostic": "",
            "created_at": stamp,
            "updated_at": stamp,
        }
        existing = list(db[TABLE].rows_where("confirmation_id = ?", (key,), limit=1))
        if existing:
            db[TABLE].update(key, {**value, "created_at": existing[0].get("created_at") or stamp})
        else:
            db[TABLE].insert(value)
        created.append(value)
    return created


def approve_pending(session_id: str) -> tuple[str, tuple[str, ...]]:
    """Approve every pending URL once; return (pending message text, approved URLs)."""
    pending = pending_confirmations(session_id)
    if not pending:
        return "", approved_urls(session_id)
    stamp = _stamp()
    for row in pending:
        db[TABLE].update(row["confirmation_id"], {"status": "approved", "updated_at": stamp})
    text = str(pending[0].get("message") or "")
    return text, approved_urls(session_id)


def reject_pending(session_id: str) -> list[str]:
    pending = pending_confirmations(session_id)
    stamp = _stamp()
    for row in pending:
        db[TABLE].update(row["confirmation_id"], {"status": "rejected", "updated_at": stamp})
    return [row["url"] for row in pending]


def diagnose_pending(session_id: str, *, probe: Any = None) -> str:
    """Compute optional copyable risk diagnostics for pending URLs; never approves or fetches."""
    pending = pending_confirmations(session_id)
    if not pending:
        return ""
    blocks = []
    stamp = _stamp()
    for row in pending:
        if probe is None:
            result = diagnose_url(row["url"])
            text = format_diagnostic(result)
        else:
            text = probe(row["url"])
        db[TABLE].update(row["confirmation_id"], {"diagnostic": text, "updated_at": stamp})
        blocks.append(text)
    return "\n".join(blocks).strip()


def clear_session(session_id: str) -> None:
    ensure_table()
    db[TABLE].delete_where("session_id = ?", (str(session_id),))


__all__ = [
    "approved_urls",
    "approve_pending",
    "clear_session",
    "diagnose_pending",
    "ensure_table",
    "has_pending",
    "pending_confirmations",
    "reject_pending",
    "request_confirmation",
]
