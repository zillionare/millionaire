"""FR-050/060/070 下单方式枚举."""

from __future__ import annotations

import datetime
from collections.abc import Mapping
from dataclasses import replace
from enum import StrEnum
from typing import Any


class OrderExecutionMode(StrEnum):
    """下单方式 (FR-050/060/070).

    - CHEAT_ON_CLOSE: T+0 close 信号, T+0 close 撮合 (回测) / T+0 尾盘集合竞价 (paper/live,
    决策时点 = 收盘前 n 分钟, 默认 n=3 即 14:57, 见 D-47)
    - NEXT_OPEN: T+0 close 信号, T+1 open 撮合 (开盘涨跌停不撮合)
    - NEXT_LIMIT: T+0 close 信号, T+1 bar [low, high] 撮合
    """

    CHEAT_ON_CLOSE = "cheat_on_close"
    NEXT_OPEN = "next_open"
    NEXT_LIMIT = "next_limit"


BROKER_ORDER_METHODS = frozenset(
    {
        "buy",
        "sell",
        "buy_percent",
        "sell_percent",
        "buy_amount",
        "sell_amount",
        "trade_target_pct",
    }
)


def next_session_positions(holdings: Any) -> Any:
    """Project daily T+1 availability on copies, leaving the trading account locked."""
    if isinstance(holdings, Mapping):
        return {asset: replace(pos, avail=pos.shares) for asset, pos in holdings.items()}
    if isinstance(holdings, list):
        return [replace(pos, avail=pos.shares) for pos in holdings]
    return holdings


def stamp_submit_time(
    args: tuple[Any, ...], kwargs: dict[str, Any], submit_now: datetime.datetime
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    """Carry the verified submit instant into the broker's ``order_time``.

    All order methods take ``order_time`` as their fourth positional argument;
    strategies may pass it either way, so both shapes are handled.
    """
    if len(args) > 3:
        kwargs = {key: value for key, value in kwargs.items() if key != "order_time"}
        return (*args[:3], submit_now, *args[4:]), kwargs
    return args, {**kwargs, "order_time": submit_now}
