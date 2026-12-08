"""Qualification wiring: CLI, execution gate, restart restore and web badge.

These pairs prove the qualification gate is *separate* from the run verdict at
every surface that reads it: the CLI lists and checks it, the paper deploy and
restart paths re-check it, and the web badges show both without merging them.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fasthtml.common import Div

from quantide.config.paths import set_app_config_dir_override
from quantide.data.datasets.wind_tunnel import Status
from quantide.service.strategy_qualification import (
    RELEASE_QUALIFIED,
    qualification_for,
)
from quantide.service.strategy_reports import record_report
from quantide.service.strategy_wind_tunnel import (
    SimulationGateError,
    StrategyCheck,
    StrategyWindTunnelReport,
)
from quantide.strategies.templates.rule_rotation import RuleRotationStrategy


@pytest.fixture(autouse=True)
def isolated_store(tmp_path):
    previous = set_app_config_dir_override(tmp_path / "cfg")
    yield tmp_path / "cfg"
    set_app_config_dir_override(previous)


def _run(argv, capsys):
    import quantide.cli as cli

    code = cli.main(argv)
    return json.loads(capsys.readouterr().out), code


# ------------------------------------------------------------------------ CLI


def test_cli_list_reports_release_qualified_builtins(capsys):
    payload, code = _run(["strategy", "list", "--json"], capsys)
    assert code == 0
    by_id = {item["strategy_id"]: item for item in payload["data"]["strategies"]}
    entry = by_id["LightGBM1DStrategy"]
    assert entry["qualification"] == RELEASE_QUALIFIED
    assert entry["qualified"] is True
    assert entry["qualification_source"] == "release"


def test_cli_qualify_reported_and_exit_zero_for_release_builtin(capsys):
    payload, code = _run(["strategy", "qualify", "LightGBM1DStrategy", "--json"], capsys)
    assert code == 0
    assert payload["status"] == RELEASE_QUALIFIED
    assert payload["data"]["qualified"] is True
    assert payload["fingerprints"]["qualification_fingerprint"]


def test_cli_qualify_unknown_strategy_is_contract_error(capsys):
    payload, code = _run(["strategy", "qualify", "NoSuchStrategy", "--json"], capsys)
    assert code == 2
    assert payload["ok"] is False


# --------------------------------------------------------------- execution gate


def _record_pass_for_rule_rotation() -> str:
    verdict = qualification_for(RuleRotationStrategy, config={})
    record_report(
        StrategyWindTunnelReport(
            run_id="wt-qual-gate",
            strategy_id="RuleRotationStrategy",
            preset_id=None,
            start="2024-01-02",
            end="2024-03-29",
            fingerprint="run-fp",
            status=Status.PASS,
            checks=(StrategyCheck("S1.contract", True, Status.PASS),),
            first_difference=None,
            generated_at="2026-12-09T00:00:00+00:00",
            data_hash="local-daily:seed",
            qualification_fingerprint=verdict.fingerprint,
        )
    )
    return verdict.fingerprint


def test_require_implementation_qualified_release_builtin_passes():
    from quantide.service.strategy_gate import require_implementation_qualified
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

    require_implementation_qualified(LightGBM1DStrategy, {})


def test_require_implementation_qualified_blocks_fail(monkeypatch):
    from quantide.service.strategy_gate import require_implementation_qualified

    fingerprint = qualification_for(RuleRotationStrategy, config={}).fingerprint
    record_report(
        StrategyWindTunnelReport(
            run_id="wt-qual-fail",
            strategy_id="RuleRotationStrategy",
            preset_id=None,
            start="2024-01-02",
            end="2024-03-29",
            fingerprint="run-fp",
            status=Status.FAIL,
            checks=(StrategyCheck("S1.contract", True, Status.FAIL),),
            first_difference=None,
            generated_at="2026-12-09T00:00:00+00:00",
            data_hash="local-daily:seed",
            qualification_fingerprint=fingerprint,
        )
    )
    with pytest.raises(SimulationGateError, match="资格"):
        require_implementation_qualified(RuleRotationStrategy, {})


def test_paper_gate_requires_both_qualification_and_run_pass(monkeypatch):
    """Qualification alone never clears deploy: the exact run verdict is separate."""
    from quantide.service import strategy_gate as sg
    from quantide.service.runtime_models import BacktestRun

    run = BacktestRun(
        runtime_id="backtest:bt-1",
        portfolio_id="bt-1",
        strategy_name="RuleRotationStrategy",
        config={},
        interval="1d",
        start_date="2024-01-02",
        end_date="2024-03-29",
        initial_cash=1_000_000.0,
        status="finished",
    )
    monkeypatch.setattr(sg, "resolve_strategy", lambda _name: RuleRotationStrategy)
    monkeypatch.setattr(
        sg,
        "require_paper_gate",
        lambda *_a, **_k: (_ for _ in ()).throw(SimulationGateError("执行门禁未通过")),
    )
    _record_pass_for_rule_rotation()
    with pytest.raises(SimulationGateError, match="执行门禁"):
        sg.require_backtest_paper_gate(run, run.config)


def test_paper_gate_blocks_unqualified_implementation_before_run_verdict(monkeypatch):
    from quantide.service import strategy_gate as sg
    from quantide.service.runtime_models import BacktestRun

    class _UserRule(RuleRotationStrategy):
        """User-authored strategy: not the shipped class, so never release-qualified."""

        STRATEGY_ID = "UserRuleStrategy"

        @staticmethod
        def default_config() -> dict:
            return {}

    run = BacktestRun(
        runtime_id="backtest:bt-2",
        portfolio_id="bt-2",
        strategy_name="UserRuleStrategy",
        config={},
        interval="1d",
        start_date="2024-01-02",
        end_date="2024-03-29",
        initial_cash=1_000_000.0,
        status="finished",
    )
    monkeypatch.setattr(sg, "resolve_strategy", lambda _name: _UserRule)
    called = {"run_gate": False}

    def _gate(*_a, **_k):
        called["run_gate"] = True
        return SimpleNamespace(badge=Status.PASS)

    monkeypatch.setattr(sg, "require_paper_gate", _gate)
    # No qualification report at all -> implementation not qualified.
    with pytest.raises(SimulationGateError, match="资格"):
        sg.require_backtest_paper_gate(run, run.config)
    assert called["run_gate"] is False


# ------------------------------------------------------------------- restart


def test_restart_gate_rechecks_qualification(monkeypatch):
    """A source change blocks restart even when the persisted run pointer resolves."""
    from quantide.service.runtime_state import _verify_deployed_gate_fast

    def _fail(_name: str, _config: dict) -> None:
        raise SimulationGateError("策略实现的资格已变化")

    monkeypatch.setattr("quantide.service.runtime_state._verify_restart_qualification", _fail)
    with pytest.raises(SimulationGateError, match="资格"):
        _verify_deployed_gate_fast(
            strategy_name="RuleRotationStrategy",
            config={},
            gate_fingerprint="fp",
            gate_snapshot={
                "fingerprint": "fp",
                "start": "2024-01-02",
                "end": "2024-03-29",
                "data_hash": "local-daily:seed",
            },
        )


def test_restart_qualification_runs_before_run_report_lookup(monkeypatch):
    from quantide.service.runtime_state import _verify_deployed_gate_fast

    order: list[str] = []
    monkeypatch.setattr(
        "quantide.service.runtime_state._verify_restart_qualification",
        lambda *_a: order.append("qualification"),
    )

    def _compute(*_a, **_k):
        order.append("run_identity")
        return ("live-fp", "RuleRotationStrategy", None, "local-daily:seed", "a|b")

    monkeypatch.setattr("quantide.service.runtime_state._compute_live_gate_fingerprint", _compute)
    monkeypatch.setattr(
        "quantide.service.strategy_reports.load_report",
        lambda *_a, **_k: (_ for _ in ()).throw(SimulationGateError("缺少 PASS")),
    )
    with pytest.raises(SimulationGateError):
        _verify_deployed_gate_fast(
            strategy_name="RuleRotationStrategy",
            config={},
            gate_fingerprint="live-fp",
            gate_snapshot={"start": "2024-01-02", "end": "2024-03-29", "data_hash": "x"},
        )
    assert order == ["qualification", "run_identity"]


# ------------------------------------------------------------------------ web


def test_strategy_detail_shows_qualification_badge(monkeypatch):
    from quantide.web.pages import strategy as strategy_page

    html = str(Div(strategy_page._detail_qualification_card("RuleRotationStrategy", RuleRotationStrategy)))
    assert "实现资格" in html
    assert "strategy_qualification_badge_RuleRotationStrategy" in html
    assert "RELEASE_QUALIFIED" in html


def test_strategy_detail_qualification_survives_badge_error(monkeypatch):
    from quantide.web.pages import strategy as strategy_page

    def _boom(*_a, **_k):
        raise RuntimeError("identity unavailable")

    monkeypatch.setattr(
        "quantide.service.strategy_qualification.qualification_for", _boom
    )
    html = str(Div(strategy_page._detail_qualification_card("X", RuleRotationStrategy)))
    assert "无法核对实现资格" in html
    assert "identity unavailable" in html


def test_backtest_report_renders_qualification_next_to_the_gate(monkeypatch):
    from quantide.data.datasets.wind_tunnel import Status as WStatus
    from quantide.web.pages import strategy_report_views

    run = SimpleNamespace(
        strategy_name="RuleRotationStrategy",
        config={},
        preset_id=None,
        start_date="2024-01-02",
        end_date="2024-03-29",
        initial_cash=1_000_000.0,
        status="finished",
        error="",
    )
    monkeypatch.setattr(
        strategy_report_views.strategy_runtime_manager,
        "get_backtest_run_or_resolve",
        lambda _pid: run,
    )
    monkeypatch.setattr(strategy_report_views, "_current_gate_job", lambda _pid: None)
    monkeypatch.setattr("quantide.service.factor_presets.resolve_strategy", lambda _n: RuleRotationStrategy)
    monkeypatch.setattr(
        "quantide.service.strategy_gate.backtest_gate_badge",
        lambda *_a, **_k: SimpleNamespace(badge=WStatus.UNVERIFIED, reason="尚未通过风洞"),
    )
    html = str(Div(strategy_report_views._report_strategy_gate("bt-qual")))
    # The execution gate badge and the implementation qualification are both shown.
    assert "策略风洞（仿真门禁）" in html
    assert "UNVERIFIED" in html
    assert "实现资格" in html
    assert "RELEASE_QUALIFIED" in html
