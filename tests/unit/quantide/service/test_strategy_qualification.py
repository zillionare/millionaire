"""Implementation qualification: S1–S5 identity, release trust and fail-closed origins.

Qualification is deliberately narrower than a run verdict.  It signs the
strategy implementation/version, the user strategy source and any external
custom factor identity/source hash — never ordinary parameters, dates, capital,
commissions, slippage, preset names or refreshed data.  Those stay run evidence
for the separate execution gate.

The pairs below state both directions: what must stay qualified across ordinary
run changes, and what must invalidate or fail closed.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import sys
import textwrap
from pathlib import Path

import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.data.datasets.wind_tunnel import Status
from quantide.service.strategy_qualification import (
    RELEASE_QUALIFIED,
    UNRESOLVED,
    classify_origin,
    qualification_fingerprint,
    qualification_for,
    require_qualified,
)
from quantide.service.strategy_reports import record_report
from quantide.service.strategy_wind_tunnel import (
    SimulationGateError,
    StrategyCheck,
    StrategyWindTunnelReport,
    declaration_from_class,
)
from quantide.strategies.templates.rule_rotation import RuleRotationStrategy

START = "2024-01-02"
END = "2024-03-29"


@pytest.fixture(autouse=True)
def isolated_store(tmp_path):
    previous = set_app_config_dir_override(tmp_path / "cfg")
    yield tmp_path / "cfg"
    set_app_config_dir_override(previous)


@pytest.fixture
def external_factor(tmp_path, monkeypatch):
    """One discovered user factor whose source body the test can edit."""
    from quantide.factors import plugins

    directory = tmp_path / "factors"
    directory.mkdir()
    path = directory / "ai_used.py"
    path.write_text(
        textwrap.dedent(
            """
            from quantide.factors.plugins import FactorPlugin

            # version one
            FACTOR_PLUGIN = FactorPlugin(
                factor_id="ai_used",
                display_name="used",
                compute=lambda panel: panel["close"],
                required_columns=("close",),
                bar_interval="1d",
            )
            """
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("quantide.config.settings.get_factor_dir", lambda: str(directory))
    plugins.clear_plugin_cache()
    yield path
    plugins.clear_plugin_cache()


def _record(
    qfp: str,
    *,
    status: Status = Status.PASS,
    strategy_id: str = "RuleRotationStrategy",
    fingerprint: str = "run-fp",
) -> None:
    record_report(
        StrategyWindTunnelReport(
            run_id="run-1",
            strategy_id=strategy_id,
            preset_id=None,
            start=START,
            end=END,
            fingerprint=fingerprint,
            status=status,
            checks=(StrategyCheck("S1.contract", True, status),),
            first_difference=None,
            generated_at="2026-12-09T00:00:00+00:00",
            data_hash="local-daily:seed",
            qualification_fingerprint=qfp,
        )
    )


def _load_user_class(tmp_path: Path, body: str, name: str = "spoofed") -> type:
    path = tmp_path / f"{name}.py"
    path.write_text(body, encoding="utf-8")
    module_name = f"quantide_user_strategy_{name}"
    sys.modules.pop(module_name, None)
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module.UserStrategy


# --------------------------------------------------------------- identity pairs


def test_ordinary_run_parameters_do_not_move_qualification():
    """Params, fees, capital and presets are run evidence, not qualification."""
    base = {"top_k": 3, "commission": 0.0002, "initial_cash": 1_000_000.0}
    other = {"top_k": 7, "commission": 0.0009, "initial_cash": 250_000.0}
    first = qualification_for(RuleRotationStrategy, config=base)
    second = qualification_for(RuleRotationStrategy, config=other)
    assert first.qualified is True
    assert second.qualified is True
    assert first.fingerprint == second.fingerprint


def test_implementation_identity_changes_qualification():
    """A version or source change is a new implementation and cannot reuse it."""
    declaration = declaration_from_class(RuleRotationStrategy)
    base = qualification_fingerprint(declaration, external_factors={})
    versioned = declaration_from_class(RuleRotationStrategy)
    versioned = type(versioned)(**{**versioned.__dict__, "version": "9.9.9"})
    assert qualification_fingerprint(versioned, external_factors={}) != base
    sourced = declaration_from_class(RuleRotationStrategy)
    sourced = type(sourced)(**{**sourced.__dict__, "source_hash": "user:changed"})
    assert qualification_fingerprint(sourced, external_factors={}) != base


def test_external_factor_source_hash_changes_qualification():
    declaration = declaration_from_class(RuleRotationStrategy)
    base = qualification_fingerprint(declaration, external_factors={"ai_used": "hash-1"})
    changed = qualification_fingerprint(declaration, external_factors={"ai_used": "hash-2"})
    assert base != changed


# ------------------------------------------------------------- release trust pairs


def test_official_builtin_with_only_builtin_factors_is_release_qualified():
    """A trusted shipped implementation needs no local run to show qualification."""
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

    verdict = qualification_for(LightGBM1DStrategy, config={})
    assert verdict.status == RELEASE_QUALIFIED
    assert verdict.qualified is True
    assert verdict.source == "release"
    assert verdict.reason == ""


@pytest.mark.parametrize("explicit", [False, True])
def test_monthly_default_features_belong_to_the_model(explicit):
    from quantide.service.strategy_gate import declaration_for_config, selected_features
    from quantide.service.strategy_wind_tunnel import qualification_fingerprint_for
    from quantide.strategies.example._ml_monthly import MONTHLY_FEATURE_IDS
    from quantide.strategies.example.lightgbm_1m import LightGBM1MStrategy as monthly

    config = {"features": list(MONTHLY_FEATURE_IDS)} if explicit else {}
    verdict = qualification_for(monthly, config=config)
    assert verdict.status == RELEASE_QUALIFIED and verdict.qualified
    assert not verdict.external_factors
    declaration = declaration_for_config(monthly, config)
    features = selected_features(monthly, config)
    assert features == MONTHLY_FEATURE_IDS
    assert qualification_fingerprint_for(declaration, features) == verdict.fingerprint
    _record(verdict.fingerprint, status=Status.FAIL, strategy_id=monthly.STRATEGY_ID)
    assert qualification_for(monthly, config=config).status == "FAIL"


def test_monthly_defaults_do_not_make_arbitrary_factors_trusted(external_factor):
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy
    from quantide.strategies.example.lightgbm_1m import LightGBM1MStrategy as monthly

    class UserMonthly(monthly):
        pass

    defaults = list(monthly.DEFAULT_FEATURES)
    for strategy, features in (
        (monthly, defaults[:1]),
        (monthly, defaults + ["ghost"]),
        (monthly, defaults[::-1]),
        (UserMonthly, defaults),
        (LightGBM1DStrategy, defaults),
    ):
        verdict = qualification_for(strategy, config={"features": features})
        assert verdict.status == UNRESOLVED and not verdict.qualified
    preset = qualification_for(monthly, config={"features": ["ai_used"]})
    assert preset.status == "UNVERIFIED" and preset.external_factors == ("ai_used",)
    assert qualification_for(monthly, config={"features": ["bias_5"]}).status == RELEASE_QUALIFIED


def test_user_strategy_is_never_release_qualified(tmp_path):
    user = _load_user_class(
        tmp_path,
        textwrap.dedent(
            """
            from quantide.core.strategy import BaseStrategy

            class UserStrategy(BaseStrategy):
                STRATEGY_ID = "UserStrategy"
                VERSION = "1.0.0"
                DISPLAY_NAME = "user"
                BAR_INTERVAL = "1d"

                async def on_bar(self, tm):
                    return None
            """
        ),
    )
    verdict = qualification_for(user, config={})
    assert verdict.status == "UNVERIFIED"
    assert verdict.qualified is False


def test_name_spoof_cannot_inherit_release_qualification(tmp_path):
    """A user file claiming a built-in ID is user code, never a shipped built-in."""
    spoof = _load_user_class(
        tmp_path,
        textwrap.dedent(
            """
            from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

            class UserStrategy(LightGBM1DStrategy):
                STRATEGY_ID = "LightGBM1DStrategy"
                VERSION = "1.0.0"

                async def on_bar(self, tm):
                    return None
            """
        ),
    )
    origin = classify_origin(spoof)
    assert origin.kind == "user"
    verdict = qualification_for(spoof, config={})
    assert verdict.status != RELEASE_QUALIFIED
    assert verdict.qualified is False


def test_unresolved_custom_factor_fails_closed():
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

    verdict = qualification_for(LightGBM1DStrategy, config={"features": ["ghost_factor"]})
    assert verdict.status == UNRESOLVED
    assert verdict.qualified is False
    assert "ghost_factor" in verdict.reason


def test_unreadable_user_source_fails_closed():
    namespace: dict[str, object] = {}
    exec(
        textwrap.dedent(
            """
            from quantide.core.strategy import BaseStrategy

            class Sourceless(BaseStrategy):
                STRATEGY_ID = "Sourceless"
                VERSION = "1.0.0"
                DISPLAY_NAME = "sourceless"
                BAR_INTERVAL = "1d"

                async def on_bar(self, tm):
                    return None
            """
        ),
        namespace,
    )
    verdict = qualification_for(namespace["Sourceless"], config={})
    assert verdict.status == UNRESOLVED
    assert verdict.qualified is False


# ------------------------------------------------------------ external must pass


def test_official_with_external_factor_requires_a_pass(external_factor):
    from quantide.service.strategy_qualification import default_qualification
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

    default = default_qualification(LightGBM1DStrategy)
    assert default.status == RELEASE_QUALIFIED
    assert qualification_for(LightGBM1DStrategy, config={}).status == "UNVERIFIED"
    config = {"features": ["ai_used"]}
    unverified = qualification_for(LightGBM1DStrategy, config=config)
    assert unverified.status == "UNVERIFIED"
    assert unverified.qualified is False

    _record(unverified.fingerprint, strategy_id="LightGBM1DStrategy")
    passed = qualification_for(LightGBM1DStrategy, config=config)
    assert passed.qualified is True
    assert passed.source == "report"


def test_a_current_pass_survives_a_newer_report_for_another_identity(external_factor):
    """A PASS for this implementation is found even when a newer report differs."""
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

    config = {"features": ["ai_used"]}
    current = qualification_for(LightGBM1DStrategy, config=config).fingerprint
    _record(current, strategy_id="LightGBM1DStrategy")
    # A newer verdict recorded for a different implementation identity.
    record_report(
        StrategyWindTunnelReport(
            run_id="run-stale",
            strategy_id="LightGBM1DStrategy",
            preset_id=None,
            start=START,
            end=END,
            fingerprint="other-run",
            status=Status.PASS,
            checks=(StrategyCheck("S1.contract", True, Status.PASS),),
            first_difference=None,
            generated_at="2027-01-01T00:00:00+00:00",
            data_hash="local-daily:other",
            qualification_fingerprint="different-identity",
        )
    )
    verdict = qualification_for(LightGBM1DStrategy, config=config)
    assert verdict.qualified is True
    assert verdict.status == "QUALIFIED"


def test_external_factor_fail_report_fails_qualification(external_factor):
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

    config = {"features": ["ai_used"]}
    fingerprint = qualification_for(LightGBM1DStrategy, config=config).fingerprint
    _record(fingerprint, status=Status.FAIL, strategy_id="LightGBM1DStrategy")
    verdict = qualification_for(LightGBM1DStrategy, config=config)
    assert verdict.status == "FAIL"
    assert verdict.qualified is False


def test_editing_external_factor_source_makes_qualification_stale(external_factor):
    from quantide.factors import plugins
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

    config = {"features": ["ai_used"]}
    fingerprint = qualification_for(LightGBM1DStrategy, config=config).fingerprint
    _record(fingerprint, strategy_id="LightGBM1DStrategy")
    assert qualification_for(LightGBM1DStrategy, config=config).qualified is True

    external_factor.write_text(
        external_factor.read_text(encoding="utf-8").replace("version one", "version two"),
        encoding="utf-8",
    )
    plugins.clear_plugin_cache()
    verdict = qualification_for(LightGBM1DStrategy, config=config)
    assert verdict.status == "STALE"
    assert verdict.qualified is False


def test_existing_fail_report_cannot_be_overridden_by_release_trust(monkeypatch):
    """A shipped built-in with a recorded implementation FAIL stays failed."""
    from quantide.service import strategy_qualification as sq
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

    fingerprint = qualification_for(LightGBM1DStrategy, config={}).fingerprint
    _record(fingerprint, status=Status.FAIL, strategy_id="LightGBM1DStrategy")
    verdict = qualification_for(LightGBM1DStrategy, config={})
    assert verdict.status == "FAIL"
    assert verdict.qualified is False
    assert sq.default_qualification(LightGBM1DStrategy).status == "FAIL"
    monkeypatch.setattr(sq, "_framework_version", lambda: "framework:upgraded")
    assert sq.default_qualification(LightGBM1DStrategy).status == RELEASE_QUALIFIED


# --------------------------------------------------------------- fail-closed gate


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("UNVERIFIED", False),
        ("FAIL", False),
        ("STALE", False),
        (UNRESOLVED, False),
        (RELEASE_QUALIFIED, True),
        ("QUALIFIED", True),
    ],
)
def test_require_qualified_admits_only_qualified_states(status, expected):
    from quantide.service.strategy_qualification import QualificationVerdict

    verdict = QualificationVerdict(
        strategy_id="S",
        status=status,
        qualified=expected,
        source="none",
        fingerprint="fp",
        reason="reason",
    )
    if expected:
        require_qualified("S", verdict)
    else:
        with pytest.raises(SimulationGateError, match="策略验证"):
            require_qualified("S", verdict)


def test_qualification_never_reads_the_local_market(monkeypatch):
    """Data preflight stays in the execution gate; qualification is identity only."""

    def _forbid(*_a, **_kw):
        raise AssertionError("qualification must not read the local market")

    monkeypatch.setattr("quantide.service.strategy_gate.read_market_for", _forbid)
    verdict = qualification_for(RuleRotationStrategy, config={"top_k": 3})
    assert verdict.qualified is True


def test_release_qualification_does_not_clear_the_execution_gate():
    """Qualification is not a paper PASS: the exact run still needs its own verdict."""
    from quantide.service.strategy_wind_tunnel import may_enter_paper
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

    verdict = qualification_for(LightGBM1DStrategy, config={})
    assert verdict.qualified is True
    assert may_enter_paper(Status.UNVERIFIED) is False


def test_real_check_records_the_qualification_identity(tmp_path):
    """A real S1–S5 report carries the identity that later clears qualification."""
    from quantide.service.strategy_reports import record_report
    from quantide.service.strategy_wind_tunnel import (
        TunnelInputs,
        TunnelScope,
        evaluate_strategy,
    )

    user = _load_user_class(
        tmp_path,
        textwrap.dedent(
            """
            from quantide.core.strategy import BaseStrategy

            class UserStrategy(BaseStrategy):
                STRATEGY_ID = "UserStrategy"
                VERSION = "1.0.0"
                DISPLAY_NAME = "user"
                BAR_INTERVAL = "1d"

                async def on_bar(self, tm):
                    return None
            """
        ),
    )
    expected = qualification_for(user, config={}).fingerprint
    report = evaluate_strategy(
        declaration=declaration_from_class(user),
        inputs=TunnelInputs(),
        scope=TunnelScope(
            start=dt.date.fromisoformat(START),
            end=dt.date.fromisoformat(END),
            data_hash="local-daily:seed",
        ),
    )
    assert report.qualification_fingerprint == expected
    record_report(report)
    verdict = qualification_for(user, config={})
    # The report is INCONCLUSIVE (no engine inputs), so it does not qualify the
    # implementation, but the recorded identity is the one qualification reads.
    assert verdict.status in {"UNVERIFIED", "STALE"}
    from quantide.service.strategy_reports import latest_report

    assert latest_report("UserStrategy")["qualification_fingerprint"] == expected
