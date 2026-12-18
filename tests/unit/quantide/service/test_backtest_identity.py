"""Result freshness must not mutate the backtest or its simulation bindings."""

from __future__ import annotations

import json
from types import SimpleNamespace

import polars as pl
import pytest
from fasthtml.common import to_xml

from quantide.factors import alpha
from quantide.service import backtest_identity as identity
from quantide.service.runtime_models import BacktestRun, build_backtest_spec
from quantide.service.strategy_runtime import strategy_runtime_manager as manager
from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy
from quantide.strategies.templates.rule_rotation import RuleRotationStrategy
from quantide.web.pages import strategy_backtest_views as views
from quantide.web.pages import strategy_rerun as rerun


@pytest.fixture
def run(monkeypatch):
    name = LightGBM1DStrategy.__name__
    strategies = {name: LightGBM1DStrategy, RuleRotationStrategy.__name__: RuleRotationStrategy}
    monkeypatch.setattr(identity.strategy_loader, "load_from_cache", lambda: strategies)
    saved = BacktestRun(
        "backtest:source",
        "source",
        name,
        {
            "features": ["bias_5"],
            "commission": 0.0023,
            "label_kind": "cs_rank",
            "allow_same_bar_repurchase": False,
            "risk_programs": [{"id": "custom", "priority": 7, "params": {"limit": 0.4}}],
        },
        "1d",
        "2021-01-01",
        "2021-03-31",
        432100,
        "finished",
        True,
        benchmark="000300.SH",
        preset_id="my-preset",
    )
    spec = json.loads(json.dumps(build_backtest_spec(saved, {})))
    monkeypatch.setattr(manager, "_runtime_specs", {saved.runtime_id: spec})
    monkeypatch.setattr(manager, "_backtest_history", {saved.portfolio_id: saved})
    return saved


def test_compatibility_is_not_package_version_or_whole_catalog(run, monkeypatch):
    import quantide

    spec = identity.backtest_spec("source")
    assert spec["backtest_fingerprint"]
    assert spec["backtest_metadata"]["factors"] == {"bias_5": alpha.FACTOR_VERSION}
    snapshot = json.dumps(spec)
    monkeypatch.setattr(quantide, "__version__", "packaging-only")
    assert not identity.retest_reason("source")
    simple = RuleRotationStrategy.__name__
    baseline = identity.backtest_metadata(simple, {})
    assert baseline["backtest_fingerprint"]
    monkeypatch.setattr(alpha, "FACTOR_VERSION", "updated")
    assert identity.backtest_metadata(simple, {}) == baseline
    assert "依赖因子" in identity.retest_reason("source")
    monkeypatch.setattr(identity, "BACKTEST_ENGINE_VERSION", "2")
    monkeypatch.setattr(identity, "EVALUATION_VERSION", "2")
    monkeypatch.setattr(LightGBM1DStrategy, "VERSION", "updated")
    assert "回测引擎、评估规则、策略、依赖因子" in identity.retest_reason("source")
    assert json.dumps(spec) == snapshot
    assert "未记录" in identity.retest_reason("legacy")
    assert not identity.retest_reason("")


def test_latest_is_finished_submission_not_market_window(run, monkeypatch):
    rows = pl.DataFrame(
        {
            "kind": ["bt", "bt", "sim", "bt"],
            "portfolio_id": ["source", "old", "sim", "failed"],
            "start": ["2021-01-01", "2025-01-01", "2026-01-01", "2026-02-01"],
        }
    )
    manager._runtime_specs["backtest:old"] = {"created_at": "2020-01-01"}
    manager._runtime_specs["backtest:failed"] = {"status": "failed"}
    count, cell = rerun.latest_backtest(run.strategy_name, rows)
    assert count == 2 and "/strategy/backtest/source" in to_xml(cell)
    assert "建议重新回测" not in to_xml(cell)
    monkeypatch.setattr(identity, "BACKTEST_ENGINE_VERSION", "2")
    html = to_xml(rerun.latest_backtest(run.strategy_name, rows)[1])
    assert "建议重新回测" in html and views.rerun_url(run.strategy_name, "source") in html
    assert "q-btn q-btn--sm q-btn--ghost" in html


def test_rerun_server_side_prefill_and_changed_preset(run, monkeypatch):
    req = SimpleNamespace(query_params={"rerun": "source"})
    preset = SimpleNamespace(
        features=["bias_5"], preset_id="my-preset", name="test", bar_interval="1d"
    )
    monkeypatch.setattr(rerun, "resolve_preset_selection", lambda _: preset)
    monkeypatch.setattr(views, "list_presets", lambda: [preset])
    monkeypatch.setattr(views, "available_risk_programs", lambda *_: [{"id": "custom"}])
    html = to_xml(views.backtest_modal(run.strategy_name, req))
    for value in ("2021-01-01", "2021-03-31", "432100", "000300.SH", "0.0023", "0.4"):
        assert f'value="{value}"' in html
    assert 'value="cs_rank" selected' in html and 'value="custom" checked' in html
    assert 'name="allow_same_bar_repurchase" value="true" checked' not in html
    assert (
        rerun.rerun_prefill(run.strategy_name, req, "1d", LightGBM1DStrategy)["preset_id"]
        == "my-preset"
    )
    preset.features = ["bias_20"]
    data = rerun.rerun_prefill(run.strategy_name, req, "1d", LightGBM1DStrategy)
    assert not data["preset_id"] and data["params"]["features"] == ["bias_5"]
    with pytest.raises(ValueError, match="源回测"):
        rerun.rerun_prefill("other", req, "1d", LightGBM1DStrategy)
    with pytest.raises(ValueError, match="周期"):
        rerun.rerun_prefill(run.strategy_name, req, "30m", LightGBM1DStrategy)


def test_only_used_plugin_and_user_source_changes_invalidate(tmp_path, monkeypatch):
    import importlib
    import sys

    from quantide.factors import plugins

    path = tmp_path / "local_user_strategy.py"
    path.write_text('class UserStrategy:\n    BAR_INTERVAL = "1d"\n', encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    module = importlib.import_module("local_user_strategy")
    try:
        monkeypatch.setattr(
            identity.strategy_loader, "load_from_cache", lambda: {"user": module.UserStrategy}
        )
        monkeypatch.setattr(identity, "selected_factor_ids", lambda *_: ("used",))
        sources = {
            "used": SimpleNamespace(source_hash="1"),
            "other": SimpleNamespace(source_hash="1"),
        }
        monkeypatch.setattr(
            plugins, "discover_factor_plugins", lambda: SimpleNamespace(by_id=sources.get)
        )
        original = identity.backtest_metadata("user", {})
        assert original["backtest_fingerprint"]
        sources["other"].source_hash = "2"
        assert identity.backtest_metadata("user", {}) == original
        sources["used"].source_hash = "2"
        assert identity.backtest_metadata("user", {}) != original
        sources["used"].source_hash = "1"
        path.write_text(path.read_text() + "    changed = True\n")
        assert identity.backtest_metadata("user", {}) != original
        del sources["used"]
        assert not identity.backtest_metadata("user", {})["backtest_fingerprint"]
    finally:
        sys.modules.pop("local_user_strategy", None)
