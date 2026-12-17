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
        "启用内置演示行情（覆盖全部 A 股和主要指数，约每 30 秒刷新一轮，首次启用 30 天后自动关闭）",
        cls="block",
    )
