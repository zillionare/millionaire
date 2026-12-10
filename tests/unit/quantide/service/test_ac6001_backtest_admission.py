"""AC-6001 backtest admission: the built-in 30m strategy reaches its real entry.

This is the only slice where the *exact* production class
(``LightGBM30mStrategy``) is driven through ``BacktestRunner.run`` with
``fill_mode=cheat_on_close`` and a valid lead.  It deliberately does **not**
patch ``resolve_execution``, the execution plan, or order success: the plan must
come from the trusted backtest entry itself, and the fill must be a real
``BacktestBroker`` match on the final 15:00 close.

The market is the frozen two-asset scenario from the AC-6001 close-chain test:

* ``000001.SZ`` 14:30 = 9.20, 15:00 final = 9.30 (forming = 9.35);
* ``600036.SH`` 14:30 = 27.55, 15:00 final = 27.60 (forming = 27.40).

The deterministic model scores ``-m30_limit_distance``; the final close ranks
``600036.SH`` first while a forming snapshot would rank ``000001.SZ`` first.
Only the model and market are injected — the resolver and broker are real.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from quantide.core.enums import FrameType
from quantide.core.strategy import BaseStrategy
from quantide.data.sqlite import db
from quantide.factors.minute_factors import MINUTE_FACTOR_IDS
from quantide.service.backtest_options import (
    resolve_backtest_execution,
    resolve_execution,
)
from quantide.service.runner import BacktestRunner
from quantide.service.strategy_gate import paper_execution_gap
from quantide.service.strategy_market import (
    offline_market,
    prepare_request_market,
    sample_root,
)
from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy

ASSET_A = "000001.SZ"
ASSET_B = "600036.SH"
DAY = dt.date(2024, 1, 2)
SLOT_1500 = dt.datetime(2024, 1, 2, 15, 0)

A_1430, A_FORMING, A_FINAL = 9.20, 9.35, 9.30
B_1430, B_FORMING, B_FINAL = 27.55, 27.40, 27.60

UNSUPPORTED = "30 分钟策略暂不支持收盘价成交（cheat_on_close），计划 v0.6"

POOL = [ASSET_A, ASSET_B, *[f"{index:06d}.SZ" for index in range(100, 118)]]
CONFIG: dict[str, Any] = {
    "pool": POOL,
    "features": list(MINUTE_FACTOR_IDS),
    "top_k": 1,
    "retrain_bars": 1000,
    "slippage": 0.0,
    "fill_mode": "cheat_on_close",
    "cheat_on_close_lead_minutes": 3,
}
PORTFOLIO_ID = "ac6001-backtest-admission"


class _LimitDistanceModel:
    """Deterministic test model; records the cross-section it actually scored."""

    scored: list[dict[str, Any]] = []

    def __init__(self, feature_ids: tuple[str, ...] = (), *, bindings: Any = None) -> None:
        self.feature_ids = feature_ids
        self.bindings = bindings

    def fit(
        self, panel: pl.DataFrame, label_col: str = "label", *, embargo_bars: int
    ) -> _LimitDistanceModel:
        assert embargo_bars == 1
        del panel, label_col
        return self

    def score(self, cross: pl.DataFrame) -> list[float]:
        rows = list(cross.iter_rows(named=True))
        type(self).scored.append(
            {
                "slot": rows[0]["date"] if rows else None,
                "assets": sorted(str(row["asset"]) for row in rows),
            }
        )
        return [-float(row["m30_limit_distance"]) for row in rows]


def _frozen_market(scratch: Path) -> tuple[pl.DataFrame, pl.DataFrame, Path, Path]:
    daily, minutes, calendar_path, stock_path = prepare_request_market(
        sample_root(), scratch, DAY, DAY, "30m"
    )
    assert minutes is not None
    stamp = dt.datetime(2024, 1, 2)

    def at(asset: str, moment: dt.datetime) -> pl.Expr:
        return (pl.col("asset") == asset) & (pl.col("date") == moment)

    minutes = minutes.with_columns(
        pl.when(at(ASSET_A, stamp.replace(hour=14, minute=30)))
        .then(pl.lit(A_1430))
        .when(at(ASSET_A, stamp.replace(hour=15, minute=0)))
        .then(pl.lit(A_FINAL))
        .when(at(ASSET_B, stamp.replace(hour=14, minute=30)))
        .then(pl.lit(B_1430))
        .when(at(ASSET_B, stamp.replace(hour=15, minute=0)))
        .then(pl.lit(B_FINAL))
        .otherwise(pl.col("close"))
        .alias("close")
    )
    return daily, minutes, calendar_path, stock_path


def _record_decisions(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[Any, dt.datetime, dict[str, Any]]]:
    """Observe the real strategy instance without replacing its behavior."""
    original = LightGBM30mStrategy.on_bar
    seen: list[tuple[Any, dt.datetime, dict[str, Any]]] = []

    async def recorded(self: LightGBM30mStrategy, tm: dt.datetime) -> None:
        await original(self, tm)
        if self._decision is not None:
            seen.append((self, tm, dict(self._decision)))

    monkeypatch.setattr(LightGBM30mStrategy, "on_bar", recorded)
    return seen


async def _run_real_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    scratch = tmp_path / "market"
    scratch.mkdir(parents=True, exist_ok=True)
    daily, minutes, calendar_path, stock_path = _frozen_market(scratch)
    seen = _record_decisions(monkeypatch)
    monkeypatch.setattr(
        "quantide.strategies.example.lightgbm_30m.MinuteRankModel", _LimitDistanceModel
    )
    _LimitDistanceModel.scored = []
    previous_db_path = db.db_path
    captured: dict[str, Any] = {"seen": seen}

    with offline_market(daily, minutes, calendar_path, stock_path, scratch):
        db.init(tmp_path / "bt.db")
        try:
            await BacktestRunner().run(
                LightGBM30mStrategy,
                dict(CONFIG),
                start_date=DAY,
                end_date=DAY,
                frame_type=FrameType.MIN30,
                initial_cash=1_000_000,
                portfolio_id=PORTFOLIO_ID,
                db_path=str(tmp_path / "bt.db"),
            )
            if seen:
                strategy = seen[0][0]
                captured["strategy"] = strategy
                captured["loaded"] = strategy.load_pool_bars(
                    SLOT_1500, include_forming_bar=False, data_bar=SLOT_1500
                )
                captured["panel"] = strategy._panel
                captured["orders"] = db.orders_all(PORTFOLIO_ID)
                captured["trades"] = db.trades_all(PORTFOLIO_ID)
        finally:
            db.close()
            if previous_db_path:
                db.init(previous_db_path)
    return captured


@pytest.mark.asyncio
async def test_builtin_30m_strategy_fills_the_final_close_through_the_real_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exact built-in class is admitted only by the trusted backtest entry."""
    captured = await _run_real_entry(tmp_path, monkeypatch)
    seen = captured["seen"]

    # The strategy received ONE trusted plan from the entry and used it.
    assert seen, "the built-in strategy never published a decision"
    strategy = captured["strategy"]
    assert type(strategy) is LightGBM30mStrategy
    assert strategy.execution.mode == "cheat_on_close"
    assert strategy.execution.lead_minutes == 3
    assert strategy.execution.decision_time == (14, 57)

    # Only the final 15:00 boundary decides, reading the *final* close.
    decisions = [(tm.replace(tzinfo=None), payload) for _, tm, payload in seen]
    assert all(tm == SLOT_1500 for tm, _ in decisions), "an earlier slot must not decide"
    final = decisions[-1][1]
    assert final["data_source"] == "final_close"
    assert final["data_cutoff"] == SLOT_1500.isoformat()
    assert final["targets"] == [ASSET_B]

    # The deterministic model scored only the final 15:00 cross-section.
    assert _LimitDistanceModel.scored
    last = _LimitDistanceModel.scored[-1]
    assert last["slot"].replace(tzinfo=None) == SLOT_1500
    assert last["assets"] == sorted([ASSET_A, ASSET_B])

    # The strategy's real data view carries the final closes, not forming quotes.
    loaded = captured["loaded"]
    assert loaded.height
    closes = {
        row["asset"]: float(row["close"])
        for row in loaded.filter(
            (pl.col("date") == SLOT_1500) & pl.col("asset").is_in([ASSET_A, ASSET_B])
        ).iter_rows(named=True)
    }
    assert closes == {
        ASSET_A: pytest.approx(A_FINAL, abs=1e-12, rel=0),
        ASSET_B: pytest.approx(B_FINAL, abs=1e-12, rel=0),
    }
    assert A_FORMING not in closes.values()
    assert B_FORMING not in closes.values()

    panel = captured["panel"]
    assert panel is not None
    final_slot = panel.filter(pl.col("date") == SLOT_1500)
    for asset, final_close, forming in (
        (ASSET_A, A_FINAL, A_FORMING),
        (ASSET_B, B_FINAL, B_FORMING),
    ):
        first_open = float(
            loaded.filter(
                (pl.col("asset") == asset) & (pl.col("date") == dt.datetime(2024, 1, 2, 10, 0))
            )["open"][0]
        )
        value = final_slot.filter(pl.col("asset") == asset)["m30_open_return"][0]
        assert value == pytest.approx(final_close / first_open - 1.0)
        assert value != pytest.approx(forming / first_open - 1.0)

    # One real order and one real fill at the 15:00 close.
    orders = captured["orders"]
    trades = captured["trades"]
    assert orders.height == 1
    assert trades.height == 1
    order = orders.row(0, named=True)
    trade = trades.row(0, named=True)
    assert order["asset"] == ASSET_B
    assert order["tm"].replace(tzinfo=None) == SLOT_1500
    assert trade["asset"] == ASSET_B
    assert trade["price"] == pytest.approx(B_FINAL, abs=1e-12, rel=0)
    assert trade["tm"].replace(tzinfo=None) == SLOT_1500
    assert trade["shares"] == pytest.approx(order["shares"])


