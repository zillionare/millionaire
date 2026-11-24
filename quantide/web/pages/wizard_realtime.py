"""Realtime-source decisions shared by the initialization wizard."""

from __future__ import annotations

from collections.abc import Mapping

from fasthtml.common import FT

from quantide.config.dev_stubs import dev_stubs_enabled
from quantide.config.features import supports_live_trading
from quantide.config.realtime_source import (
    DAMAGED_CHOICE_MESSAGE,
    configure_realtime_source,
    realtime_source,
)
from quantide.config.tencent_trial import configure_trial
from quantide.data.models.app_state import AppState
from quantide.providers.extensions import quote_provider_enabled
from quantide.service.data_source_access import load_access_report
from quantide.service.init_wizard import init_wizard
from quantide.web.pages.wizard_layout import _render_wizard_main_content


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
    try:
        configure_trial(choice == "tencent")
        configure_realtime_source(choice)
    except OSError as exc:
        # A read-only profile or full disk is a user-visible configuration
        # failure, not an unhandled server error htmx would silently drop.
        raise ValueError(f"实时行情方案保存失败：{exc}") from exc


def realtime_step_error(state: AppState, message: str) -> FT:
    """Send the user back to the realtime step with a visible reason.

    A failed validation must land on the step that can fix it and say why;
    returning an unhandled error would make htmx drop the response silently.
    """
    init_wizard.update_step(6)
    values = state.to_dict()
    return _render_wizard_main_content(6, values, current_step_value=6, error_message=message)


def realtime_download_gate(
    state: AppState, source_error: FT | None, report: dict[str, object] | None
) -> FT | None:
    """Refuse to start the download until a usable realtime source is chosen.

    ``source_error`` is the result of the history check, returned unchanged
    when the history side already failed.  A stored choice that cannot be read
    or used sends the user back to step 6 with a reason instead of raising
    inside the download handler, where htmx would drop the response.
    """
    if not report or not report.get("history_ready"):
        return source_error
    try:
        selected = realtime_source()
    except ValueError:
        return realtime_step_error(state, DAMAGED_CHOICE_MESSAGE)
    needs_choice = not selected or (selected == "tushare" and not report.get("realtime_ready"))
    if needs_choice and not supports_live_trading():
        return realtime_step_error(state, "请先选择实时行情方案，也可以暂不启用。")
    return None


__all__ = [
    "configure_wizard_realtime",
    "realtime_download_gate",
    "realtime_step_error",
    "requested_realtime_choice",
]
