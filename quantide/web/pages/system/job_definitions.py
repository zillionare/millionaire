"""Predefined maintenance job metadata."""

from __future__ import annotations

from typing import Any

PREDEFINED_JOBS: dict[str, dict[str, Any]] = {
    "daily_bars_sync": {
        "name": "行情数据维护",
        "cron": "35 17,18 * * 1-5",
        "description": "统一补齐日线、30 分钟、市值、指数与成分（17:35 主跑，18:35 重试）",
        "tooltip": (
            "每个交易日收盘后（17:35 主跑，18:35 补跑一次）自动把本地缺的行情数据补齐，"
            "包括日线、30 分钟线、市值、指数及成分。先补最近缺的，再往前补历史缺口。"
            "策略回测和因子计算都依赖这些数据。"
        ),
        "enabled": True,
    },
    "stock_list_sync": {
        "name": "股票列表同步",
        "cron": "0 16 * * *",
        "description": "更新证券列表（上市/退市）",
        "tooltip": "每天 16:00 更新证券列表（新上市、退市）。",
        "enabled": True,
    },
    "calendar_sync": {
        "name": "交易日历同步",
        "cron": "0 9 * * 1",
        "description": "更新节假日和调休数据",
        "tooltip": "每周一 09:00 更新节假日和调休安排。",
        "enabled": True,
    },
    "daily_snapshot": {
        "name": "资产快照",
        "cron": "5 15 * * 1-5",
        "description": "记录当天收盘持仓和资产",
        "tooltip": (
            "每个交易日 15:05 记录各仿真账户当天收盘时的持仓和资产，用于计算收益曲线和历史对账。"
        ),
        "enabled": True,
    },
    "market_snapshot": {
        "name": "行情快照",
        "cron": "*/5 9-15 * * 1-5",
        "description": "记录最新行情数据",
        "enabled": True,
    },
}

HIDDEN_JOB_IDS = frozenset({"market_snapshot"})
LEGACY_JOB_NAMES = {"每日数据维护": "行情数据维护", "日终快照": "资产快照"}
MINUTE30_TOOLTIP = (
    "初始化完成后自动在后台补齐全部沪深股票最近一年的 30 分钟线，"
    "如中途中断可在此继续；日常更新由「行情数据维护」负责。"
)
