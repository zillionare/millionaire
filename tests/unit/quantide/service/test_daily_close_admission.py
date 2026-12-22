"""Daily close mode is admitted when the strategy explicitly selects it."""

from quantide.core.strategy import BaseStrategy
from quantide.service.backtest_options import resolve_paper_execution
from quantide.service.paper_admission import paper_execution_gap


class DailyStrategy(BaseStrategy):
    BAR_INTERVAL = "1d"


def test_daily_cheat_on_close_is_a_valid_paper_plan() -> None:
    config = {"bar_interval": "1d", "fill_mode": "cheat_on_close"}

    plan = resolve_paper_execution(config, DailyStrategy, "1d")

    assert plan.mode == "cheat_on_close"
    assert plan.queued is False
    assert paper_execution_gap(DailyStrategy, config) is None
