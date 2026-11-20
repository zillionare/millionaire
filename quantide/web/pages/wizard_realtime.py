"""Realtime-source decisions shared by the initialization wizard."""

from __future__ import annotations

from collections.abc import Mapping

from quantide.config.dev_stubs import dev_stubs_enabled
from quantide.config.features import supports_live_trading
from quantide.config.realtime_source import configure_realtime_source
from quantide.config.tencent_trial import configure_trial
from quantide.providers.extensions import quote_provider_enabled
from quantide.service.data_source_access import load_access_report
from quantide.service.init_wizard import init_wizard


def requested_realtime_choice(form: Mapping[str, object], *, ready: bool) -> str:
    """Read the explicit radio choice, with a fallback for older form posts."""
    choice = str(form.get("realtime_choice", "")).strip().lower()
    if choice:
        return choice
    if str(form.get("tencent_trial_enabled", "")) == "on":
        return "tencent"
    if str(form.get("use_quote_extension", "")) == "on":
        return "extension"
    return "tushare" if ready else "none"


def configure_wizard_realtime(form: Mapping[str, object]) -> None:
    state = init_wizard.get_state(force_refresh=True)
    report = load_access_report(state) or {}
    if not dev_stubs_enabled() and not supports_live_trading():
        if not report.get("history_ready"):
            raise ValueError("请先完成数据源配置和历史数据权限检查。")
    ready = bool(report.get("realtime_ready"))
    choice = requested_realtime_choice(form, ready=ready)
    if choice == "tushare" and not ready:
        raise ValueError("当前 Tushare 账号未检测到 rt_k 实时快照权限，请选择其它实时行情方案。")
    if choice == "extension" and not quote_provider_enabled():
        raise ValueError("请先启用自定义行情扩展，再选择该实时行情方案。")
    if choice not in {"tushare", "tencent", "extension", "none"}:
        raise ValueError("请选择有效的实时行情方案。")
    configure_trial(choice == "tencent")
    configure_realtime_source(choice)


__all__ = ["configure_wizard_realtime", "requested_realtime_choice"]
