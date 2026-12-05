"""User-facing wizard, universe linkage and factor-tab contracts."""

from __future__ import annotations

import pytest
from unittest.mock import MagicMock
from fasthtml.common import to_xml

from quantide.web.components.factor_picker import factor_picker
from quantide.web.pages import strategy_backtest_views as views
from quantide.web.pages import strategy_param_meta as meta


def _ml_html() -> str:
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

    return to_xml(
        views._build_backtest_step1(
            LightGBM1DStrategy, "1d", {}, feature_selection=True
        )
    )


def _ml_modal_html(monkeypatch) -> str:
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy
    from quantide.web.pages import strategy as strategy_page

    monkeypatch.setattr(
        strategy_page.strategy_loader,
        "load_from_cache",
        lambda: {"LightGBM1DStrategy": LightGBM1DStrategy},
    )
    return to_xml(strategy_page.backtest_modal("LightGBM1DStrategy"))


def test_universe_modes_expose_only_three_user_facing_choices() -> None:
    labels = dict(meta.PARAM_CHOICES["universe_mode"])

    assert set(labels) == {"index_pit", "random_sample", "market_cap_trim"}
    assert labels["index_pit"] == "按指数成分构建"
    assert labels["random_sample"] == "随机抽样"
    assert labels["market_cap_trim"] == "全市场按市值去极值"


def test_universe_mode_copy_has_no_internal_jargon() -> None:
    html = to_xml(meta.param_field("universe_mode", "market_cap_trim", field="param"))

    assert "PIT" not in html
    assert "liquidity" not in html
    assert "流动性" not in html


def test_universe_size_label_is_stock_pool_size() -> None:
    assert meta.PARAM_LABELS["universe_size"] == "股票池大小"


def test_index_pit_uses_only_index_codes_and_never_truncates_by_size() -> None:
    assert meta.UNIVERSE_MODE_PARAMS["index_pit"] == ("index_pool_codes",)
    assert "universe_size" not in meta.UNIVERSE_MODE_PARAMS["index_pit"]
    assert "universe_seed" not in meta.UNIVERSE_MODE_PARAMS["index_pit"]


def test_random_sample_exposes_pool_size_and_seed() -> None:
    assert set(meta.UNIVERSE_MODE_PARAMS["random_sample"]) == {
        "universe_seed",
        "universe_size",
    }


def test_market_cap_trim_exposes_trim_pct_and_pool_size() -> None:
    assert set(meta.UNIVERSE_MODE_PARAMS["market_cap_trim"]) == {
        "market_cap_trim_pct",
        "universe_size",
    }


def test_every_universe_mode_parameter_is_marked_for_client_linkage() -> None:
    declared = {
        key for keys in meta.UNIVERSE_MODE_PARAMS.values() for key in keys
    }
    assert declared == {
        "index_pool_codes",
        "universe_seed",
        "universe_size",
        "market_cap_trim_pct",
    }
    for key in declared:
        html = to_xml(meta.universe_param_field(key, "" if key == "index_pool_codes" else 1))
        assert "data-universe-only" in html
        assert "universe-param" in html


def test_universe_mode_select_triggers_linkage_script() -> None:
    html = to_xml(meta.param_field("universe_mode", "random_sample", field="param"))

    assert 'onchange="syncUniverseParams()"' in html


def test_ml_wizard_has_four_steps_and_folded_trade_group(monkeypatch) -> None:
    html = _ml_modal_html(monkeypatch)

    assert 'data-bt-step="1"' in html
    assert 'data-bt-step="4"' in html
    assert "第 1 / 4 步" in html
    assert "股票池与过滤器" in html
    assert "训练标签与因子" in html
    assert "交易参数（初始资金 / 成交模式 / 滑点 / 手续费）" in html
    # Step 1 carries base fields, the four model knobs and the folded trade group.
    step1 = _ml_html()
    for key in ("top_k", "train_window", "future_return_horizon", "retrain_days"):
        assert f'name="param_{key}"' in step1
    assert 'name="param_universe_mode"' not in step1
    assert 'name="param_max_universe_size"' not in step1
    assert "股票池" not in step1


