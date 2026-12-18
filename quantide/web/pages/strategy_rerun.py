"""Latest completed report and server-side backtest wizard restoration."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote, urlencode

from fasthtml.common import A, Button, Span
from starlette.requests import Request

from quantide.core.enums import BrokerKind
from quantide.factors.registry import resolve_feature_selection
from quantide.service.backtest_identity import backtest_spec, retest_reason
from quantide.service.factor_presets import resolve_preset_selection
from quantide.service.strategy_runtime import strategy_runtime_manager
from quantide.web.pages.strategy_format import _format_date


def rerun_url(name: str, portfolio_id: str) -> str:
    """Use only the source ID; never put financial configuration in the URL."""
    return f"/strategy/{quote(name, safe='')}/backtest/modal?{urlencode({'rerun': portfolio_id})}"


def latest_backtest(name: str, reports: Any) -> tuple[int, Any]:
    """Rank by submission time, not the start of the historical market window."""
    if reports.is_empty():
        return 0, Span("--", cls="text-gray-400")
    latest: dict[str, Any] = {}
    newest = ""
    count = 0
    for row in reports.iter_rows(named=True):
        if row.get("kind", "bt") != BrokerKind.BACKTEST.value:
            continue
        spec = backtest_spec(row["portfolio_id"])
        if spec.get("status", "finished") != "finished":
            continue
        count += 1
        created = str(spec.get("created_at") or "")
        if created >= newest:
            newest, latest = created, row
    if not latest:
        return 0, Span("--", cls="text-gray-400")
    pid = latest["portfolio_id"]
    reason = retest_reason(pid)
    link = A(
        _format_date(latest.get("end") or latest.get("start")),
        href=f"/strategy/backtest/{pid}",
        cls="text-[#e41815] hover:underline",
    )
    if not reason:
        return count, link
    return count, Span(
        link,
        Button(
            "建议重新回测",
            title=reason,
            hx_get=rerun_url(name, pid),
            hx_target="#modal-container",
            type="button",
            cls="q-btn q-btn--sm q-btn--ghost",
        ),
        cls="inline-flex items-center gap-2",
    )


def _unchanged_preset(preset_id: str, params: dict[str, Any]) -> str:
    """If a preset was edited/deleted, keep the original manual feature selection."""
    if preset_id:
        try:
            preset = resolve_preset_selection(preset_id)
        except (OSError, ValueError):
            return ""
        if list(preset.features) == params.get("features"):
            return preset_id
    return ""


def rerun_prefill(name: str, req: Request | None, interval: str, strategy: type) -> dict[str, Any]:
    """Restore a matching source run without modifying it or its deployments."""
    pid = (getattr(req, "query_params", {}) or {}).get("rerun")
    if not pid:
        return {}
    run = strategy_runtime_manager.get_backtest_run_or_resolve(pid)
    if not run or run.strategy_name != name or run.status != "finished":
        raise ValueError("找不到该策略已完成的源回测。")
    if run.interval != interval:
        raise ValueError("策略周期已变更，请新建回测。")
    spec = backtest_spec(pid)
    params = dict(run.config)
    ids = params.get("features") or (spec.get("backtest_metadata") or {}).get("features")
    if ids and getattr(strategy, "SUPPORTS_FEATURE_SELECTION", False):
        if tuple(ids) != getattr(strategy, "INTERNAL_FEATURES", ()):
            # Never silently omit a removed/blocked factor when rebuilding the picker.
            resolve_feature_selection(ids, interval)
            params["features"] = list(ids)
    return {
        "params": params,
        "initial_cash": run.initial_cash,
        "benchmark": run.benchmark,
        "start_date": spec.get("start_date", run.start_date),
        "end_date": spec.get("end_date", run.end_date),
        "save_logs": spec.get("save_logs", run.save_logs),
        "preset_id": _unchanged_preset(run.preset_id, run.config),
    }
