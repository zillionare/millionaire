"""Strategy CLI: list, init, check envelopes and the generated template files."""

from __future__ import annotations

import ast
import datetime as dt
import json
from dataclasses import replace
from pathlib import Path

import pytest

import quantide.cli as cli
from quantide.config.paths import set_app_config_dir_override
from quantide.service.strategy_wind_tunnel import (
    Status,
    TunnelInputs,
    TunnelScope,
    declaration_from_class,
    evaluate_strategy,
)
from quantide.strategies.templates import TEMPLATE_NAMES, template_source
from quantide.strategies.templates.rule_30m import Rule30mStrategy
from quantide.strategies.templates.rule_rotation import RuleRotationStrategy
from quantide.strategies.templates.scaffold import class_name_for


@pytest.fixture
def config_home(tmp_path):
    previous = set_app_config_dir_override(tmp_path)
    (tmp_path / "strategies").mkdir(parents=True, exist_ok=True)
    yield tmp_path
    set_app_config_dir_override(previous)


def _run(capsys, argv: list[str]) -> tuple[dict, int]:
    code = cli.main(argv)
    captured = capsys.readouterr()
    return json.loads(captured.out), code


def test_template_names_cover_the_six_templates():
    assert set(TEMPLATE_NAMES) == {
        "rule_30m",
        "rule_rotation",
        "lightgbm_1d",
        "lightgbm_30m",
        "lightgbm_1m",
        "monthly_ma",
    }


def test_class_name_conversion():
    assert class_name_for("my_breakout") == "MyBreakout"
    assert class_name_for("rule-30m") == "Rule30m"
    assert class_name_for("") == "GeneratedStrategy"


@pytest.mark.parametrize("template", TEMPLATE_NAMES)
def test_every_template_renders_valid_python(template):
    source = template_source(template, "my_strategy")
    ast.parse(source)
    assert "class MyStrategy" in source
    assert "include_forming_bar" in source or "built-in" in source


def test_rule_templates_pass_s1_unchanged():
    for template in ("rule_30m", "rule_rotation"):
        source = template_source(template, "my_strategy")
        module = {}
        exec(compile(source, f"{template}.py", "exec"), module)
        strategy_class = next(
            value
            for value in module.values()
            if isinstance(value, type) and value.__name__ != "object"
        )
        declaration = declaration_from_class(strategy_class)
        # R-01: an exec'd class has no readable source file, so supply the known
        # template source directly (this test validates the template text).
        declaration = replace(declaration, source=source, source_resolved=True)
        report = evaluate_strategy(
            declaration=declaration,
            inputs=TunnelInputs(),
            scope=TunnelScope(start=dt.date(2024, 1, 2), end=dt.date(2024, 3, 29)),
        )
        assert report.checks[0].status is Status.PASS, report.checks[0].message


def test_rule_30m_declares_30m_and_datasets():
    assert Rule30mStrategy.BAR_INTERVAL == "30m"
    assert Rule30mStrategy.REQUIRED_DATASETS == ("bars:30m",)


def test_rule_rotation_declares_daily_and_core_datasets():
    assert RuleRotationStrategy.BAR_INTERVAL == "1d"
    assert "bars:1d" in RuleRotationStrategy.REQUIRED_DATASETS


def test_list_reports_every_strategy_as_unverified(config_home, capsys):
    payload, code = _run(capsys, ["strategy", "list", "--json"])
    assert code == 0
    ids = {item["strategy_id"] for item in payload["data"]["strategies"]}
    assert {"LightGBM1DStrategy", "LightGBM30mStrategy", "LightGBM1MStrategy"} <= ids
    assert all(item["badge"] == "UNVERIFIED" for item in payload["data"]["strategies"])


