"""Strategy CLI: list, init, check envelopes and the generated template files."""

from __future__ import annotations

import ast
import datetime as dt
import json
from pathlib import Path

import pytest

import quantide.cli as cli
from quantide.config.paths import set_app_config_dir_override
from quantide.service.strategy_wind_tunnel import (
    Status,
    declaration_from_class,
    evaluate_strategy,
    TunnelInputs,
    TunnelScope,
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
            value for value in module.values() if isinstance(value, type) and value.__name__ != "object"
        )
        declaration = declaration_from_class(strategy_class)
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


def test_init_writes_a_file(config_home, capsys):
    payload, code = _run(
        capsys, ["strategy", "init", "my_breakout", "--template", "rule_30m", "--json"]
    )
    assert code == 0
    path = Path(payload["data"]["path"])
    assert path.exists()
    ast.parse(path.read_text(encoding="utf-8"))


def test_init_rejects_unknown_template(config_home, capsys):
    payload, code = _run(
        capsys, ["strategy", "init", "x_strategy", "--template", "nope", "--json"]
    )
    assert code == 2
    assert payload["ok"] is False


def test_check_runs_the_real_engine_and_reports_every_check(config_home, capsys):
    payload, code = _run(capsys, ["strategy", "check", "LightGBM30mStrategy", "--json"])
    checks = {item["check_id"]: item["status"] for item in payload["data"]["checks"]}
    assert set(checks) == {"S1.contract", "S2.smoke", "S3.future", "S4.account", "S5.determinism"}
    assert checks["S2.smoke"] == "PASS"
    assert code == 0
    assert payload["status"] == "PASS"
    assert payload["data"]["paper_eligible"] is True


def test_check_reports_engine_evidence_for_the_checked_range(config_home, capsys):
    payload, _ = _run(capsys, ["strategy", "check", "LightGBM30mStrategy", "--json"])
    data = payload["data"]
    assert data["start"] and data["end"]
    smoke = next(item for item in data["checks"] if item["check_id"] == "S2.smoke")
    assert smoke["details"]["trades"] > 0


def test_check_without_a_usable_market_is_not_pass(config_home, capsys, monkeypatch):
    from quantide.service import strategy_cli

    def unavailable(*args, **kwargs):
        raise RuntimeError("offline market unavailable")

    monkeypatch.setattr(strategy_cli, "real_engine_inputs", unavailable)
    payload, code = _run(capsys, ["strategy", "check", "LightGBM30mStrategy", "--json"])
    assert code == 4
    assert payload["status"] == "INCONCLUSIVE"
    assert payload["data"]["paper_eligible"] is False


def test_check_unknown_strategy_is_contract_error(config_home, capsys):
    payload, code = _run(capsys, ["strategy", "check", "NoSuchStrategy", "--json"])
    assert code == 2


def test_check_output_is_strict_json(config_home, capsys):
    payload, _ = _run(capsys, ["strategy", "check", "LightGBM1DStrategy", "--json"])
    text = json.dumps(payload, allow_nan=False)
    assert "NaN" not in text and "Infinity" not in text
