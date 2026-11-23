"""Pure signal-description helpers shared by the ML example strategy."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def signal_value(row: Mapping[str, Any], key: str, default: float = 0.0) -> float:
    """Read one numeric signal from a scored row, falling back to ``default``."""
    return float(row.get(key) or default)


def reversal_pattern(row: Mapping[str, Any]) -> str | None:
    """Describe a reversal setup in trading language, if present."""
    if signal_value(row, "low_open_bull") > 0.0004 or (
        signal_value(row, "overnight_gap") < -0.004
        and signal_value(row, "intraday_ret") > 0.012
    ):
        return "低开阳线弱转强"
    if signal_value(row, "ma20_support_bounce") > 0.5:
        return "均线回踩支撑"
    if signal_value(row, "lower_shadow") >= 0.42 and signal_value(row, "intraday_ret") >= -0.005:
        return "长下影探底"
    return None


def trend_pattern(row: Mapping[str, Any]) -> str | None:
    """Describe a momentum/trend setup in trading language, if present."""
    if (
        signal_value(row, "ret_1d") >= 0.035
        and signal_value(row, "vol_ratio_5_20", 1.0) >= 1.15
    ):
        return "放量突破动量"
    if (
        signal_value(row, "intraday_vs_overnight_5d") > 0.025
        and signal_value(row, "clv_money_flow") > 0.15
    ):
        return "日内主力推升"
    if signal_value(row, "rev_5d_shrink_vol") > 0.015 and signal_value(row, "intraday_ret") > 0:
        return "缩量回调企稳"
    if signal_value(row, "ma_alignment") >= 0.66 and signal_value(row, "ma20_slope") > 0:
        return "多头趋势稳健"
    return None


def describe_kline_pattern(row: dict[str, Any]) -> str:
    """Describe reversal signals first, then momentum and trend signals."""
    return reversal_pattern(row) or trend_pattern(row) or "量价共振向上"


__all__ = [
    "describe_kline_pattern",
    "reversal_pattern",
    "signal_value",
    "trend_pattern",
]
