"""Evidence cards for the AI workbench (factor, data-provider and strategy).

The cards are pure renderers over the step-card dicts the agent loop persists,
so they can be tested without a session or a model.  Keeping them out of the
page module also keeps that module inside the file-size budget.
"""

from __future__ import annotations

import json
import re
from typing import Any

from fasthtml.common import (
    A,
    Details,
    Div,
    Form,
    Input,
    P,
    Pre,
    Span,
    Summary,
    Table,
    Tbody,
    Td,
    Th,
    Thead,
    Tr,
)
from fasthtml.common import Button as ActionButton

from quantide.web.pages.factors_ui import high_minus_low


def number(value: Any, digits: int = 3) -> str:
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return "—"


def percent(value: Any, digits: int = 2) -> str:
    try:
        return f"{float(value) * 100:+.{digits}f}%"
    except (TypeError, ValueError):
        return "—"


def status_badge(item: dict[str, Any]) -> Span:
    status = str(item.get("status_text") or item.get("status") or "")
    smoke = item.get("smoke_check")
    if isinstance(smoke, dict) and smoke.get("passed") is False:
        status = "预检未通过"
    label = {
        "done": "已完成",
        "failed": "未通过",
        "FAIL": "未通过",
        "PASS": "通过",
        "passed": "通过",
        "INCONCLUSIVE": "证据不足",
        "running": "进行中",
        "waiting": "待配置凭证",
    }.get(status, status)
    return Span(label or "—", cls="rounded-full px-2 py-0.5 text-xs bg-gray-100 text-gray-600")


def difference_note(item: dict[str, Any]) -> Any:
    difference = item.get("first_difference")
    if not isinstance(difference, dict):
        return None
    return P(
        f"首次差异：{difference.get('date') or difference.get('time') or '—'} · "
        f"{difference.get('asset') or '—'} · 期望 {difference.get('expected')} / "
        f"实际 {difference.get('actual')}",
        cls="mt-1 text-xs text-red-700",
    )


def _summary_fields(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict):
        return {}
    return {str(name): dict(bucket) for name, bucket in raw.items() if isinstance(bucket, dict)}


def minor_difference_note(item: dict[str, Any]) -> Any:
    """Summarize minor-only provider diffs: count, ratio, max error, samples."""
    if item.get("minor_only") is not True:
        return None
    summary = item.get("difference_summary")
    if not isinstance(summary, dict):
        summary = {}
    diff_count = int(summary.get("diff_count") or 0)
    ratio = float(summary.get("diff_ratio") or 0.0)
    fields = _summary_fields(summary.get("fields"))
    max_rel = max(
        (
            float(bucket["max_rel_diff"])
            for bucket in fields.values()
            if bucket.get("max_rel_diff") is not None
        ),
        default=0.0,
    )
    samples = [s for s in summary.get("samples") or [] if isinstance(s, dict)][:3]
    sample_text = "；".join(
        f"{s.get('date') or '—'} {s.get('asset') or '—'} {s.get('field')} "
        f"期望 {s.get('expected')} / 实际 {s.get('got')}"
        for s in samples
    )
    return Div(
        P(
            f"轻微跨源取整差异：{diff_count} 行（占比 {ratio * 100:.2f}%），"
            f"最大相对误差 {max_rel * 100:.4f}%；非单位或公式错误。",
            cls="mt-1 text-xs text-amber-800",
            data_minor_difference="1",
        ),
        P(f"代表样例：{sample_text}", cls="mt-1 text-xs text-gray-600") if sample_text else None,
    )


def code_block(item: dict[str, Any], index: int = 0) -> Any:
    code = str(item.get("code") or "")
    if not code:
        return None
    factor_id = str(item.get("factor_id") or "unknown")
    return Details(
        Summary("查看生成代码", cls="cursor-pointer text-xs font-medium text-gray-600"),
        Pre(
            code,
            cls="mt-2 max-h-80 overflow-auto rounded-lg bg-gray-950 p-3 text-xs text-gray-100",
        ),
        id=f"code-{factor_id}-{index}",
        cls="mt-2",
    )


def ic_missing(item: dict[str, Any]) -> Any:
    """Say plainly that no IC numbers exist yet instead of only a red badge."""
    if item.get("results"):
        return None
    reason = str(item.get("message") or "").strip()
    text = "IC 与十分位研究尚未完成，暂无可展示的 IC 数值。"
    if reason:
        text = f"{text}原因：{reason}"
    return P(text, cls="mt-1 text-xs text-amber-800")


