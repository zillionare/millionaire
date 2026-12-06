"""Backtest form parsing: symbol lists, trade params and factor selection."""

from __future__ import annotations

from typing import Any

import pytest
from fasthtml.common import to_xml

from quantide.web.pages import strategy_backtest_config as config_mod
from quantide.web.pages import strategy_backtest_views as views


class _Form(dict):
    """Minimal ``FormData`` stand-in with repeated-field support."""

    def getlist(self, key: str) -> list[Any]:
        value = self[key]
        return list(value) if isinstance(value, (list, tuple)) else [value]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("000001.SZ,600519.SH", ["000001.SZ", "600519.SH"]),
        ("000001.SZ;600519.SH", ["000001.SZ", "600519.SH"]),
        ("000001.SZ, 600519.SH ; 000001.SZ", ["000001.SZ", "600519.SH"]),
        ("['000001.SZ', '600519.SH']", ["000001.SZ", "600519.SH"]),
        ('["000001.SZ","600519.SH"]', ["000001.SZ", "600519.SH"]),
    ],
)
def test_parse_symbols_accepts_commas_semicolons_and_legacy_lists(raw, expected):
    form = _Form({"param_symbols": raw})

    config = config_mod._parse_params(form)

    assert config["symbols"] == expected


def test_parse_symbols_rejects_malformed_codes():
    with pytest.raises(ValueError, match="合法证券代码"):
        config_mod._parse_params(_Form({"param_symbols": "000001,600519.SH"}))


def test_parse_symbols_single_symbol_field_rejects_multiple_codes():
    with pytest.raises(ValueError, match="只接受一个证券代码"):
        config_mod._parse_params(_Form({"param_symbol": "000001.SZ,600519.SH"}))


def test_parse_symbols_deduplicates_and_normalizes_case():
    config = config_mod._parse_params(_Form({"param_symbols": "000001.sz;000001.SZ"}))

    assert config["symbols"] == ["000001.SZ"]


def test_index_pool_multiselect_dedupes_and_keeps_order():
    config = config_mod._parse_params(
        _Form(
            {
                "param_index_pool_codes": [
                    "000300.SH",
                    "000905.SH",
                    "000300.SH",
                ]
            }
        )
    )

    assert config["index_pool_codes"] == ["000300.SH", "000905.SH"]


def test_index_pool_multiselect_can_be_explicitly_empty():
    config = config_mod._parse_params(_Form({"param_index_pool_codes": [""]}))

    assert config["index_pool_codes"] == []


def test_index_pool_widget_renders_every_default_index_with_chinese_name():
    from quantide.data.stores.index_weight import DEFAULT_INDEX_CODES
    from quantide.web.pages.strategy_param_meta import param_field

    html = to_xml(param_field("index_pool_codes", ["000300.SH"], field="param"))

    for code, label in DEFAULT_INDEX_CODES.items():
        assert f"{label} {code}" in html
    assert html.count('name="param_index_pool_codes"') == len(DEFAULT_INDEX_CODES) + 1


def test_universe_mode_and_seed_are_rendered_with_help():
    from quantide.web.pages.strategy_param_meta import param_field

    mode_html = to_xml(param_field("universe_mode", "market_cap_trim", field="param"))
    seed_html = to_xml(param_field("universe_seed", 42, field="param"))

    assert "股票池模式" in mode_html
    assert "index_pit" in mode_html and "random_sample" in mode_html
    assert "按指数成分构建" in mode_html
    assert "随机抽样" in mode_html
    assert "全市场按市值去极值" in mode_html
    # No internal jargon or removed liquidity mode in user-facing copy.
    assert "PIT" not in mode_html
    assert "liquidity" not in mode_html
    assert "随机抽样种子" in seed_html
    assert 'value="42"' in seed_html


