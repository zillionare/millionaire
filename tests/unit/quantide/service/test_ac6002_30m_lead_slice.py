"""AC-6002 slice: 30m ``cheat_on_close`` lead validation at real entry points.

This module pins **only** the parameter-validation slice.  An explicit lead
outside 1..29 must be rejected with a 30m-specific reason at the same entry
points that run a backtest, a paper session, the deployment gate or the 30m
shadow.  A lead inside 1..29 still hits the existing "30m cheat_on_close is not
supported" protection, so no path can turn the validation into an executable
plan.

The expected range is written by hand (1..29) instead of importing a constant
from the module under test, so a wrong constant cannot make the test pass.
"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from quantide.core.enums import FrameType
from quantide.core.strategy import BaseStrategy
from quantide.service import strategy_session
from quantide.service.shadow_intraday import IntradayShadowRunner
from quantide.service.strategy_gate import paper_execution_gap
from quantide.service.strategy_tracking import TrackingStore, bar_slot_text

UNSUPPORTED = "30 分钟策略暂不支持收盘价成交（cheat_on_close），计划 v0.6"
RANGE_REASON = "1..29"


class _Strategy30m(BaseStrategy):
    BAR_INTERVAL = "30m"


class _Strategy1d(BaseStrategy):
    BAR_INTERVAL = "1d"


class _Strategy30mClassLead(BaseStrategy):
    BAR_INTERVAL = "30m"
    cheat_on_close_lead_minutes = 30


class _Strategy30mDefaultLead(BaseStrategy):
    BAR_INTERVAL = "30m"

    @staticmethod
    def default_config() -> dict[str, object]:
        return {"cheat_on_close_lead_minutes": 30}


@pytest.fixture(autouse=True)
def _isolated_db():
    from quantide.data.sqlite import db

    db.init(":memory:")
    yield


def _plan(config, cls=_Strategy30m):
    return strategy_session.execution_plan(cls, config)


# ---------------------------------------------------------------------------
# Session entry: the same resolver every paper/live session reads.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lead", [0, 30, 31, -1, 360])
def test_session_rejects_explicit_30m_lead_outside_1_to_29(lead) -> None:
    with pytest.raises(ValueError) as exc:
        _plan({"fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": lead})
    assert RANGE_REASON in str(exc.value)
    assert UNSUPPORTED not in str(exc.value)


@pytest.mark.parametrize("lead", [1, 3, 29])
def test_session_keeps_the_existing_30m_protection_for_in_range_lead(lead) -> None:
    with pytest.raises(ValueError) as exc:
        _plan({"fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": lead})
    assert UNSUPPORTED in str(exc.value)
    assert RANGE_REASON not in str(exc.value)


def test_session_without_explicit_lead_keeps_the_existing_message(monkeypatch) -> None:
    """An inherited global value is not an explicit declaration."""
    import quantide.service.backtest_options as options

    monkeypatch.setattr(options, "get_cheat_on_close_lead_minutes", lambda: 30)
    with pytest.raises(ValueError) as exc:
        _plan({"fill_mode": "cheat_on_close"})
    assert UNSUPPORTED in str(exc.value)
    assert RANGE_REASON not in str(exc.value)


def test_class_declared_out_of_range_lead_is_explicit() -> None:
    """A strategy class attribute is this run's declaration, not an inherited default."""
    with pytest.raises(ValueError) as exc:
        _plan({"fill_mode": "cheat_on_close"}, _Strategy30mClassLead)
    assert RANGE_REASON in str(exc.value)


def test_default_config_lead_is_inherited_not_explicit() -> None:
    with pytest.raises(ValueError) as exc:
        _plan({"fill_mode": "cheat_on_close"}, _Strategy30mDefaultLead)
    assert UNSUPPORTED in str(exc.value)
    assert RANGE_REASON not in str(exc.value)


def test_explicit_non_integer_lead_keeps_the_shared_type_error() -> None:
    with pytest.raises(ValueError, match="must be int"):
        _plan({"fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": "3"})


def test_config_only_interval_detection_also_gets_the_range_reason() -> None:
    """No strategy class: the 30m interval is read from the config mapping."""
    with pytest.raises(ValueError) as exc:
        strategy_session.execution_plan(
            None,
            {
                "bar_interval": "30m",
                "fill_mode": "cheat_on_close",
                "cheat_on_close_lead_minutes": 30,
            },
        )
    assert RANGE_REASON in str(exc.value)


def test_interval_fallback_entry_gets_the_range_reason() -> None:
    """The runner's interval fallback must not bypass the 30m window check."""
    from quantide.service.backtest_options import resolve_execution_for_interval

    with pytest.raises(ValueError) as exc:
        resolve_execution_for_interval(
            {"fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": 30},
            None,
            "30m",
        )
    assert RANGE_REASON in str(exc.value)


# ---------------------------------------------------------------------------
# Backtest entry: BacktestRunner.run must surface the same reason.
# ---------------------------------------------------------------------------