def test_public_resolver_still_refuses_the_builtin_30m_close_plan() -> None:
    """The trusted entry is a separate capability; the shared guard is intact."""
    with pytest.raises(ValueError, match=UNSUPPORTED):
        resolve_execution(dict(CONFIG), LightGBM30mStrategy)


def test_trusted_entry_admits_only_the_exact_builtin_object() -> None:
    """The internal entry resolves the plan; subclass and rule 30m stay refused."""
    from quantide.strategies.templates.rule_30m import Rule30mStrategy

    plan = resolve_backtest_execution(dict(CONFIG), LightGBM30mStrategy, "30m")
    assert plan.mode == "cheat_on_close"
    assert plan.lead_minutes == 3
    assert plan.decision_time == (14, 57)
    assert plan.queued is False

    class _Subclass(LightGBM30mStrategy):
        pass

    with pytest.raises(ValueError, match=UNSUPPORTED):
        resolve_backtest_execution(dict(CONFIG), _Subclass, "30m")
    with pytest.raises(ValueError, match=UNSUPPORTED):
        resolve_backtest_execution(dict(CONFIG), Rule30mStrategy, "30m")


def test_unverified_30m_subclass_stays_refused_at_the_backtest_entry() -> None:
    class _Unverified(LightGBM30mStrategy):
        pass

    with pytest.raises(ValueError, match=UNSUPPORTED):
        BacktestRunner()._normalized_run_config(_Unverified, dict(CONFIG), FrameType.MIN30)


