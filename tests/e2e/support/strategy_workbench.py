"""Strategy sources for the AI strategy workshop end-to-end journey."""

from __future__ import annotations

_GOOD = '''
from __future__ import annotations

import datetime
from typing import Any

from quantide.core.enums import FrameType
from quantide.core.strategy import BaseStrategy


class {class_name}(BaseStrategy):
    """30 分钟动量模板，只使用已闭合 bar。"""

    BAR_INTERVAL = "30m"
    STRATEGY_ID = "{class_name}"
    VERSION = "1.0.0"
    DISPLAY_NAME = "AI 30 分钟动量"
    fill_mode = "next_open"
    REQUIRED_DATASETS = ("bars:30m",)
    PARAMS: dict[str, Any] = {{"symbols": ["000001.SZ"], "invest": 100_000}}

    @staticmethod
    def default_config() -> dict[str, Any]:
        return dict({class_name}.PARAMS)

    async def on_bar(self, tm: datetime.datetime) -> None:
        for asset in self.config["symbols"]:
            bars = self.get_bars(
                asset, count=8, end_dt=tm,
                frame_type=FrameType.MIN30, include_forming_bar=False,
            )
            if bars is None or bars.is_empty():
                continue
            position = (getattr(self.broker, "positions", None) or {{}}).get(asset)
            shares = float(getattr(position, "shares", 0) or 0)
            if shares <= 0:
                await self.broker.buy_amount(
                    asset, self.config["invest"], price=0, order_time=tm
                )
'''


def _class_name(strategy_id: str) -> str:
    parts = [part for part in strategy_id.replace("-", "_").split("_") if part]
    return "".join(part[:1].upper() + part[1:] for part in parts)


def good_strategy_source(strategy_id: str) -> str:
    return _GOOD.format(class_name=_class_name(strategy_id))


def bad_strategy_source(strategy_id: str) -> str:
    """Reads a forming bar: S1 refuses it, so the tunnel never runs a decision."""
    return good_strategy_source(strategy_id).replace(
        "include_forming_bar=False", "include_forming_bar=True"
    )


__all__ = ["bad_strategy_source", "good_strategy_source"]