def test_ml_wizard_never_offers_lightgbm_toggle_or_legacy_fill_keys() -> None:
    html = _ml_html()

    assert "use_lightgbm" not in html
    assert "fill_timing" not in html
    assert "slippage_pct" not in html
    assert "auction_epsilon" not in html
    assert 'name="param_cheat_on_close"' not in html
    assert 'name="param_fill_mode"' in html
    assert 'name="param_slippage"' in html


def test_factor_picker_uses_accessible_tabs_and_inline_count() -> None:
    html = to_xml(factor_picker("1d", field="param_features"))

    assert 'role="tablist"' in html
    assert html.count('role="tab"') >= 2
    assert 'aria-selected="true"' in html
    assert 'aria-selected="false"' in html
    assert "q-tab" in html
    assert "data-factor-total" in html
    assert "已选择" in html
    # No separate summary row above the tabs.
    assert "已选择因子总数" not in html


def test_factor_picker_puts_custom_factors_first() -> None:
    html = to_xml(factor_picker("1d", field="param_features"))
    from quantide.web.components.factor_picker import EXTERNAL_GROUP

    assert html.index(EXTERNAL_GROUP) < html.index("相对强弱")


def test_wizard_script_validates_factors_on_the_actual_factor_step() -> None:
    """4 步向导的因子校验必须按选择器所在步骤号判断，不能硬编码第 3 步。"""
    from quantide.web.pages.strategy_routes import BACKTEST_WIZARD_SCRIPT

    assert "Number(step) > 2" not in BACKTEST_WIZARD_SCRIPT
    assert "function factorStepNumber()" in BACKTEST_WIZARD_SCRIPT
    assert "el.closest('[data-bt-step]')" in BACKTEST_WIZARD_SCRIPT
    assert "var fStep = factorStepNumber();" in BACKTEST_WIZARD_SCRIPT
    assert "Number(step) > fStep" in BACKTEST_WIZARD_SCRIPT


def test_factor_picker_sits_in_step_three_of_the_ml_wizard(monkeypatch) -> None:
    """回归：ML 向导第 3 步才是因子选择器，进入第 3 步不得被拦截。"""
    html = _ml_modal_html(monkeypatch)

    step3 = html.split('data-bt-step="3"', 1)[1]
    assert "data-factor-picker" in step3
    assert 'data-bt-step="4"' in html


def test_wizard_allows_empty_selection_only_for_an_optional_default() -> None:
    """1M 月度默认特征不在因子目录中，向导必须放行空选择并提示沿用默认。"""
    from quantide.web.pages.strategy_routes import BACKTEST_WIZARD_SCRIPT

    assert "function factorDefaultsAllowed()" in BACKTEST_WIZARD_SCRIPT
    assert "[data-bt-features-optional=\"1\"]" in BACKTEST_WIZARD_SCRIPT
    assert "!factorDefaultsAllowed()" in BACKTEST_WIZARD_SCRIPT


def test_factor_picker_error_clearing_is_shared_by_wizard_and_combination_dialog() -> None:
    """回测向导和因子组合弹窗都必须复用同一份选择器校验脚本。"""
    from quantide.web.pages.strategy_presets import _WIZARD_SCRIPT
    from quantide.web.pages.strategy_routes import BACKTEST_WIZARD_SCRIPT

    html = to_xml(factor_picker("1d", field="param_features"))
    assert "window.qFactorPickerValidate" in html
    assert "function clearError(picker)" in html

    assert "qFactorPickerValidate" in BACKTEST_WIZARD_SCRIPT
    assert "qFactorPickerValidate" in _WIZARD_SCRIPT


class _DefaultCheatStrategy:
    @staticmethod
    def default_config() -> dict[str, object]:
        return {"cheat_on_close": True, "top_k": 3}


class _SlippagePctStrategy:
    @staticmethod
    def default_config() -> dict[str, object]:
        return {"slippage_pct": 0.003}


class _ClassCheatStrategy:
    cheat_on_close = True