def ic_table(item: dict[str, Any]) -> Any:
    rows = item.get("results") or []
    if not rows:
        return None
    body = []
    for row in rows:
        rank = row.get("rank_ic") or {}
        deciles = row.get("deciles") or {}
        body.append(
            Tr(
                Td(str(row.get("holding_days") or "—")),
                Td(number(rank.get("mean"), 4)),
                Td(number(rank.get("icir"), 3)),
                Td(percent(high_minus_low(deciles))),
                Td(str(row.get("as_of_date") or "—")),
            )
        )
    return Table(
        Thead(Tr(Th("持有期"), Th("RankIC"), Th("ICIR"), Th("高低组收益差"), Th("截至"))),
        Tbody(*body),
        cls="mt-2 w-full text-left text-xs",
    )


def orthogonality(item: dict[str, Any]) -> Any:
    ortho = item.get("orthogonality") or {}
    if not ortho:
        return None
    if item.get("stage") == "wind_tunnel" and item.get("status_text") != "PASS":
        return P("风洞尚未通过，暂未计算相关性。", cls="mt-1 text-xs text-gray-600")
    peer = ortho.get("nearest_peer_id") or "—"
    corr = number(ortho.get("max_abs_rank_corr"), 3)
    warning = " · 高共线性" if ortho.get("high_collinearity") else ""
    return P(f"最高相关现有因子：{peer} · |ρ| {corr}{warning}", cls="mt-1 text-xs text-gray-600")


def baseline_preset_id(factor_id: str) -> str:
    from quantide.service.factor_presets import list_presets

    try:
        for preset in list_presets():
            if factor_id not in preset.features:
                return preset.preset_id
    except Exception:
        return ""
    return ""


def card_actions(item: dict[str, Any], session_id: str, factor_id: str) -> Any:
    if not factor_id or item.get("stage") != "wind_tunnel" or item.get("status") != "passed":
        return None
    if item.get("provider_id") or item.get("strategy_id"):
        # Provider/strategy cards link to their own surfaces, not the factor page.
        return None
    baseline_id = baseline_preset_id(factor_id)
    return Div(
        Form(
            ActionButton("开启每日自动跟踪", type="submit", cls="q-btn"),
            action=f"/factors/studio/sessions/{session_id}/actions/track",
            method="post",
            cls="inline",
        ),
        Form(
            Input(type="hidden", name="baseline_preset_id", value=baseline_id),
            ActionButton("加入因子组合做消融回测", type="submit", cls="q-btn ml-2"),
            action=f"/factors/studio/sessions/{session_id}/actions/preset",
            method="post",
            cls="inline",
        ),
        A(
            "查看因子详情页 →",
            href=f"/factors/{factor_id}",
            cls="ml-3 text-sm text-gray-600 underline hover:text-gray-900",
        ),
        cls="mt-3 flex flex-wrap items-center gap-2",
    )


#: Top-level status wording for the verified slot-attribution block.  Partial
#: and unavailable are shown as such and never rendered as a successful run.
_ATTRIBUTION_STATUS = {
    "available": "可用",
    "partial": "部分覆盖",
    "unavailable": "不可用",
    "decision_slot_only": "仅逐决策槽位",
    "unsupported_strategy": "策略未声明归因",
}


def _attribution_status(status: str, *, side: bool = False) -> str:
    if side and status == "available":
        # Per-side wording avoids the top-level "可用" when the run is partial.
        return "已核对"
    return _ATTRIBUTION_STATUS.get(status, status or "未知")


def _feature_list(items: Any) -> str:
    if not isinstance(items, (list, tuple)):
        return "无"
    names = [
        str(item.get("feature") or "")
        for item in items
        if isinstance(item, dict) and item.get("feature")
    ]
    return "、".join(names) if names else "无"


def _slot_list(decisions: Any) -> str:
    if not isinstance(decisions, (list, tuple)):
        return "无"
    slots = [
        str(item.get("slot") or "")
        for item in decisions
        if isinstance(item, dict) and item.get("slot")
    ]
    if not slots:
        return "无"
    if len(slots) == 1:
        return slots[0]
    return f"{slots[0]} ~ {slots[-1]}（{len(slots)} 槽）"