def _backtest_runner_mocks():
    mock_clock = MagicMock()
    mock_clock.iter_frames.return_value = []
    mock_calendar = MagicMock()
    mock_calendar.ceiling.return_value = dt.date(2024, 1, 2)
    mock_calendar.floor.return_value = dt.date(2024, 1, 2)
    mock_calendar.is_trade_day.return_value = True
    mock_calendar.first_min_frame.return_value = dt.datetime(2024, 1, 2, 10, 0)
    mock_calendar.last_min_frame.return_value = dt.datetime(2024, 1, 2, 15, 0)
    mock_calendar.replace_time.side_effect = lambda d, h, m: dt.datetime(
        d.year, d.month, d.day, h, m
    )
    return mock_clock, mock_calendar


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({"fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": 30}, RANGE_REASON),
        ({"fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": 0}, RANGE_REASON),
        ({"fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": 3}, UNSUPPORTED),
        ({"fill_mode": "cheat_on_close"}, UNSUPPORTED),
    ],
)
async def test_backtest_run_rejects_30m_cheat_on_close_with_the_right_reason(
    monkeypatch, config, expected
) -> None:
    from quantide.service.runner import BacktestRunner

    monkeypatch.setattr(
        "quantide.service.data_coverage.validate_minute_backtest_coverage", lambda *a, **k: None
    )
    mock_clock, mock_calendar = _backtest_runner_mocks()
    with (
        patch("quantide.service.runner.record_backtest_log"),
        patch("quantide.service.runner.calendar", mock_calendar),
        patch("quantide.service.runner.BacktestBroker") as mock_broker,
        patch("quantide.service.runner.daily_bars"),
        patch("quantide.service.runner.db"),
        patch("quantide.service.runner.metrics"),
    ):
        mock_broker.return_value.stop_backtest = AsyncMock()
        mock_broker.return_value.positions = {}
        with pytest.raises(ValueError) as exc:
            await BacktestRunner(clock=mock_clock).run(
                _Strategy30m,
                config,
                dt.date(2024, 1, 2),
                dt.date(2024, 1, 2),
                frame_type=FrameType.MIN30,
            )
    assert expected in str(exc.value)


# ---------------------------------------------------------------------------
# Deployment gate entry: must return a reason, not raise.
# ---------------------------------------------------------------------------


def test_gate_returns_the_30m_range_reason_for_explicit_out_of_range_lead() -> None:
    gap = paper_execution_gap(
        _Strategy30m,
        {"fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": 30},
    )
    assert gap is not None
    assert RANGE_REASON in gap


def test_gate_returns_the_existing_message_for_in_range_lead() -> None:
    gap = paper_execution_gap(
        _Strategy30m,
        {"fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": 3},
    )
    assert gap is not None
    assert UNSUPPORTED in gap


# ---------------------------------------------------------------------------
# Shadow entry: replay must stay disabled and record a failure reason.
# ---------------------------------------------------------------------------


def _shadow_runtime() -> SimpleNamespace:
    return SimpleNamespace(
        runtime_id="paper:ac6002",
        portfolio_id="ac6002",
        strategy_name="Dummy30m",
        strategy_id="s1",
        mode="paper",
        status="running",
        interval="30m",
        symbols=["000001.SZ"],
        config={"bar_interval": "30m"},
        principal=100000.0,
        broker=None,
    )


@pytest.mark.parametrize(
    ("lead", "expected"),
    [(30, RANGE_REASON), (3, UNSUPPORTED)],
)
def test_shadow_replay_stays_disabled_and_records_the_reason(tmp_path, lead, expected) -> None:
    from quantide.service.strategy_signals import FAILED, SHADOW, store_for

    store = TrackingStore(tmp_path / "shadow-ac6002.db")
    slot = dt.datetime(2026, 10, 27, 15, 0)
    runtime = _shadow_runtime()
    runner = IntradayShadowRunner(store)
    config = {
        "bar_interval": "30m",
        "fill_mode": "cheat_on_close",
        "cheat_on_close_lead_minutes": lead,
    }

    assert (
        runner._execute_replay_strategy(runtime, SimpleNamespace(), SimpleNamespace(), slot, config)
        is False
    )
    signal = store_for(store.path).get(
        runtime.runtime_id, source=SHADOW, slot=bar_slot_text(slot), bar_interval="30m"
    )
    assert signal is not None
    assert signal.status == FAILED
    assert expected in (signal.error or "")


# ---------------------------------------------------------------------------
# Unchanged neighbours: 1d lead window and 30m next_open.
# ---------------------------------------------------------------------------


def test_1d_lead_window_is_unchanged() -> None:
    assert _plan(
        {"fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": 30}, _Strategy1d
    ).decision_time == (14, 30)
    assert _plan(
        {"fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": 360}, _Strategy1d
    ).decision_time == (9, 0)
    with pytest.raises(ValueError) as exc:
        _plan({"fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": 0}, _Strategy1d)
    assert "1..360" in str(exc.value)


def test_30m_next_open_is_unchanged() -> None:
    plan = _plan({"fill_mode": "next_open"}, _Strategy30m)
    assert plan.mode == "next_open"
    assert plan.queued is True
    assert plan.decision_time == (9, 30)
    # A lead outside 1..29 is irrelevant when the fill mode is next_open.
    plan = _plan({"fill_mode": "next_open", "cheat_on_close_lead_minutes": 30}, _Strategy30m)
    assert plan.mode == "next_open"
    assert plan.queued is True
