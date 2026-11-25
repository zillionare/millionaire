"""S2–S5 against the real backtest engine: PASS, oversell FAIL and determinism."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import shutil

import pytest

from quantide.core.strategy import BaseStrategy
from quantide.service.strategy_engine import build_bundle, execute, sample_root
from quantide.service.strategy_wind_tunnel import (
    Status,
    TunnelInputs,
    TunnelScope,
    declaration_from_class,
    evaluate_strategy,
    real_engine_inputs,
)


class _T1CorrectStrategy(BaseStrategy):
    """Buy once, sell only what T+1 has unlocked; never oversell."""

    STRATEGY_ID = "T1CorrectStrategy"
    VERSION = "1.0.0"
    DISPLAY_NAME = "T+1 正确示例"
    BAR_INTERVAL = "30m"
    PARAMS = {"symbols": ["000001.SZ"], "invest": 100_000, "fill_mode": "next_open"}

    @staticmethod
    def default_config() -> dict:
        return dict(_T1CorrectStrategy.PARAMS)

    async def on_bar(self, tm: dt.datetime) -> None:
        position = self.broker.positions.get("000001.SZ")
        if position is None:
            await self.broker.buy_amount("000001.SZ", 100_000, price=0, order_time=tm)
            return
        available = int(getattr(position, "avail", 0) or 0)
        if available > 0:
            await self.broker.sell("000001.SZ", available, price=0, order_time=tm)


class _T1ViolatingStrategy(BaseStrategy):
    """Sell the whole holding every bar, ignoring fill-time availability."""

    STRATEGY_ID = "T1ViolatingStrategy"
    VERSION = "1.0.0"
    DISPLAY_NAME = "T+1 违规示例"
    BAR_INTERVAL = "30m"
    PARAMS = {"symbols": ["000001.SZ"], "invest": 100_000, "fill_mode": "next_open"}

    @staticmethod
    def default_config() -> dict:
        return dict(_T1ViolatingStrategy.PARAMS)

    async def on_bar(self, tm: dt.datetime) -> None:
        position = self.broker.positions.get("000001.SZ")
        if position is None:
            await self.broker.buy_amount("000001.SZ", 100_000, price=0, order_time=tm)
            return
        # Deliberately wrong: request the held quantity, not the sellable one.
        await self.broker.sell("000001.SZ", int(position.shares), price=0, order_time=tm)


def _run_tunnel(strategy_class: type, config: dict) -> object:
    bundle = build_bundle(strategy_class, config=config, interval="30m", sessions=8)
    declaration = declaration_from_class(strategy_class)
    inputs = TunnelInputs(
        smoke=lambda start, end: bundle.smoke(),
        future=bundle.future,
        account=bundle.account,
        rerun=bundle.rerun,
        cutoffs=bundle.cutoffs,
    )
    scope = TunnelScope(start=bundle.start, end=bundle.end, data_hash="fixture")
    return evaluate_strategy(declaration=declaration, inputs=inputs, scope=scope)


def test_correct_t_plus_one_strategy_passes_every_check():
    report = _run_tunnel(_T1CorrectStrategy, {"symbols": ["000001.SZ"]})
    checks = {check.check_id: check.status for check in report.checks}
    assert checks["S2.smoke"] is Status.PASS
    assert checks["S3.future"] is Status.PASS
    assert checks["S4.account"] is Status.PASS
    assert checks["S5.determinism"] is Status.PASS
    assert report.status is Status.PASS


def test_overselling_at_fill_time_fails_the_account_check():
    report = _run_tunnel(_T1ViolatingStrategy, {"symbols": ["000001.SZ"]})
    account = next(check for check in report.checks if check.check_id == "S4.account")
    assert account.status is Status.FAIL
    assert account.first_difference["kind"] == "oversell_at_fill"
    assert report.status is Status.FAIL


def test_engine_evidence_is_reproducible():
    bundle = build_bundle(_T1CorrectStrategy, config={"symbols": ["000001.SZ"]}, interval="30m")
    first = execute(bundle.request)
    second = execute(bundle.request)
    assert first.error == second.error == ""
    assert first.digest() == second.digest()
    assert first.trade_count > 0


def test_real_engine_inputs_wire_every_runner():
    inputs, scope = real_engine_inputs(_T1CorrectStrategy, config={"symbols": ["000001.SZ"]})
    assert scope.start <= scope.end
    assert inputs.smoke is not None
    assert inputs.future is not None
    assert inputs.account is not None
    assert inputs.rerun is not None
    assert inputs.cutoffs
    outcome = asyncio.run(_smoke(inputs))
    assert outcome["trades"] > 0


async def _smoke(inputs: TunnelInputs) -> dict:
    assert inputs.smoke is not None
    return inputs.smoke(dt.date(2024, 1, 2), dt.date(2024, 1, 10))


@pytest.mark.parametrize("interval", ["30m"])
def test_bundle_window_matches_the_sample(interval):
    bundle = build_bundle(_T1CorrectStrategy, interval=interval)
    assert bundle.start.year == 2024
    assert bundle.cutoffs


def test_data_hash_binds_the_sample_content(tmp_path):
    from quantide.service.strategy_wind_tunnel import sample_data_hash

    baseline = sample_data_hash()
    assert baseline and not baseline.startswith("unavailable")

    root = tmp_path / "samples"
    shutil.copytree(sample_root(), root)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    first = next(iter(manifest["datasets"].values()))
    first["sha256"] = "0" * 64
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert sample_data_hash(root) != baseline


@pytest.mark.parametrize(
    ("module", "attribute"),
    [
        ("quantide.strategies.example.lightgbm_1d", "LightGBM1DStrategy"),
        ("quantide.strategies.example.lightgbm_30m", "LightGBM30mStrategy"),
    ],
)
def test_every_builtin_ml_strategy_passes_the_real_tunnel(module, attribute):
    import importlib

    strategy_class = getattr(importlib.import_module(module), attribute)
    report = _run_sample_tunnel(strategy_class)
    statuses = {check.check_id: check.status for check in report.checks}
    assert statuses["S2.smoke"] is Status.PASS, report.first_difference
    assert statuses["S4.account"] is Status.PASS
    assert report.status is Status.PASS, [check.as_dict() for check in report.checks]


def test_the_monthly_ml_strategy_is_inconclusive_on_the_sample_market():
    """The sample market cannot fill the default 1M pool, so S2 must not pass.

    ``600519.SH`` trades near ¥1,600 on the sample, so one lot costs more than
    the strategy's ¥100,000 per-name budget: ``buy_amount`` floors to zero
    shares and every month's ``next_open`` intent stays pending.  The documented
    1M contract makes an unexecuted intent ``INCONCLUSIVE`` rather than a pass on
    a decision whose fill could not be observed, so the real evidence path for
    this strategy is the signed local market, not the sample set.
    """
    from quantide.strategies.example.lightgbm_1m import LightGBM1MStrategy

    report = _run_sample_tunnel(LightGBM1MStrategy)
    smoke = next(check for check in report.checks if check.check_id == "S2.smoke")

    assert smoke.status is Status.INCONCLUSIVE
    assert "月线 next_open 意图未执行" in smoke.message
    assert report.status is Status.INCONCLUSIVE, [check.as_dict() for check in report.checks]


def _run_sample_tunnel(strategy_class: type):
    bundle = build_bundle(strategy_class)
    declaration = declaration_from_class(strategy_class)
    inputs = TunnelInputs(
        smoke=lambda start, end: bundle.smoke(),
        future=bundle.future,
        account=bundle.account,
        rerun=bundle.rerun,
        cutoffs=bundle.cutoffs,
    )
    scope = TunnelScope(start=bundle.start, end=bundle.end, data_hash="fixture")
    return evaluate_strategy(declaration=declaration, inputs=inputs, scope=scope)