def _coverage_line(coverage: Any) -> str:
    data = coverage if isinstance(coverage, dict) else {}
    parts: list[str] = []
    if data.get("captured_slots") is not None:
        parts.append(f"{data['captured_slots']} 槽")
    if data.get("captured_records") is not None:
        parts.append(f"{data['captured_records']} 条")
    if data.get("truncated"):
        parts.append("已截断")
    if data.get("skipped_records"):
        parts.append(f"超限省略 {data['skipped_records']}")
    if data.get("failed_records"):
        parts.append(f"失败 {data['failed_records']}")
    return "覆盖：" + " · ".join(parts) if parts else ""


def _attribution_side(label: str, side: str, attribution: dict[str, Any]) -> Any:
    sides = attribution.get("sides")
    side_block = sides.get(side) if isinstance(sides, dict) else None
    status = str(side_block.get("status") or "") if isinstance(side_block, dict) else ""
    children: list[Any] = [
        P(f"{label}：{_attribution_status(status, side=True)}", cls="text-xs text-gray-700")
    ]
    if status != "unavailable":
        features = attribution.get("features")
        features = features if isinstance(features, dict) else {}
        children.append(
            P(
                f"因子：{_feature_list(features.get(side))}",
                cls="mt-1 text-xs text-gray-600",
            )
        )
        coverage = attribution.get("coverage")
        coverage = coverage if isinstance(coverage, dict) else {}
        coverage_line = _coverage_line(coverage.get(side))
        if coverage_line:
            children.append(P(coverage_line, cls="mt-1 text-xs text-gray-600"))
        decisions = attribution.get("decisions")
        decisions = decisions if isinstance(decisions, dict) else {}
        slots = _slot_list(decisions.get(side))
        children.append(P(f"槽位：{slots}", cls="mt-1 text-xs text-gray-600"))
    return Div(*children, id=f"attribution-{side}", cls="mt-2")


def attribution_section(attribution: Any) -> Any:
    """Read-only view of the strict report's verified slot attribution.

    The renderer consumes the existing ``attribution`` data contract (status,
    sides, features, coverage, decisions) that the strict CLI envelope already
    produces.  It never recomputes, imports a report file, or turns a partial /
    unavailable block into a success-looking result.
    """
    if not isinstance(attribution, dict) or not attribution.get("status"):
        return None
    # Only the slot contract (baseline/variant + sides + coverage) is rendered
    # here; the legacy date-based attribution block keeps the old SHAP line.
    if not isinstance(attribution.get("sides"), dict):
        return None
    status = str(attribution.get("status") or "")
    reason = str(attribution.get("reason") or "").strip()
    return Div(
        P("槽位归因（实际运行模型）", cls="mt-3 text-xs font-medium text-gray-800"),
        P(
            f"状态：{_attribution_status(status)}" + (f" · {reason}" if reason else ""),
            cls="mt-1 text-xs text-gray-600",
        ),
        _attribution_side("基线", "baseline", attribution),
        _attribution_side("变体", "variant", attribution),
        cls="mt-2 rounded-lg border border-gray-100 bg-white p-2",
    )


def ablation_result(item: dict[str, Any]) -> Any:
    ablation = item.get("ablation") or {}
    baseline = ablation.get("baseline") or {}
    variants = ablation.get("variants") or []
    if not baseline or not variants:
        return None
    variant = variants[0]
    baseline_metrics = baseline.get("metrics") or {}
    equity = variant.get("equity_curve") or []
    final_equity = equity[-1].get("total") if equity else None
    shap_names = [
        str(feature.get("feature") or feature.get("name") or "")
        for feature in variant.get("shap_top_features") or []
        if feature.get("feature") or feature.get("name")
    ]
    attribution = attribution_section(ablation.get("attribution"))
    children = [
        P("消融回测结果", cls="mt-3 text-xs font-medium text-gray-800"),
        P(
            f"基准年化：{percent(baseline_metrics.get('annual_return'))} · "
            f"变体年化：{percent(variant.get('annual_return'))} · "
            f"超额：{percent(variant.get('annual_excess'))}",
            cls="mt-1 text-xs text-gray-600",
        ),
        P(
            f"变体最大回撤：{percent(variant.get('max_drawdown'))} · "
            f"换手：{number(variant.get('turnover'))} · "
            f"交易：{number(variant.get('trade_count'), 0)} 笔 · "
            f"总费用：{number(variant.get('total_fees'), 2)}",
            cls="mt-1 text-xs text-gray-600",
        ),
        P(
            f"净值曲线：{len(equity)} 个交易日 · 期末净值：{number(final_equity, 2)}",
            cls="mt-1 text-xs text-gray-600",
        ),
    ]
    if attribution is not None:
        children.append(attribution)
    else:
        children.append(
            P(
                "SHAP：" + ("、".join(shap_names) if shap_names else "无可用归因"),
                cls="mt-1 text-xs text-gray-600",
            )
        )
    return Div(*children, cls="mt-2 rounded-lg bg-gray-50 p-3")


