"""Cross-round context for the Web AI factor studio (source + last diagnosis).

A repair round usually starts long after the previous one finished, so the
model no longer sees the plugin source or the wind-tunnel verdict it produced.
These helpers rebuild that context from the persisted session so the next
round can continue from the last code and diagnosis instead of rewriting it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from quantide.config.settings import get_factor_dir
from quantide.service.ai_studio_store import (
    active_artifact,
    factor_history,
    get_session,
    latest_assistant_cards,
    list_messages,
)

if TYPE_CHECKING:
    from quantide.service.ai_workbench import WorkbenchProfile

_CONTEXT_CODE_LIMIT = 8_000
_MAX_DIAGNOSTICS = 5


class _ContextProfile(Protocol):
    """The slice of a workbench profile this module needs."""

    @property
    def kind(self) -> str: ...

    @property
    def directory_hint(self) -> str: ...


def profile_directory(profile: _ContextProfile | None) -> str:
    if profile is None or profile.kind == "factor":
        return str(get_factor_dir())
    if profile.kind == "quote_provider":
        from quantide.service.ai_quote_tools import draft_root

        return str(draft_root())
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
        suffix = "json" if profile and profile.kind == "quote_provider" else "py"
        path = Path(profile_directory(profile)) / f"{artifact_id}.{suffix}"
        if path.is_symlink() or not path.is_file():
            return ""
        source = path.read_text(encoding="utf-8")
        return source[:_CONTEXT_CODE_LIMIT]
    except (OSError, UnicodeDecodeError):
        return ""


def _latest_wind_diagnosis(
    session_id: str, factor_id: str, *, factor: bool
) -> dict[str, Any] | None:
    """Return the most recent wind-tunnel outcome recorded in the session."""
    try:
        if factor:
            _, wind = factor_history(list_messages(session_id), factor_id)
            cards = [wind] if wind else []
        else:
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
    return {
        "factor": "因子",
        "data_provider": "数据源",
        "quote_provider": "实时行情源",
        "strategy": "策略",
    }.get(profile.kind, "因子")


def _quote_context(source: str) -> str:
    """Do not promote remote titles or user destinations into system instructions."""
    try:
        plan = json.loads(source)
    except ValueError:
        return "当前方案不可读取。"
    if not isinstance(plan, dict):
        return "当前方案不可读取。"
    for key in ("endpoint", "evidence"):
        plan.pop(key, None)
    return json.dumps(plan, ensure_ascii=False)


def round_context(session: dict[str, Any] | None, *, profile: _ContextProfile | None = None) -> str:
    """Render the active plugin source and last wind-tunnel diagnosis."""
    if not session:
        return ""
    session_id = str(session["session_id"])
    factor_id = active_artifact({"artifact_kind": "factor", **session}, list_messages(session_id))
    factor = profile is None or profile.kind == "factor"
    if not factor_id:
        return ""
    diagnosis = _latest_wind_diagnosis(session_id, factor_id, factor=factor)
    source = _active_source(factor_id, profile)
    if not source and not diagnosis and not factor:
        return ""
    parts = ["", "上一轮上下文（继续修复时直接在此基础上改，不要从头重写）："]
    parts.append(f"- 当前{_artifact_label(profile)}：{factor_id}")
    if factor:
        from quantide.config.factor_plugin_budget import effective_factor_plugin_memory_mb

        parts.append(
            f"- 当前插件内存上限：{effective_factor_plugin_memory_mb()} MiB。"
            "历史诊断不代表当前预算。用户明确请求重试时可原样重新运行一次风洞。"
        )
    if profile and profile.kind == "quote_provider":
        from quantide.service.quote_observation import observation_context

        parts.extend([observation_context(factor_id), f"当前方案：{_quote_context(source)}"])
        source = ""
        if diagnosis and diagnosis.get("status") == "PASS":
            diagnosis = None
    parts.extend(_diagnosis_lines(diagnosis))
    if source:
        parts.append(f"- {factor_id}.py 当前源码：\n```python\n{source}\n```")
    return "\n".join(parts)


def _history(session_id: str) -> list[dict[str, str]]:
    messages = []
    for row in list_messages(session_id):
        if row.get("role") not in {"user", "assistant"}:
            continue
        content = str(row.get("content") or "").strip()
        if content:
            messages.append({"role": row["role"], "content": content})
    return messages[-12:]


def round_messages(
    session_id: str, user_text: str, profile: WorkbenchProfile | None = None
) -> list[dict[str, Any]]:
    from quantide.service.ai_workbench import profile_for

    profile = profile or profile_for((get_session(session_id) or {}).get("artifact_kind"))
    history = _history(session_id)
    if history and history[-1].get("role") == "user" and history[-1].get("content") == user_text:
        history = history[:-1]
    context = round_context(get_session(session_id), profile=profile)
    if profile.kind == "quote_provider":
        from quantide.service.ai_quote_selection import choice_context

        context += choice_context()
    system = (
        profile.prompt + f"\n当前 {profile.directory_hint}：{profile_directory(profile)}" + context
    )
    return [
        {"role": "system", "content": system},
        *history,
        {"role": "user", "content": user_text},
    ]