def test_class_name_and_config_spoofing_cannot_admit() -> None:
    """A same-named class and a config flag must not impersonate the built-in."""
    spoof = type("LightGBM30mStrategy", (BaseStrategy,), {"BAR_INTERVAL": "30m"})
    spoofed_config = {
        **CONFIG,
        "bar_interval": "30m",
        "strategy_id": "LightGBM30mStrategy",
        "strategy_class": "LightGBM30mStrategy",
    }
    with pytest.raises(ValueError, match=UNSUPPORTED):
        BacktestRunner()._normalized_run_config(spoof, spoofed_config, FrameType.MIN30)


@pytest.mark.parametrize("lead", [1, 3, 29])
def test_paper_gate_admits_the_builtin_30m_close_plan(lead: int) -> None:
    config = {**CONFIG, "cheat_on_close_lead_minutes": lead}
    gap = paper_execution_gap(LightGBM30mStrategy, config)
    assert gap is None, gap


def test_paper_gate_still_refuses_unverified_30m_close_plan() -> None:
    class Unverified30mStrategy(LightGBM30mStrategy):
        pass

    gap = paper_execution_gap(Unverified30mStrategy, dict(CONFIG))
    assert gap is not None
    assert UNSUPPORTED in gap


def test_next_open_is_unchanged_for_the_builtin_strategy() -> None:
    plan = resolve_execution({"fill_mode": "next_open"}, LightGBM30mStrategy)
    assert plan.mode == "next_open"
    assert plan.decision_time == (9, 30)

    config = {**CONFIG, "fill_mode": "next_open"}
    config.pop("cheat_on_close_lead_minutes", None)
    assert (
        BacktestRunner()._normalized_run_config(LightGBM30mStrategy, config, FrameType.MIN30)
        == config
    )