def preset_section(item: dict[str, Any]) -> Div:
    preset = item.get("preset") or {}
    children: list[Any] = []
    if preset:
        children.append(
            P(
                f"因子组合：{preset.get('preset_id')} · {len(preset.get('features') or [])} 个因子",
                cls="mt-1 text-xs text-gray-600",
            )
        )
    children.append(ablation_result(item))
    message = str(item.get("message") or "").strip()
    if message and not item.get("ablation"):
        children.append(P(message, cls="mt-1 text-xs text-red-600"))
    return Div(*children)


_UNIVERSE_WARNINGS = {
    "st_history_unavailable": "缺少历史 ST 状态，ST 排除结果可能不完整。",
    "st_history_incomplete": "部分日期或股票缺少 ST 状态，ST 排除结果可能不完整。",
    "st_status_conflict": "ST 状态来源存在冲突，请核对数据。",
    "calendar_unavailable": "缺少权威交易日历，上市天数过滤存在数据缺口。",
    "market_cap_unavailable_amount_20d_cap": "缺少市值数据，已改按 20 日成交额限制证券池。",
    "amount_unavailable_no_cap": "缺少成交额数据，证券池数量上限未能执行。",
}


def universe_config(config: dict[str, Any]) -> Any:
    labels = (
        ("exclude_st", "排除 ST"),
        ("exclude_suspended", "排除停牌"),
        ("exclude_limit_locked_on_close", "排除收盘涨跌停锁定"),
    )
    parts = [
        f"{label}：{'启用' if config[key] else '关闭'}" for key, label in labels if key in config
    ]
    if "min_listing_days" in config:
        parts.append(f"上市至少 {config['min_listing_days']} 个交易日")
    if "max_universe_size" in config:
        limit = config["max_universe_size"]
        parts.append(f"证券池上限：{limit} 只" if limit is not None else "证券池数量不限")
    return P(" · ".join(parts), cls="mt-1 text-xs text-gray-600")


def study_universe(item: dict[str, Any], index: int = 0) -> Any:
    universe = item.get("universe") or {}
    if not universe:
        return None
    basis_names = {"market_cap": "市值", "amount_20d": "20 日成交额", "none": "未截取"}
    bases = "、".join(basis_names.get(value, value) for value in universe.get("size_bases") or [])
    return Div(
        P("证券池与数据质量", cls="text-xs font-medium text-gray-800"),
        *(
            P(_UNIVERSE_WARNINGS.get(warning, str(warning)), cls="mt-1 text-xs text-amber-800")
            for warning in universe.get("warnings") or []
        ),
        P("本次研究未应用证券池过滤。", cls="mt-1 text-xs text-amber-800")
        if universe.get("applied") is False
        else None,
        Details(
            Summary("生效过滤条件", cls="mt-2 cursor-pointer text-xs text-gray-700"),
            universe_config(item.get("universe_filter") or universe.get("config") or {}),
            P(
                f"{universe.get('dates', 0)} 个信号日 · "
                f"{universe.get('effective_rows', 0)} 个合格股票日期样本 · "
                f"截取依据：{bases or '未知'}",
                cls="mt-1 text-xs text-gray-600",
            ),
            id=f"universe-details-{index}",
        ),
        cls="mt-3 rounded-lg bg-gray-50 p-3",
    )


#: Settings page anchor where the plugin memory ceiling is persisted.
FACTOR_BUDGET_HREF = "/system/factor-budget/#factor-plugin-memory"


def _budget_link() -> Any:
    """Return the one link that points at the persisted memory ceiling."""
    return A(
        "调整因子插件内存上限 →",
        href=FACTOR_BUDGET_HREF,
        cls="ml-1 underline hover:text-gray-900",
    )


