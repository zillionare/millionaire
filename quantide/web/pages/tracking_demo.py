"""Read-only demo data for the shadow-run comparison page.

Nothing in this module touches a broker, account, strategy runtime or tracking
store.  The comparison page renders these in-memory records only when the
caller explicitly adds ``?demo=1``.
"""

from __future__ import annotations

from typing import Any

from quantide.service.strategy_signal_types import READY, StrategySignal

DEMO_PORTFOLIO_ID = "demo"
DEMO_SLOT = "2026-11-20"
DEMO_MODEL = "demo-lgbm-1d@2026-11-09"

#: (trading day, shadow-run net value, actual-account net value)
_DEMO_DAYS: tuple[tuple[str, float, float], ...] = (
    ("2026-11-09", 1_000_000.0, 1_000_000.0),
    ("2026-11-10", 1_003_120.0, 1_001_850.0),
    ("2026-11-11", 1_001_480.0, 1_000_120.0),
    ("2026-11-12", 1_006_930.0, 1_004_360.0),
    ("2026-11-13", 1_010_240.0, 1_006_780.0),
    ("2026-11-16", 1_008_760.0, 1_005_940.0),
    ("2026-11-17", 1_014_580.0, 1_010_310.0),
    ("2026-11-18", 1_018_210.0, 1_012_880.0),
    ("2026-11-19", 1_016_940.0, 1_011_520.0),
    ("2026-11-20", 1_023_560.0, 1_016_240.0),
)

_DEMO_ACTUAL_CANDIDATES: tuple[dict[str, Any], ...] = (
    {"rank": 1, "asset": "600519.SH", "name": "贵州茅台", "ml_score": 0.8421, "board": "主板"},
    {"rank": 2, "asset": "000858.SZ", "name": "五粮液", "ml_score": 0.7934, "board": "主板"},
    {"rank": 3, "asset": "601318.SH", "name": "中国平安", "ml_score": 0.7012, "board": "主板"},
)

_DEMO_SHADOW_CANDIDATES: tuple[dict[str, Any], ...] = (
    {"rank": 1, "asset": "600519.SH", "name": "贵州茅台", "ml_score": 0.8421, "board": "主板"},
    {"rank": 2, "asset": "300750.SZ", "name": "宁德时代", "ml_score": 0.7805, "board": "创业板"},
    {"rank": 3, "asset": "601318.SH", "name": "中国平安", "ml_score": 0.7012, "board": "主板"},
)


def demo_daily_rows() -> list[dict[str, Any]]:
    """Daily net-value rows shaped like the tracking store's records."""
    rows: list[dict[str, Any]] = []
    for day, shadow_nav, actual_nav in _DEMO_DAYS:
        rows.append(
            {
                "date": day,
                "source": "dry_run",
                "nav": shadow_nav,
                "model_hash": DEMO_MODEL,
            }
        )
        rows.append(
            {
                "date": day,
                "source": "actual",
                "nav": actual_nav,
                "model_hash": DEMO_MODEL,
            }
        )
    return rows


def demo_signals() -> tuple[StrategySignal, StrategySignal]:
    """Actual and shadow-run selections for the same closed slot."""
    common = {
        "runtime_id": "demo:paper",
        "portfolio_id": DEMO_PORTFOLIO_ID,
        "slot": DEMO_SLOT,
        "signal_date": DEMO_SLOT,
        "status": READY,
        "bar_interval": "1d",
        "strategy_id": "demo",
        "data_cutoff": DEMO_SLOT,
        "engine": "demo",
        "model_ref": DEMO_MODEL,
    }
    actual = StrategySignal(
        source="actual",
        generated_at="2026-11-20T14:57:03",
        candidates=_DEMO_ACTUAL_CANDIDATES,
        targets=("600519.SH", "000858.SZ"),
        **common,
    )
    shadow = StrategySignal(
        source="shadow",
        generated_at="2026-11-20T15:04:11",
        candidates=_DEMO_SHADOW_CANDIDATES,
        targets=("600519.SH", "300750.SZ"),
        **common,
    )
    return actual, shadow


__all__ = ["DEMO_PORTFOLIO_ID", "DEMO_SLOT", "demo_daily_rows", "demo_signals"]
