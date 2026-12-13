"""Tool result cards shared by the AI studio round loop and workbench profiles."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


def build_card(stage: str, status: str, title: str, **extra: Any) -> dict[str, Any]:
    return {"stage": stage, "status": status, "title": title, **extra}


def generate_card(result: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
    return build_card(
        "generate",
        "done" if result.get("ok") else "failed",
        "生成因子代码",
        factor_id=arguments.get("factor_id") or result.get("factor_id"),
        code=arguments.get("code") or "",
        source_hash=result.get("source_hash"),
        smoke_check=result.get("smoke_check"),
    )


def wind_card(result: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
    return build_card(
        "wind_tunnel",
        "passed" if result.get("status") == "PASS" else "failed",
        "风洞体检",
        factor_id=arguments.get("factor_id"),
        status_text=result.get("status"),
        first_difference=result.get("first_difference"),
        diagnostics=result.get("diagnostics") or [],
        budget_limited=bool(result.get("budget_limited")),
        code=result.get("code"),
        resource=result.get("resource"),
        message=result.get("message"),
        orthogonality=result.get("orthogonality") or {},
    )


def study_card(result: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
    return build_card(
        "study",
        "done" if result.get("ok") else "failed",
        "IC 与十分位结论",
        factor_id=arguments.get("factor_id") or result.get("factor_id"),
        results=result.get("results") or [],
        common_cohort=result.get("common_cohort"),
        universe_filter=result.get("universe_filter"),
        universe=result.get("universe"),
        data_cutoff=result.get("data_cutoff"),
        message=result.get("message"),
        code=result.get("code"),
        resource=result.get("resource"),
    )


def preset_card(result: dict[str, Any], _arguments: dict[str, Any]) -> dict[str, Any]:
    return build_card(
        "preset",
        "done" if result.get("ok") else "failed",
        "保存因子组合与消融回测",
        preset=result.get("preset"),
        ablation=result.get("ablation"),
        message=result.get("message") or result.get("ablation_error"),
    )


_TOOL_CARD_BUILDERS: dict[str, Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]] = {
    "write_factor_plugin": generate_card,
    "run_factor_wind_tunnel": wind_card,
    "run_factor_ic_study": study_card,
    "save_preset_and_run_ablation": preset_card,
}


def tool_card(name: str, result: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
    builder = _TOOL_CARD_BUILDERS.get(name)
    if builder is not None:
        return builder(result, arguments)
    return build_card(name, "done" if result.get("ok") else "failed", name, result=result)


__all__ = ["build_card", "generate_card", "preset_card", "study_card", "tool_card", "wind_card"]
