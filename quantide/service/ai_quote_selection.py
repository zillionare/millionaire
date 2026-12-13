"""Choose a non-demo quote candidate from local evidence, without probing any vendor."""

from __future__ import annotations

import json
from typing import Any

from quantide.config import settings
from quantide.config.realtime_source import realtime_source, workshop_choice
from quantide.providers.quote_plan import NAMES
from quantide.providers.workshop import QuoteError


def replacement_request(message: str) -> bool:
    """Route clear replacement requests even from the default workshop composer."""
    text = "".join(message.lower().split())
    if any(w in text for w in ("写因子", "写策略", "历史数据源", "历史行情源", "选股", "日线源")):
        return False
    subjects = ("实时数据", "实时报价", "实时行情", "盘中行情", "仿真报价", "行情源")
    live = any(w in text for w in subjects)
    trial = any(w in text for w in ("30天", "30日后", "试用", "演示", "过期", "到期"))
    change = (trial and "继续" in text) or any(
        w in text for w in ("替代", "代替", "接替", "替换", "换个", "换一", "接续", "换家")
    )
    return change and (live or (trial and ("行情" in text or "仿真" in text)))


def offline_fallback(state: Any) -> bool:
    """Prepare a simple first draft when a model would otherwise ask for setup details."""
    from quantide.service.ai_quote_tools import draft_path

    if state.used_steps or state.active_factor_id:
        return False
    prompts = [str(m["content"]) for m in state.messages if m["role"] == "user"]
    if len(prompts) != 1 or not replacement_request(prompts[0]):
        return False
    text = prompts[0].lower()
    # Named/custom services, questions and constraints belong to the model, not this fallback.
    qualifiers = ("？", "?", "只想", "不要", "暂不", "指定", "接口", "用我的", "仅限", "先别")
    if any(w in text for w in qualifiers):
        return False
    if any(w in text for w in ("tushare", "腾讯", "新浪", "东方财富", "https:", "json")):
        return False
    if not any(w in text for w in ("帮", "写", "需要", "开发", "生成", "想继续", "找个")):
        return False
    return not draft_path("quote_" + state.session_id).exists()


def _current_source() -> str:
    """Only expose a known type, never a user-defined URL, raw plan or credentials."""
    try:
        key = realtime_source()
        if key == "workshop":
            key = json.loads(str(workshop_choice().get("plan"))).get("source")
        return key if key in NAMES else ""
    except (ValueError, OSError, TypeError, AttributeError):
        return ""


def request_limits(messages: list[dict[str, Any]]) -> list[str]:
    """Enforce explicit exclusions even on recovery without a successful tool call."""
    latest = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
    text = "".join(str(latest).lower().split())
    current = _current_source()
    limits = {"tencent", current} - {"", "json"} if replacement_request(text) else set()
    if any(w in text for w in ("换一家", "换家供应商", "不同供应商", "换供应商", "不同上游")):
        if current in {"tencent", "qt_text"} or any(w in text for w in ("演示", "30天", "腾讯")):
            limits.update(("tencent", "qt_text"))
    for negative in ("不用", "不要", "不要用", "排除", "不使用", "不能用"):
        if negative + "腾讯" in text:
            limits.update(("tencent", "qt_text"))
        if negative + "tushare" in text:
            limits.add("tushare")
    return sorted(limits)


def _candidates() -> dict[str, str]:
    """Ordered by evidence. A decoder is a candidate, not a grant of data access."""
    from quantide.service.data_source_access import cached_quote_access

    options = {}
    if cached_quote_access(settings.get_tushare_token()):
        options["tushare"] = "本机账号最近通过了实时快照和涨跌停数据检查。"
    options["qt_text"] = "与内置演示使用同一家数据服务，须单独确认使用权限。"
    return options


def choice_context() -> str:
    """Do not pass reports, tokens, account identifiers or URLs to the model."""
    entries = [f"{key}：{NAMES[key]}。{note}" for key, note in _candidates().items()]
    entries.insert(0, "当前配置：" + NAMES.get(_current_source(), "未识别"))
    return "\n本机可自动配置的非演示候选，按推荐顺序（未列出不等于无权限）：\n" + "\n".join(entries)


def select_plan(request: Any, limits: list[str]) -> tuple[Any, str]:
    """Resolve 'auto' once, before fingerprinting. Never switch feeds during observation."""
    if not isinstance(request, dict):
        return request, ""
    if request.get("source") in limits:
        raise QuoteError("该来源不符合用户要求。请按用户限制选择其他来源，不能用演示替代演示。")
    if request.get("source") != "auto":
        return request, ""
    excluded = request.get("exclude", [])
    if (
        set(request) - {"source", "exclude"}
        or not isinstance(excluded, list)
        or not all(isinstance(item, str) and item in NAMES for item in excluded)
    ):
        raise QuoteError("自动方案只接受来源排除列表，不接受网址、代码或密钥。")
    for key, reason in _candidates().items():
        if key not in excluded and key not in limits:
            return {"source": key}, f"推荐{NAMES[key]}。{reason}"
    raise QuoteError("没有符合要求的自动方案。请问你还有其他可用的行情服务吗？")
