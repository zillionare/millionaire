"""Cross-round context for the Web AI factor studio (source + last diagnosis).

A repair round usually starts long after the previous one finished, so the
model no longer sees the plugin source or the wind-tunnel verdict it produced.
These helpers rebuild that context from the persisted session so the next
round can continue from the last code and diagnosis instead of rewriting it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Protocol

from quantide.config.settings import get_factor_dir
from quantide.service.ai_studio_store import latest_assistant_cards, latest_factor_id

_CONTEXT_CODE_LIMIT = 8_000
_MAX_DIAGNOSTICS = 5


class _ContextProfile(Protocol):
    """The slice of a workbench profile this module needs."""

    @property
    def kind(self) -> str: ...

    @property
    def directory_hint(self) -> str: ...


def _directory(profile: _ContextProfile | None) -> str:
    if profile is None or profile.kind == "factor":
        return str(get_factor_dir())
    if profile.kind == "data_provider":
        from quantide.data.datasets.registry import provider_dir

        return str(provider_dir())
    from quantide.config.settings import get_strategy_dir

    return str(get_strategy_dir())


def _active_source(artifact_id: str, profile: _ContextProfile | None = None) -> str:
    """Return the current plugin source so a new round can keep repairing it."""
    if not artifact_id or not artifact_id.isidentifier():
        return ""
    try:
        path = Path(_directory(profile)) / f"{artifact_id}.py"
        if not path.is_file():
            return ""
        return path.read_text(encoding="utf-8")[:_CONTEXT_CODE_LIMIT]
    except (OSError, UnicodeDecodeError):
        return ""


def _latest_wind_diagnosis(session_id: str) -> dict[str, Any] | None:
    """Return the most recent wind-tunnel outcome recorded in the session."""
    try:
        cards = latest_assistant_cards(session_id)
    except Exception:  # pragma: no cover - store failure must not block a round
        return None
    for card in reversed(cards):
        if not isinstance(card, dict) or card.get("stage") != "wind_tunnel":
            continue
        if card.get("status") == "passed" or card.get("status_text") == "PASS":
            return {"status": "PASS"}
        return {
            "status": card.get("status_text") or "FAIL",
            "first_difference": card.get("first_difference"),
            "diagnostics": (card.get("diagnostics") or [])[:_MAX_DIAGNOSTICS],
        }
    return None


def _diagnosis_lines(diagnosis: dict[str, Any] | None) -> list[str]:
    if not diagnosis:
        return []
    if diagnosis.get("status") == "PASS":
        return ["- 最近一次风洞：PASS"]
    return [
        f"- 最近一次风洞状态：{diagnosis.get('status')}",
        "- first_difference："
        + json.dumps(diagnosis.get("first_difference"), ensure_ascii=False, default=str),
        "- diagnostics：" + json.dumps(diagnosis.get("diagnostics"), ensure_ascii=False),
    ]


def _artifact_label(profile: _ContextProfile | None) -> str:
    if profile is None:
        return "因子"
    return {"factor": "因子", "data_provider": "数据源", "strategy": "策略"}.get(
        profile.kind, "因子"
    )


def round_context(session: dict[str, Any] | None, *, profile: _ContextProfile | None = None) -> str:
    """Render the active plugin source and last wind-tunnel diagnosis."""
    if not session:
        return ""
    factor_id = str(session.get("active_factor_id") or "")
    diagnosis = _latest_wind_diagnosis(str(session["session_id"])) if factor_id else None
    source = _active_source(factor_id, profile) if factor_id else ""
    if not factor_id:
        # Failed rounds before the fix cleared active_factor_id; recover it from cards.
        factor_id = latest_factor_id(str(session["session_id"]))
        if factor_id:
            diagnosis = _latest_wind_diagnosis(str(session["session_id"]))
            source = _active_source(factor_id, profile)
    if not source and not diagnosis:
        return ""
    parts = ["", "上一轮上下文（继续修复时直接在此基础上改，不要从头重写）："]
    if factor_id:
        parts.append(f"- 当前{_artifact_label(profile)}：{factor_id}")
    parts.extend(_diagnosis_lines(diagnosis))
    if source:
        parts.append(f"- {factor_id}.py 当前源码：\n```python\n{source}\n```")
    return "\n".join(parts)
