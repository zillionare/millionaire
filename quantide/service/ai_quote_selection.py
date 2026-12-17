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


def replacement_pending(state: Any) -> bool:
    """Never substitute a packaged adapter when the model has not done the work."""
    text = str(state.cards[0].get("request", ""))
    if not replacement_request(text) or any(w in text for w in ("暂不", "先别", "只想了解")):
        return False
    return (
        not any(
            c.get("stage") == "mapping" and c.get("smoke_check", {}).get("passed")
            for c in state.cards
            if c.get("smoke_check")
        )
        or state.smoke_failed
    )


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
    limits = {"tencent", current} - {"", "json", "wire"} if replacement_request(text) else set()
    if any(w in text for w in ("换一家", "换家供应商", "不同供应商", "换供应商", "不同上游")):
        if current in {"tencent", "qt_text"} or any(w in text for w in ("演示", "30天", "腾讯")):
            limits.update(("tencent", "qt_text"))
    for negative in ("不用", "不要", "不要用", "排除", "不使用", "不能用"):
        if negative + "腾讯" in text:
            limits.update(("tencent", "qt_text"))
        if negative + "tushare" in text:
            limits.add("tushare")
    return sorted(limits)


def choice_context() -> str:
    """Supply local constraints, not predetermined answers or credentials."""
    from quantide.providers.quote_wire import ORIGINS
    from quantide.service.data_source_access import cached_quote_access

    evidence = (
        "近期检查通过"
        if cached_quote_access(settings.get_tushare_token())
        else ("未确认。用户未指定服务的替代任务中，跳过该付费候选及其文档，优先查阅公开参考工程")
    )
    current = NAMES.get(_current_source(), "未识别")
    return (
        f"\n当前配置：{current}。Tushare 快照及涨跌停权限：{evidence}。"
        f"受限 HTTPS 目标域名（不代表字段或授权）：{', '.join(ORIGINS)}。"
    )


def _require_tushare(evidence: dict[str, Any], limits: list[str]) -> None:
    from quantide.service.data_source_access import cached_quote_access

    if evidence["project"] != "tushare" or evidence["title"] != "实时日线":
        raise QuoteError("请先阅读官方 A 股实时日线说明。")
    if "tencent" in limits and not cached_quote_access(settings.get_tushare_token()):
        raise QuoteError("近期未确认该账号实时权限，请寻找其他方案。")


def select_plan(request: Any, args: dict[str, Any]) -> Any:
    """Bind an authored declaration to real evidence, never to model-supplied receipts."""
    from quantide.providers.quote_wire import ORIGINS, origin

    if not isinstance(request, dict):
        raise QuoteError("方案必须是数据声明。")
    source = request.get("source")
    limits = args.get("limits", [])
    if source in limits or source in ("auto", "qt_text", "tencent"):
        raise QuoteError("不提供预制替代方案。请查阅资料，按用户限制自行编写行情映射。")
    if source not in {"wire", "tushare"}:
        if source == "json" and "tencent" in limits:
            raise QuoteError("替代任务不能要求用户填服务器地址，请使用 wire。")
        return request
    from quantide.service.source_references import ReferenceDesk

    desk = args.get("desk")
    if not isinstance(desk, ReferenceDesk) or "evidence" in request:
        raise QuoteError("请在本轮自行查阅数据源资料，不能指定查阅记录。")
    evidence = desk.receipt(str(request.pop("document", "")))
    if source == "tushare":
        _require_tushare(evidence, limits)
        return {**request, "evidence": evidence}
    vendor = ORIGINS[origin(str(request.get("endpoint", "")))]
    desk.require_snapshot(evidence, vendor)
    if "qt_text" in limits and vendor == "腾讯财经":
        raise QuoteError("用户已排除此供应商，请选择其他服务。")
    return {**request, "evidence": evidence}


def quote_arguments(state: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    """Override the model's session identifier, restrictions and reference desk."""
    return dict(
        arguments,
        provider_id=state.active_factor_id or "quote_" + state.session_id,
        limits=request_limits(state.messages),
        desk=state.references,
        replay=state.replay,
        cancel_event=state.cancel,
    )
