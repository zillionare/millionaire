"""Strategy wind tunnel S1–S5, fingerprint staleness and the simulation gate."""

from __future__ import annotations

import datetime as dt

import pytest

from quantide.service.strategy_wind_tunnel import (
    SimulationGateError,
    Status,
    StrategyDeclaration,
    TunnelInputs,
    TunnelScope,
    badge_for,
    compose_status,
    declaration_from_class,
    evaluate_strategy,
    may_enter_paper,
    require_paper_eligible,
    strategy_fingerprint,
    unverified_report,
)

START = dt.date(2024, 1, 2)
END = dt.date(2024, 3, 29)


def _declaration(**overrides) -> StrategyDeclaration:
    payload = {
        "strategy_id": "lightgbm_30m",
        "version": "1.0.0",
        "display_name": "30 分钟机器学习",
        "bar_interval": "30m",
        "params": {"top_k": 3},
        "required_datasets": ("bars:1d", "bars:30m"),
        "source": "def on_bar(self, tm): pass",
    }
    payload.update(overrides)
    return StrategyDeclaration(**payload)


def _inputs(**overrides) -> TunnelInputs:
    base = {
        "smoke": lambda start, end: {"trades": 12},
        "future": lambda cutoff: {"changed": False},
        "account": lambda: {"oversold": 0, "cash_conserved": True},
        "rerun": lambda: {"equity": [1.0, 1.01]},
        "cutoffs": (dt.date(2024, 2, 1), dt.date(2024, 3, 1)),
    }
    base.update(overrides)
    return TunnelInputs(**base)


def _scope(**overrides) -> TunnelScope:
    payload = {"start": START, "end": END, "preset_id": "p1", "data_hash": "d"}
    payload.update(overrides)
    return TunnelScope(**payload)


def _evaluate(declaration=None, inputs=None, scope=None):
    return evaluate_strategy(
        declaration=declaration or _declaration(),
        inputs=inputs or _inputs(),
        scope=scope or _scope(),
    )


def test_clean_strategy_is_pass():
    report = _evaluate()
    assert report.status is Status.PASS
    assert report.first_difference is None


def test_incomplete_declaration_is_fail():
    report = _evaluate(_declaration(version=""))
    assert report.status is Status.FAIL
    assert "VERSION" in report.checks[0].message


def test_invalid_interval_is_fail():
    report = _evaluate(_declaration(bar_interval="5m"))
    assert report.status is Status.FAIL


def test_unknown_required_dataset_is_fail():
    report = _evaluate(_declaration(required_datasets=("bars:1h",)))
    assert report.status is Status.FAIL


@pytest.mark.parametrize(
    "source",
    [
        "import requests\nrequests.get('http://x')",
        "import time\ntime.time()",
        "self.get_bars(include_forming_bar=True)",
        "open('/etc/passwd')",
    ],
)
def test_forbidden_source_patterns_are_fail(source):
    report = _evaluate(_declaration(source=source))
    assert report.status is Status.FAIL


@pytest.mark.parametrize("counts", [{}, {"orders": 2, "signals": 3}])
def test_zero_trade_smoke_is_inconclusive(counts):
    outcome = {"trades": 0, **counts}
    report = _evaluate(inputs=_inputs(smoke=lambda start, end: outcome))
    assert report.status is Status.INCONCLUSIVE
    smoke = next(check for check in report.checks if check.check_id == "S2.smoke")
    assert smoke.details == outcome


def test_partial_sample_cannot_pass_on_trades_in_covered_subset():
    outcome = {"trades": 2, "missing_assets": ["999999.SZ"]}
    report = _evaluate(inputs=_inputs(smoke=lambda start, end: outcome))
    smoke = next(check for check in report.checks if check.check_id == "S2.smoke")
    assert report.status is Status.INCONCLUSIVE
    assert smoke.details == outcome
    assert "999999.SZ" in smoke.message and "零成交" not in smoke.message


def test_smoke_exception_is_fail():
    def boom(start, end):
        raise RuntimeError("engine exploded")

    report = _evaluate(inputs=_inputs(smoke=boom))
    assert report.status is Status.FAIL