def test_trade_params_render_fill_mode_slippage_and_initial_cash():
    from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy

    html = to_xml(views._build_backtest_step1(LightGBM30mStrategy, "30m", {}))

    assert 'name="initial_cash"' in html
    assert "交易参数" in html
    assert "风控程序在后续步骤单独选择" in html
    assert 'name="param_fill_mode"' in html
    assert "<select" in html
    assert "次日开盘成交" in html
    assert "当日收盘成交" in html
    assert 'name="param_slippage"' in html
    # Legacy duplicate controls are gone from the user-facing form.
    assert 'name="param_fill_timing"' not in html
    assert 'name="param_slippage_pct"' not in html
    assert 'name="param_auction_epsilon"' not in html
    assert 'name="param_cheat_on_close"' not in html
    # The 30m period is fixed and must not be an editable parameter.
    assert 'name="param_bar_interval"' not in html
    assert 'name="interval"' in html


def test_initial_cash_is_submitted_at_top_level_name():
    from quantide.strategies.example.dual_ma import DualMAStrategy

    html = to_xml(views._build_backtest_step1(DualMAStrategy, "1d", {}))

    assert html.count('name="initial_cash"') == 1


def test_symbol_parameter_has_chinese_label():
    from quantide.strategies.example.dual_ma import DualMAStrategy

    html = to_xml(views._build_backtest_step1(DualMAStrategy, "1d", {}))

    assert "标的 symbol" in html
    assert 'value="000001.SZ"' in html


def test_feature_panel_defaults_to_empty_selection():
    import re

    html = to_xml(views._build_feature_selection_panel("1d"))

    assert not re.search(r"<input[^>]*\bchecked\b", html)
    assert 'name="preset_id"' in html
    assert "不使用组合" in html
    assert html.count('name="param_label_kind"') == 1
    # 顺序：训练标签 → 因子组合 → 选择因子
    assert html.index("训练标签") < html.index("因子组合") < html.index("选择因子")


def test_feature_panel_renders_custom_factor_tab_first():
    import re

    html = to_xml(views._build_feature_selection_panel("1d"))

    tabs = re.findall(r'data-factor-tab="([^"]+)"', html)
    assert tabs[0] == "自定义因子"
    assert len(tabs) == len(set(tabs))


class _FeatureStrategy:
    BAR_INTERVAL = "1d"
    SUPPORTS_FEATURE_SELECTION = True

    @staticmethod
    def default_config():
        return {"top_k": 5, "label_kind": "raw_return"}


def _install_feature_strategy(monkeypatch):
    from quantide.web.pages import strategy as strategy_mod

    monkeypatch.setattr(
        strategy_mod.strategy_loader,
        "load_from_cache",
        lambda: {"FeatureStrategy": _FeatureStrategy},
    )


def test_backtest_rejects_empty_manual_and_combination_selection(monkeypatch):
    from quantide.web.pages.strategy import _backtest_form_strategy

    _install_feature_strategy(monkeypatch)

    with pytest.raises(ValueError, match="请选择一个因子组合，或至少勾选一个因子"):
        _backtest_form_strategy("FeatureStrategy", _Form({"interval": "1d"}))


def test_backtest_accepts_one_manually_selected_factor(monkeypatch):
    from quantide.web.pages.strategy import _backtest_form_strategy

    _install_feature_strategy(monkeypatch)

    _, config, _ = _backtest_form_strategy(
        "FeatureStrategy",
        _Form({"interval": "1d", "param_features": ["ma20_slope"]}),
    )

    assert config["features"] == ["ma20_slope"]


def test_backtest_combination_wins_and_keeps_first_row_label(monkeypatch, tmp_path):
    from quantide.service import factor_presets
    from quantide.web.pages.strategy import _backtest_form_strategy

    monkeypatch.setattr(factor_presets, "ensure_app_config_dir", lambda: tmp_path)
    factor_presets.create_factor_combination("combo_one", "组合一", ["ma20_slope", "bias_5"])
    _install_feature_strategy(monkeypatch)

    _, config, _ = _backtest_form_strategy(
        "FeatureStrategy",
        _Form(
            {
                "interval": "1d",
                "preset_id": "combo_one",
                "param_features": ["clv_money_flow"],
                "param_label_kind": "cs_rank",
            }
        ),
    )

    assert config["features"] == ["ma20_slope", "bias_5"]
    assert config["label_kind"] == "cs_rank"