def test_list_reports_the_interval_of_each_lightgbm_strategy(config_home, capsys):
    """AC-5302: the three names come back with their own bar interval."""
    payload, code = _run(capsys, ["strategy", "list", "--json"])
    assert code == 0
    by_id = {item["strategy_id"]: item["bar_interval"] for item in payload["data"]["strategies"]}
    assert by_id["LightGBM1DStrategy"] == "1d"
    assert by_id["LightGBM30mStrategy"] == "30m"
    assert by_id["LightGBM1MStrategy"] == "1M"


def test_init_writes_a_file(config_home, capsys):
    payload, code = _run(
        capsys, ["strategy", "init", "my_breakout", "--template", "rule_30m", "--json"]
    )
    assert code == 0
    path = Path(payload["data"]["path"])
    assert path.exists()
    ast.parse(path.read_text(encoding="utf-8"))


def test_init_rejects_unknown_template(config_home, capsys):
    payload, code = _run(capsys, ["strategy", "init", "x_strategy", "--template", "nope", "--json"])
    assert code == 2
    assert payload["ok"] is False


def test_check_runs_the_real_engine_and_reports_every_check(config_home, capsys):
    payload, code = _run(capsys, ["strategy", "check", "LightGBM30mStrategy", "--json"])
    checks = {item["check_id"]: item["status"] for item in payload["data"]["checks"]}
    assert set(checks) == {"S1.contract", "S2.smoke", "S3.future", "S4.account", "S5.determinism"}
    assert checks["S2.smoke"] == "PASS"
    assert code == 0
    assert payload["status"] == "PASS"
    # The replay evidence is reported as offline sample.
    assert payload["data"]["evidence"] == "offline_sample"
    # Deploy eligibility is the implementation's qualification (release-qualified
    # built-in), which does not require this exact run's local-market evidence.
    assert payload["data"]["paper_eligible"] is True


def test_check_reports_engine_evidence_for_the_checked_range(config_home, capsys):
    payload, _ = _run(capsys, ["strategy", "check", "LightGBM30mStrategy", "--json"])
    data = payload["data"]
    assert data["start"] and data["end"]
    smoke = next(item for item in data["checks"] if item["check_id"] == "S2.smoke")
    assert smoke["details"]["trades"] > 0
    assert payload["data"]["qualification_fingerprint"]


def test_check_without_a_usable_market_still_reports_engine_gap(config_home, capsys, monkeypatch):
    from quantide.service import strategy_cli

    def unavailable(*args, **kwargs):
        raise RuntimeError("offline market unavailable")

    monkeypatch.setattr(strategy_cli, "real_engine_inputs", unavailable)
    payload, code = _run(capsys, ["strategy", "check", "LightGBM30mStrategy", "--json"])
    # The replay is INCONCLUSIVE, but deploy eligibility comes from the
    # implementation's qualification, not from that missing run evidence.
    assert code == 4
    assert payload["status"] == "INCONCLUSIVE"
    assert payload["data"]["paper_eligible"] is True


def test_check_unknown_strategy_is_contract_error(config_home, capsys):
    payload, code = _run(capsys, ["strategy", "check", "NoSuchStrategy", "--json"])
    assert code == 2


@pytest.mark.timeout(360)
def test_check_output_is_strict_json(config_home, capsys):
    payload, _ = _run(capsys, ["strategy", "check", "LightGBM1DStrategy", "--json"])
    text = json.dumps(payload, allow_nan=False)
    assert "NaN" not in text and "Infinity" not in text