def test_future_change_is_fail_with_first_difference():
    report = _evaluate(
        inputs=_inputs(
            future=lambda cutoff: {
                "changed": True,
                "first_difference": {"cutoff": cutoff.isoformat(), "field": "signal"},
            }
        )
    )
    assert report.status is Status.FAIL
    assert report.first_difference is not None


def test_oversold_is_fail():
    report = _evaluate(inputs=_inputs(account=lambda: {"oversold": 2, "cash_conserved": True}))
    assert report.status is Status.FAIL
    assert "可卖数量" in report.checks[3].message


def test_cash_not_conserved_is_fail():
    report = _evaluate(inputs=_inputs(account=lambda: {"oversold": 0, "cash_conserved": False}))
    assert report.status is Status.FAIL


def test_nondeterministic_rerun_is_fail():
    counter = {"n": 0}

    def rerun():
        counter["n"] += 1
        return {"equity": [counter["n"]]}

    report = _evaluate(inputs=_inputs(rerun=rerun))
    assert report.status is Status.FAIL


def test_missing_inputs_are_inconclusive_not_pass():
    report = _evaluate(inputs=TunnelInputs())
    assert report.status is Status.INCONCLUSIVE


def test_compose_prefers_fail_over_inconclusive():
    from quantide.service.strategy_wind_tunnel import StrategyCheck

    checks = [
        StrategyCheck("S1.contract", True, Status.PASS),
        StrategyCheck("S2.smoke", True, Status.FAIL),
        StrategyCheck("S3.future", True, Status.NOT_APPLICABLE),
    ]
    assert compose_status(checks) is Status.FAIL


def test_compose_empty_is_inconclusive():
    assert compose_status([]) is Status.INCONCLUSIVE


def test_fingerprint_changes_with_preset_range_and_features():
    base = dict(
        declaration=_declaration(),
        preset_id="p1",
        start=START.isoformat(),
        end=END.isoformat(),
        data_hash="d",
        feature_ids=("f1",),
    )
    assert strategy_fingerprint(**base) == strategy_fingerprint(**base)
    assert strategy_fingerprint(**base) != strategy_fingerprint(**{**base, "preset_id": "p2"})
    assert strategy_fingerprint(**base) != strategy_fingerprint(**{**base, "feature_ids": ("f2",)})
    assert strategy_fingerprint(**base) != strategy_fingerprint(**{**base, "data_hash": "e"})
    assert strategy_fingerprint(**base) != strategy_fingerprint(
        **{**base, "label_spec": {"kind": "return"}}
    )


def test_badge_is_stale_when_fingerprint_moves():
    report = _evaluate()
    assert badge_for(report, current_fingerprint=report.fingerprint) is Status.PASS
    assert badge_for(report, current_fingerprint="different") is Status.STALE


def test_badge_is_unverified_without_a_report():
    assert badge_for(None, current_fingerprint="x") is Status.UNVERIFIED


@pytest.mark.parametrize("badge", [Status.FAIL, Status.INCONCLUSIVE, Status.STALE, Status.UNVERIFIED])
def test_simulation_gate_blocks_every_non_pass(badge):
    assert may_enter_paper(badge) is False
    with pytest.raises(SimulationGateError, match="PASS"):
        require_paper_eligible("lightgbm_30m", badge)


def test_simulation_gate_allows_pass():
    assert may_enter_paper(Status.PASS) is True
    require_paper_eligible("lightgbm_30m", Status.PASS)


def test_unverified_report_has_no_run_or_time():
    report = unverified_report("lightgbm_30m")
    assert report.status is Status.UNVERIFIED
    assert report.run_id is None
    assert report.generated_at is None


def test_declaration_from_live_class_reads_attributes():
    from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy

    declaration = declaration_from_class(LightGBM30mStrategy)
    assert declaration.strategy_id == "LightGBM30mStrategy"
    assert declaration.bar_interval == "30m"
    assert declaration.source


def test_builtin_strategies_pass_s1():
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy
    from quantide.strategies.example.lightgbm_1m import LightGBM1MStrategy
    from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy

    for strategy in (LightGBM1DStrategy, LightGBM30mStrategy, LightGBM1MStrategy):
        declaration = declaration_from_class(strategy)
        report = evaluate_strategy(
            declaration=declaration,
            inputs=TunnelInputs(),
            scope=_scope(),
        )
        assert report.checks[0].status is Status.PASS, report.checks[0].message