def test_backtest_example_combination_is_read_only(monkeypatch, tmp_path):
    from quantide.service import factor_presets
    from quantide.web.pages.strategy import _backtest_form_strategy

    monkeypatch.setattr(factor_presets, "ensure_app_config_dir", lambda: tmp_path)
    _install_feature_strategy(monkeypatch)

    _, config, _ = _backtest_form_strategy(
        "FeatureStrategy",
        _Form({"interval": "1d", "preset_id": "example:momentum_trend_reversal"}),
    )

    assert config["features"] == ["sharpe_mom_20d", "ma20_slope", "bias_5", "rev_5d_shrink_vol"]
    assert not list((tmp_path / "presets").glob("*.json"))


def test_backtest_unknown_combination_is_rejected(monkeypatch, tmp_path):
    from quantide.service import factor_presets
    from quantide.web.pages.strategy import _backtest_form_strategy

    monkeypatch.setattr(factor_presets, "ensure_app_config_dir", lambda: tmp_path)
    _install_feature_strategy(monkeypatch)

    with pytest.raises(ValueError, match="因子组合不存在"):
        _backtest_form_strategy(
            "FeatureStrategy", _Form({"interval": "1d", "preset_id": "missing_combo"})
        )


def test_lightgbm_30m_wizard_defaults_preserve_minute_and_daily_factors(monkeypatch):
    """N-2: 30m ML wizard exposes 1d factors, pre-checks 30m+1d defaults, and keeps them on submit."""
    import re

    from quantide.factors.minute_factors import MINUTE_FACTOR_IDS
    from quantide.strategies.example._ml_intraday import DEFAULT_DAILY_FEATURES
    from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy
    from quantide.web.pages import strategy as strategy_mod

    monkeypatch.setattr(
        strategy_mod.strategy_loader,
        "load_from_cache",
        lambda: {"LightGBM30mStrategy": LightGBM30mStrategy},
    )
    html = to_xml(strategy_mod.backtest_modal("LightGBM30mStrategy"))

    assert 'value="ma20_slope"' in html
    checked_features = re.findall(
        r'<input[^>]*name="param_features"[^>]*value="([^"]+)"[^>]*\bchecked\b|'
        r'<input[^>]*\bchecked\b[^>]*name="param_features"[^>]*value="([^"]+)"',
        html,
    )
    checked_values = [first or second for first, second in checked_features]
    expected = set(MINUTE_FACTOR_IDS) | set(DEFAULT_DAILY_FEATURES)
    assert set(checked_values) == expected

    _, config, _ = strategy_mod._backtest_form_strategy(
        "LightGBM30mStrategy",
        _Form({"interval": "30m", "param_features": checked_values}),
    )
    assert set(config["features"]) == expected


def test_lightgbm_1m_wizard_allows_the_documented_monthly_default(monkeypatch):
    """FR-6002: the 1M default features are monthly, not picker factors.

    With no preset and no checkbox selection the wizard must keep the strategy
    default instead of rejecting the run; a second factor-selecting strategy
    whose defaults *are* catalog factors still requires an explicit selection.
    """
    from quantide.strategies.example.lightgbm_1m import LightGBM1MStrategy
    from quantide.web.pages import strategy as strategy_mod

    monkeypatch.setattr(
        strategy_mod.strategy_loader,
        "load_from_cache",
        lambda: {"LightGBM1MStrategy": LightGBM1MStrategy},
    )
    html = to_xml(strategy_mod.backtest_modal("LightGBM1MStrategy"))

    assert '<div data-bt-features-optional="1">' in html

    _, config, interval = strategy_mod._backtest_form_strategy(
        "LightGBM1MStrategy", _Form({"interval": "1M"})
    )
    assert interval == "1M"
    assert "features" not in config


def test_a_strategy_with_catalog_defaults_still_requires_a_selection(monkeypatch):
    from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy
    from quantide.web.pages import strategy as strategy_mod

    monkeypatch.setattr(
        strategy_mod.strategy_loader,
        "load_from_cache",
        lambda: {"LightGBM30mStrategy": LightGBM30mStrategy},
    )
    html = to_xml(strategy_mod.backtest_modal("LightGBM30mStrategy"))

    assert '<div data-bt-features-optional="1">' not in html

    with pytest.raises(ValueError, match="请选择一个因子组合，或至少勾选一个因子"):
        strategy_mod._backtest_form_strategy("LightGBM30mStrategy", _Form({"interval": "30m"}))
