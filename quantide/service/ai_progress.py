"""Transient tool phases and durable completion evidence for the workshop."""

import json
from typing import Any

MODEL_BUDGET_STOP = "模型轮次或时间预算已耗尽，受控停止。"


def tool_message(call_id: str, name: str, result: dict[str, Any]) -> dict[str, str]:
    """Keep tool outputs bounded in both model history and saved traces."""
    return {
        "role": "tool",
        "tool_call_id": call_id,
        "name": name,
        "content": json.dumps(result, ensure_ascii=False, default=str)[:12000],
    }


def phase_name(tool: str) -> str:
    if tool.endswith("_wind_tunnel"):
        return "风洞校验中"
    if tool.startswith("write_"):
        return "写入并预检中"
    return {
        "read_user_source_url": "读取资料中",
        "check_quote_schema": "校验行情格式中",
        "run_factor_ic_study": "计算 IC 中",
        "run_strategy_backtest": "回测中",
        "sync_provider_sample": "同步样本中",
        "save_preset_and_run_ablation": "对比回测中",
        "search_registered_factors": "查询因子中",
        "inspect_market_schema": "检查行情中",
    }.get(tool, "处理中")


def completed_study(cards: list[dict[str, Any]]) -> str:
    """Only the final matching PASS + successful IC pair proves this work finished."""
    if len(cards) < 2:
        return ""
    wind, study = cards[-2:]
    factor_id = str(wind.get("factor_id") or "")
    if (
        wind.get("stage") == "wind_tunnel"
        and wind.get("status_text") == "PASS"
        and study.get("stage") == "study"
        and study.get("status") == "done"
        and study.get("factor_id") == factor_id
        and study.get("results")
    ):
        return factor_id
    return ""


def legacy_study(cards: list[dict[str, Any]]) -> str:
    """Recover completed work hidden behind the old final model-turn timeout."""
    if (
        cards
        and cards[-1].get("stage") == "error"
        and cards[-1].get("message") == MODEL_BUDGET_STOP
    ):
        return completed_study(cards[:-1])
    return ""


def retryable_wind(wind: dict[str, Any] | None) -> bool:
    return bool(
        wind
        and wind.get("status") != "passed"
        and wind.get("status_text") != "PASS"
        and (wind.get("budget_limited") or wind.get("code") in {"resource_budget", "timeout"})
    )


def smoke_rejected(result: dict[str, Any]) -> bool:
    smoke = result.get("smoke_check")
    return not result.get("ok") or (isinstance(smoke, dict) and smoke.get("passed") is False)


def smoke_blocked_result(profile: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    if profile.kind == "quote_provider":
        return {"ok": False, "code": "invalid_mapping", "message": "请先修正字段映射。"}
    write_tool = profile.write_tool
    return {
        "ok": False,
        profile.id_argument: arguments.get(profile.id_argument),
        "code": "smoke_check_failed",
        "status": "FILE_NOT_READY",
        "message": (
            f"{write_tool} 的 smoke_check 未通过，插件文件尚不可用。"
            "请按 smoke_check.message 修正代码并再次调用 "
            f"{write_tool}，不要调用风洞等后续工具消耗额度。"
        ),
    }


def append_repair_cards(cards: list[dict[str, Any]], result: dict[str, Any], attempt: int) -> None:
    """Record one repair attempt, tolerating tool errors with no verdict or diagnostics."""
    from quantide.service.ai_cards import build_card

    budget_checks = [str(item) for item in result.get("budget_checks") or [] if item]
    if budget_checks:
        cards.append(
            build_card(
                "diagnostic",
                "failed",
                "以下检查因执行预算不足未跑完：" + "、".join(budget_checks),
            )
        )
    raw_diagnostics = result.get("diagnostics")
    diagnostics = (
        [item for item in raw_diagnostics if isinstance(item, dict)]
        if isinstance(raw_diagnostics, list)
        else []
    )
    message = str(result.get("message") or "").strip()
    if not message and not diagnostics:
        code = str(result.get("code") or "").strip()
        message = f"未能完成校验：{code}" if code else "未能完成校验，请查看工具返回的诊断。"
    cards.append(
        build_card(
            "repair",
            "failed",
            f"第 {attempt} 轮",
            status_text=result.get("status"),
            code=result.get("code"),
            message=message,
            diagnostics=diagnostics,
            first_difference=result.get("first_difference"),
        )
    )