def test_check_with_a_window_runs_the_local_market(config_home, capsys, monkeypatch):
    """A ranged check replays the local store and reports it as local evidence."""
    from quantide.data.datasets.wind_tunnel import Status
    from quantide.service import strategy_cli
    from quantide.service.strategy_gate import GateVerdict
    from quantide.service.strategy_wind_tunnel import (
        StrategyCheck,
        StrategyWindTunnelReport,
    )

    captured: dict = {}

    def fake_check(strategy_class, *, strategy_id, preset_id, start, end, data_home=None):
        captured.update(strategy_id=strategy_id, start=start, end=end)
        return StrategyWindTunnelReport(
            run_id="strategy-local",
            strategy_id=strategy_id,
            preset_id=preset_id,
            start=start.isoformat(),
            end=end.isoformat(),
            fingerprint="fp-local",
            status=Status.PASS,
            checks=(StrategyCheck("S2.smoke", True, Status.PASS),),
            first_difference=None,
            generated_at="2026-11-25T00:00:00+00:00",
            data_hash="local-daily:abc",
        )

    monkeypatch.setattr(strategy_cli, "run_class_check", fake_check)
    monkeypatch.setattr(
        "quantide.service.strategy_gate.current_verdict",
        lambda strategy_class, *, config, preset_id, start, end, data_home=None: GateVerdict(
            strategy_id="RuleRotationStrategy",
            preset_id=preset_id,
            start=start.isoformat(),
            end=end.isoformat(),
            badge=Status.PASS,
            reason="",
            fingerprint="fp-local",
            data_hash="local-daily:abc",
        ),
    )
    payload, code = _run(
        capsys,
        [
            "strategy",
            "check",
            "RuleRotationStrategy",
            "--start",
            "2024-06-03",
            "--end",
            "2024-08-30",
            "--json",
        ],
    )

    assert captured["start"] == dt.date(2024, 6, 3)
    assert payload["data"]["evidence"] == "local_market"
    assert payload["data"]["data_hash"] == "local-daily:abc"
    assert payload["data"]["paper_eligible"] is True
    assert code == 0


def test_check_with_an_unavailable_local_market_is_inconclusive(config_home, capsys, monkeypatch):
    """A missing local market is reported as evidence gap, never as sample PASS."""
    from quantide.service import strategy_cli
    from quantide.service.strategy_gate import TunnelToolError

    def unavailable(*args, **kwargs):
        raise TunnelToolError("market_incomplete", "本地行情不完整")

    monkeypatch.setattr(strategy_cli, "run_class_check", unavailable)
    payload, code = _run(
        capsys,
        [
            "strategy",
            "check",
            "RuleRotationStrategy",
            "--start",
            "2024-06-03",
            "--end",
            "2024-08-30",
            "--json",
        ],
    )
    assert code == 4
    assert payload["status"] == "INCONCLUSIVE"
    assert payload["data"]["evidence"] == "local_market"
    # The replay is INCONCLUSIVE, but deploy eligibility is the built-in's
    # implementation qualification, independent of this run's local evidence.
    assert payload["data"]["paper_eligible"] is True
    assert [item["check_id"] for item in payload["data"]["checks"]] == ["S0.local_replay"]


def test_check_backtest_rejects_mixing_with_explicit_scope(config_home, capsys):
    for extra in (
        ["RuleRotationStrategy"],
        ["--preset", "p1"],
        ["--start", "2024-06-03"],
        ["--end", "2024-08-30"],
    ):
        payload, code = _run(capsys, ["strategy", "check", "--backtest", "bt-1", *extra, "--json"])
        assert code == 2
        assert payload["ok"] is False