@pytest.mark.parametrize(
    ("strategy_cls", "mode", "slippage"),
    [
        (_DefaultCheatStrategy, "cheat_on_close", "0.001"),
        (_SlippagePctStrategy, "next_open", "0.003"),
        (_ClassCheatStrategy, "cheat_on_close", "0.001"),
    ],
)
def test_trade_group_renders_the_mode_and_slippage_it_will_run(
    strategy_cls, mode, slippage
) -> None:
    """The wizard prefill must equal the resolver, never a fixed default."""
    from quantide.service.backtest_options import resolve_execution, resolve_slippage

    html = to_xml(views._build_backtest_step1(strategy_cls, "1d", {}))
    defaults = strategy_cls.default_config() if hasattr(strategy_cls, "default_config") else {}

    assert f'value="{mode}" selected' in html
    assert f'value="{slippage}"' in html
    # Legacy keys are resolved, never rendered as editable duplicates.
    for legacy in ("slippage_pct", "fill_timing", "auction_epsilon", "cheat_on_close"):
        assert f"param_{legacy}" not in html
    assert resolve_execution(defaults, strategy_cls).mode == mode
    assert resolve_slippage(defaults) == float(slippage)


def test_slippage_pct_prefill_is_resolved_into_the_canonical_box() -> None:
    """A prefill carrying the legacy key must not resurrect the legacy input."""
    html = to_xml(
        views._build_backtest_step1(
            _SlippagePctStrategy, "1d", {"params": {"slippage_pct": 0.004}}
        )
    )

    assert 'name="param_slippage"' in html
    assert 'name="param_slippage_pct"' not in html


def test_conflicting_fill_keys_are_rejected_before_running() -> None:
    from quantide.web.pages.strategy_execution_keys import validate_execution_keys

    validate_execution_keys({"fill_mode": "cheat_on_close", "cheat_on_close": True})
    validate_execution_keys({"fill_mode": "next_open", "fill_timing": "next_open"})

    with pytest.raises(ValueError, match="成交模式参数冲突"):
        validate_execution_keys({"fill_mode": "next_open", "fill_timing": "auction_close"})
    with pytest.raises(ValueError, match="成交模式参数冲突"):
        validate_execution_keys({"fill_mode": "next_open", "cheat_on_close": True})


def test_backtest_run_badge_metadata_comes_from_the_resolved_plan(monkeypatch) -> None:
    """run.cheat_on_close must describe the execution the run will actually use."""
    import quantide.service.strategy_runtime as runtime_module
    from quantide.service.strategy_runtime import StrategyRuntimeManager
    from quantide.web.pages import strategy_report_views

    manager = StrategyRuntimeManager.__new__(StrategyRuntimeManager)
    manager._lock = MagicMock()
    manager._backtest_runtimes = {}
    manager._backtest_history = {}
    manager._runtime_specs = {}
    monkeypatch.setattr(runtime_module.strategy_loader, "load_from_cache", lambda: {})
    monkeypatch.setattr(runtime_module, "feature_audit_binding", lambda *a, **k: {})
    monkeypatch.setattr(manager, "_save_specs", lambda: None)
    monkeypatch.setattr(strategy_report_views, "strategy_runtime_manager", manager)

    manager.create_backtest_runtime(
        "bt-next-open",
        "Unknown",
        {"fill_mode": "next_open"},
        "1d",
        "2024-01-02",
        "2024-01-31",
        1_000_000,
    )
    manager.create_backtest_runtime(
        "bt-auction",
        "Unknown",
        {"fill_timing": "auction_close"},
        "1d",
        "2024-01-02",
        "2024-01-31",
        1_000_000,
    )

    next_open = manager.get_backtest_run("bt-next-open")
    auction = manager.get_backtest_run("bt-auction")
    assert next_open is not None and next_open.cheat_on_close is False
    assert next_open.cheat_on_close_time == ""
    assert auction is not None and auction.cheat_on_close is True
    assert auction.cheat_on_close_time == "14:57"
    assert auction.cheat_on_close_lead_minutes == 3

    hidden = strategy_report_views._build_cheat_on_close_badge("bt-next-open")
    shown = strategy_report_views._build_cheat_on_close_badge("bt-auction")
    assert "hidden" in (hidden.attrs.get("class") or "")
    shown_html = to_xml(shown)
    assert "14:57" in shown_html
    assert "收盘前 3 分钟" in shown_html