def test_trusted_entry_leaves_other_intervals_on_the_public_resolver() -> None:
    """1d/1M close plans are unchanged: the trusted branch is 30m-only."""
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy
    from quantide.strategies.example.lightgbm_1m import LightGBM1MStrategy

    config = {"fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": 3}
    for strategy_cls in (LightGBM1DStrategy, LightGBM1MStrategy):
        public = resolve_execution(config, strategy_cls)
        trusted = resolve_backtest_execution(config, strategy_cls, strategy_cls.BAR_INTERVAL)
        assert trusted == public
        assert trusted.mode == "cheat_on_close"


def test_trusted_entry_survives_a_module_reload() -> None:
    """A discovery reload keeps the same class provenance; a copy elsewhere does not."""
    builtin = LightGBM30mStrategy
    reloaded = type(
        builtin.__name__,
        (BaseStrategy,),
        {
            "__module__": builtin.__module__,
            "__qualname__": builtin.__qualname__,
            "__init__": builtin.__dict__["__init__"],
            "BAR_INTERVAL": "30m",
        },
    )
    plan = resolve_backtest_execution(dict(CONFIG), reloaded, "30m")
    assert plan.mode == "cheat_on_close"

    impostor = type(
        "LightGBM30mStrategy",
        (BaseStrategy,),
        {
            "__module__": "quantide.strategies.example.lightgbm_30m",
            "__qualname__": "LightGBM30mStrategy",
            "BAR_INTERVAL": "30m",
        },
    )
    with pytest.raises(ValueError, match=UNSUPPORTED):
        resolve_backtest_execution(dict(CONFIG), impostor, "30m")


@pytest.mark.asyncio
async def test_one_validated_plan_reaches_construction_and_frame_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entry resolves once and passes the same object to both ends."""
    original = BacktestRunner._run_clock_frames
    observed: list[Any] = []

    async def recording(self: BacktestRunner, *args: Any, **kwargs: Any) -> None:
        observed.append(kwargs.get("plan"))
        await original(self, *args, **kwargs)

    monkeypatch.setattr(BacktestRunner, "_run_clock_frames", recording)
    captured = await _run_real_entry(tmp_path, monkeypatch)
    strategy = captured["strategy"]

    assert observed, "the frame replay never received a plan"
    assert observed[-1] is strategy.execution


@pytest.mark.asyncio
async def test_explicit_lead_outside_the_last_slot_is_rejected() -> None:
    config = {**CONFIG, "cheat_on_close_lead_minutes": 30}
    with pytest.raises(ValueError, match="1..29"):
        await BacktestRunner().run(
            LightGBM30mStrategy,
            config,
            start_date=DAY,
            end_date=DAY,
            frame_type=FrameType.MIN30,
        )