def _memory_budget_limited(item: dict[str, Any]) -> bool:
    """Return whether this card stopped on the child memory ceiling, not the formula."""
    resource = str(item.get("resource") or "")
    if resource.startswith("memory") and str(item.get("code") or "") == "resource_budget":
        return True
    for diagnostic in item.get("diagnostics") or []:
        details = diagnostic.get("details") if isinstance(diagnostic, dict) else None
        if not isinstance(details, dict) or details.get("category") != "resource_budget":
            continue
        if str(details.get("resource") or "").startswith("memory"):
            return True
    return False


def budget_note(item: dict[str, Any]) -> Any:
    """Link a memory-budget shortfall to the setting that causes it.

    A budget shortfall says nothing about the formula, so the note must not read
    like a defect finding.  It points at the persisted ceiling instead of asking
    the author to change correct code.
    """
    if not _memory_budget_limited(item):
        return None
    return P(
        "本次未完成是插件内存预算不足，不是公式错误。",
        _budget_link(),
        cls="mt-1 text-xs text-amber-800",
    )


def _diagnostic_details(message: str, index: int) -> Any:
    lines = re.split(r"[ \t]*;;[ \t]*|\r?\n", message)
    return Details(
        Summary("查看技术详情", cls="cursor-pointer text-xs text-gray-600"),
        Pre(
            "\n".join(lines),
            cls="mt-2 max-h-60 overflow-auto rounded bg-gray-50 p-3 text-xs",
            style="white-space:pre-wrap;overflow-wrap:anywhere",
        ),
        id=f"smoke-details-{index}",
        cls="mt-2 min-w-0",
    )


def _smoke_summary(stage: str, message: str) -> str:
    if stage == "memory":
        return "插件内存预算不足，未完成预检。请调整内存上限后重试。"
    if "DatasetRequest_fields=" in message or "SCHEMAS[" in message:
        return "插件加载时抛出了接口诊断信息，未完成预检。请移除调试代码后重试。"
    if stage == "ImportError":
        return "插件未能正常加载，请检查导入和初始化代码。"
    return "请检查插件声明与代码。"


def smoke_check_note(item: dict[str, Any], index: int = 0) -> Any:
    """Surface a failed write-time smoke check next to the generated code."""
    smoke = item.get("smoke_check")
    if not isinstance(smoke, dict) or smoke.get("passed") is not False:
        return None
    stage = str(smoke.get("stage") or "")
    message = str(smoke.get("message") or "")
    text = _smoke_summary(stage, message)
    long = len(message) > 150 or "\n" in message or ";;" in message
    return Div(
        P(f"烟雾预检未通过 · {stage}" if stage else "烟雾预检未通过", cls="text-sm font-medium"),
        P(
            text if long or stage == "memory" or not message else message,
            _budget_link() if stage == "memory" else None,
            cls="text-sm text-gray-600 break-words",
        ),
        _diagnostic_details(message, index) if long or stage == "memory" and message else None,
        cls="mt-2 space-y-1 min-w-0",
    )


def detail_rows(item: dict[str, Any]) -> Any:
    """Render the structured fields of a non-factor evidence card.

    Provider and strategy cards carry their own keys (fingerprint, rows written,
    backtest badge).  Showing them as a compact key/value list keeps the shared
    page skeleton honest about what the tool actually returned.
    """
    rows = []
    for key, label in _DETAIL_LABELS:
        value = item.get(key)
        if value in (None, "", [], {}):
            continue
        rendered = (
            json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value
        )
        rows.append(P(f"{label}：{rendered}", cls="mt-1 text-xs text-gray-600"))
    return Div(*rows) if rows else None


#: Fields worth surfacing on a provider/strategy evidence card.
_DETAIL_LABELS = (
    ("provider_id", "数据源"),
    ("strategy_id", "策略"),
    ("fingerprint", "指纹"),
    ("status_text", "状态"),
    ("badge", "徽章"),
    ("rows_written", "写入行数"),
    ("allowed", "写入范围"),
    ("registered", "已注册"),
    ("paper_eligible", "可进仿真"),
    ("message", "说明"),
)


