"""Wizard controls for the optional Tencent demonstration source."""

from fasthtml.common import FT, Input, Label

from quantide.config.tencent_trial import trial_status


def TencentTrialControl(*, checked: bool = False) -> FT:
    """Show a compact opt-in with its fixed, non-renewable deadline."""
    status = trial_status()
    return Label(
        Input(
            type="radio",
            name="realtime_choice",
            value="tencent",
            checked=checked and not status.expired,
            disabled=status.expired,
        ),
        "启用爬虫获取实时行情（仅演示，首次启用30天自动关闭）",
        cls="block",
    )