def test_check_backtest_replays_persisted_run_and_returns_pass(config_home, capsys, monkeypatch):
    from quantide.data.datasets.wind_tunnel import Status
    from quantide.service import strategy_cli
    from quantide.service.runtime_models import BacktestRun
    from quantide.service.strategy_gate import GateVerdict
    from quantide.service.strategy_wind_tunnel import (
        StrategyCheck,
        StrategyWindTunnelReport,
    )

    run = BacktestRun(
        runtime_id="backtest:bt-cli-1",
        portfolio_id="bt-cli-1",
        strategy_name="DualMAStrategy",
        config={"symbol": "600519.SH", "fast": 3, "slow": 10, "fill_mode": "next_open"},
        interval="1d",
        start_date="2024-06-03",
        end_date="2024-08-30",
        initial_cash=250_000.0,
        status="finished",
        preset_id="",
    )
    monkeypatch.setattr(
        strategy_cli,
        "resolve_backtest_identity",
        lambda pid: (run, object, dict(run.config, initial_cash=250_000.0)),
    )
    monkeypatch.setattr(
        strategy_cli,
        "run_backtest_check",
        lambda pid: StrategyWindTunnelReport(
            run_id="strategy-bt",
            strategy_id="DualMAStrategy",
            preset_id=None,
            start="2024-06-03",
            end="2024-08-30",
            fingerprint="fp-bt",
            status=Status.PASS,
            checks=(StrategyCheck("S2.smoke", True, Status.PASS),),
            first_difference=None,
            generated_at="2026-11-25T00:00:00+00:00",
            data_hash="local-daily:bt",
        ),
    )
    monkeypatch.setattr(
        strategy_cli,
        "deploy_gate_verdict",
        lambda *a, **k: GateVerdict(
            strategy_id="DualMAStrategy",
            preset_id=None,
            start="2024-06-03",
            end="2024-08-30",
            badge=Status.PASS,
            reason="",
            fingerprint="fp-bt",
            data_hash="local-daily:bt",
        ),
    )
    payload, code = _run(capsys, ["strategy", "check", "--backtest", "bt-cli-1", "--json"])
    assert code == 0
    assert payload["status"] == "PASS"
    assert payload["data"]["backtest_id"] == "bt-cli-1"
    assert payload["data"]["evidence"] == "local_market"
    assert payload["data"]["paper_eligible"] is True


def test_check_backtest_routes_a_persisted_1m_run_through_local_recheck(
    config_home, capsys, monkeypatch
):
    from quantide.data.datasets.wind_tunnel import Status
    from quantide.service import strategy_cli
    from quantide.service.runtime_models import BacktestRun
    from quantide.service.strategy_gate import GateVerdict
    from quantide.service.strategy_wind_tunnel import (
        StrategyCheck,
        StrategyWindTunnelReport,
    )
    from quantide.strategies.example.monthly_ma import MonthlyMAStrategy

    run = BacktestRun(
        runtime_id="backtest:bt-cli-1m",
        portfolio_id="bt-cli-1m",
        strategy_name="MonthlyMAStrategy",
        config={
            "signal_asset": "000001.SZ",
            "invest_amount": 100_000.0,
            "fill_mode": "next_open",
        },
        interval="1M",
        start_date="2024-05-01",
        end_date="2024-09-27",
        initial_cash=1_000_000.0,
        status="finished",
        preset_id="",
    )
    monkeypatch.setattr(
        strategy_cli,
        "resolve_backtest_identity",
        lambda pid: (run, MonthlyMAStrategy, dict(run.config, initial_cash=1_000_000.0)),
    )
    monkeypatch.setattr(
        strategy_cli,
        "run_backtest_check",
        lambda pid: StrategyWindTunnelReport(
            run_id="strategy-bt-1m",
            strategy_id="MonthlyMAStrategy",
            preset_id=None,
            start="2024-05-01",
            end="2024-09-27",
            fingerprint="fp-bt-1m",
            status=Status.PASS,
            checks=(StrategyCheck("S2.smoke", True, Status.PASS),),
            first_difference=None,
            generated_at="2026-11-25T00:00:00+00:00",
            data_hash="local-monthly:bt",
        ),
    )
    monkeypatch.setattr(
        strategy_cli,
        "deploy_gate_verdict",
        lambda *a, **k: GateVerdict(
            strategy_id="MonthlyMAStrategy",
            preset_id=None,
            start="2024-05-01",
            end="2024-09-27",
            badge=Status.PASS,
            reason="",
            fingerprint="fp-bt-1m",
            data_hash="local-monthly:bt",
        ),
    )
    payload, code = _run(capsys, ["strategy", "check", "--backtest", "bt-cli-1m", "--json"])
    assert code == 0
    assert payload["status"] == "PASS"
    assert payload["data"]["backtest_id"] == "bt-cli-1m"
    assert payload["data"]["evidence"] == "local_market"
    assert payload["data"]["paper_eligible"] is True