def request_content(text: str) -> Any:
    """Keep a sent report readable in both the user bubble and the task card."""
    summary, _, details = text.partition("\n")
    if not details or len(text) < 160 or len(summary) > 120:
        return text
    return Details(
        Summary(summary, cls="cursor-pointer"),
        Div(details, cls="mt-2 whitespace-pre-wrap break-words text-xs"),
    )


def error_note(item: dict[str, Any]) -> Any:
    """Show a tunnel error summary when no structured diagnostics were produced."""
    if item.get("diagnostics") or not item.get("message"):
        return None
    return P(str(item["message"]), cls="mt-1 text-xs text-red-700")


_SECRETS_SETTINGS_URL = "/system/datasource/#provider-secrets"


def _missing_env_url(item: dict[str, Any]) -> str:
    url = str(item.get("settings_url") or "").strip()
    if url:
        return url
    return _SECRETS_SETTINGS_URL if item.get("code") == "missing_env" else ""


def missing_env_note(item: dict[str, Any]) -> Any:
    """Direct the trader to the prefilled credential settings page."""
    settings_url = _missing_env_url(item)
    if not settings_url:
        return None
    names = [str(name) for name in item.get("missing_env") or [] if str(name).strip()]
    listed = "、".join(names) or "所需凭证"
    message = f"缺少数据源凭证：{listed}。请前往设置页填写，保存后回到本会话回复“已保存”。"
    return Div(
        P(message, cls="mt-2 text-xs text-amber-800"),
        A(
            "前往配置凭证 →",
            href=settings_url,
            cls="q-btn q-btn--sm q-btn--ghost mt-2",
            data_missing_env_link="1",
        ),
        cls="mt-2",
    )


def card(item: dict[str, Any], session_id: str, factor_id: str, index: int = 0) -> Any:
    stage = str(item.get("stage") or "")
    title = str(item.get("title") or stage)
    children: list[Any] = [
        Div(
            Span(title, cls="font-medium text-gray-900"),
            Span(status_badge(item), cls="ml-2"),
            cls="flex items-center",
        )
    ]
    if stage == "understand":
        request = request_content(str(item.get("request") or ""))
        children.append(Div(request, cls="mt-1 text-sm text-gray-600"))
    if stage == "reference":
        children.append(P(item.get("message", ""), cls="mt-1 text-xs text-gray-600"))
    if stage == "generate":
        children.append(smoke_check_note(item, index))
        children.append(code_block(item, index))
    if stage in {"wind_tunnel", "repair"}:
        children.append(minor_difference_note(item))
        children.append(difference_note(item))
        children.append(error_note(item))
        children.append(orthogonality(item))
        children.append(coverage_note(item))
    if stage == "wind_tunnel":
        children.append(missing_env_note(item))
    if stage in {"register", "sync", "backtest", "mapping"}:
        children.append(detail_rows(item))
    children.extend(_diagnostic_notes(item, stage))
    children.extend(_study_and_budget(item, stage, index))
    if stage == "preset":
        children.append(preset_section(item))
    children.append(card_actions(item, session_id, factor_id))
    return Div(*children, cls="rounded-xl border border-gray-100 bg-white p-4 shadow-sm")


def _diagnostic_notes(item: dict[str, Any], stage: str) -> list[Any]:
    if stage not in {"wind_tunnel", "repair", "register", "sync", "backtest"}:
        return []
    return [
        P(
            f"{diagnostic.get('code')}: {diagnostic.get('message')}",
            cls="mt-1 text-xs text-gray-600",
        )
        for diagnostic in item.get("diagnostics") or []
    ]


def _study_and_budget(item: dict[str, Any], stage: str, index: int) -> list[Any]:
    children: list[Any] = []
    if stage == "study":
        children.append(study_universe(item, index))
        children.append(ic_missing(item))
        children.append(ic_table(item))
        children.append(orthogonality(item))
    if stage in {"wind_tunnel", "repair", "study"}:
        children.append(budget_note(item))
    return children


def coverage_note(item: dict[str, Any]) -> Any:
    """Show what a data wind tunnel actually compared."""
    coverage = item.get("coverage") or {}
    if not coverage:
        return None
    compared = f"{coverage.get('compared_start') or '—'} ~ {coverage.get('compared_end') or '—'}"
    return P(
        f"比较区间 {compared} · {coverage.get('rows_compared', 0)} 行 · "
        f"{coverage.get('days_compared', 0)} 个交易日",
        cls="mt-1 text-xs text-gray-600",
    )
