"""Web preset page and async ablation bridge for WP-3."""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest
from fasthtml.common import to_xml
from starlette.datastructures import FormData

from quantide.service import factor_presets
from quantide.service.factor_presets import save_preset
from quantide.web.pages import strategy_presets


class _FakeRequest:
    def __init__(self, form: FormData) -> None:
        self._form = form

    async def form(self) -> FormData:
        return self._form


@pytest.fixture
def preset_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(factor_presets, "ensure_app_config_dir", lambda: tmp_path)
    return tmp_path


def test_preset_page_lists_persisted_preset(preset_home: Path) -> None:
    save_preset("web_preset", "Web Preset", ["ma20_slope"])

    html = to_xml(strategy_presets.preset_index(None, {"auth": "admin"}))

    assert "web_preset" in html
    assert "组合回测对比" in html


def test_preset_route_precedes_strategy_detail() -> None:
    from quantide.web.pages.strategy import strategy_app

    paths = [getattr(route, "path", "") for route in strategy_app.routes]
    assert paths.index("/presets") < paths.index("/{name}")


def test_ablation_route_runs_calculation_in_worker_thread(
    preset_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    save_preset("base", "Base", ["ma20_slope"])
    save_preset("variant", "Variant", ["ma20_slope", "bias_5"])
    report = {
        "spec": {
            "baseline_preset_id": "base",
            "variant_preset_ids": ["variant"],
            "start": "2024-01-02",
            "end": "2024-01-31",
            "principal": 1_000_000.0,
            "commission": 0.0001,
            "stamp_tax": 0.0005,
            "seed": 42,
        },
        "baseline": {},
        "variants": [
            {
                "preset_id": "variant",
                "annual_return": 0.12,
                "annual_excess": 0.02,
                "max_drawdown": -0.1,
                "sharpe": 1.2,
                "calmar": 0.8,
                "turnover": 2.0,
                "total_fees": 100.0,
            }
        ],
        "diagnostics": [],
    }
    called: list[Any] = []

    def fake_ablation(spec: Any) -> dict[str, Any]:
        called.append(spec)
        return report

    monkeypatch.setattr(strategy_presets, "run_ablation", fake_ablation)
    form = FormData(
        [
            ("baseline", "base"),
            ("variant", "variant"),
            ("start", "2024-01-02"),
            ("end", "2024-01-31"),
            ("principal", "1000000"),
        ]
    )

    html = to_xml(asyncio.run(strategy_presets.preset_ablation_run(_FakeRequest(form))))

    assert called[0].baseline_preset_id == "base"
    assert called[0].start == dt.date(2024, 1, 2)
    assert "variant" in html
    assert "+2.00 个百分点" in html


def test_ablation_route_refuses_strict_removal_until_subprocess_isolation(
    preset_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    save_preset(
        "m30_full",
        "30m full",
        ["m30_vwap_dev", "ma20_slope"],
        strategy_id="LightGBM30mStrategy",
        strategy_params={"pool": [f"{i:06d}.SZ" for i in range(20)]},
    )
    called: list[Any] = []

    def fake_ablation(spec: Any) -> dict[str, Any]:
        called.append(spec)
        return {}

    monkeypatch.setattr(strategy_presets, "run_ablation", fake_ablation)
    form = FormData(
        [
            ("baseline", "m30_full"),
            ("start", "2024-01-02"),
            ("end", "2024-01-31"),
            ("principal", "1000000"),
            ("remove_source_interval", "1d"),
        ]
    )

    response = asyncio.run(strategy_presets.preset_ablation_run(_FakeRequest(form)))

    assert called == []
    assert response.status_code == 303
    assert response.headers["location"].startswith("/strategy/presets?error=")
    message = unquote(response.headers["location"].split("error=", 1)[1])
    assert "严格源周期消融" in message
    assert "process_runner" in message
    assert "spawn" in message
    assert "--remove-source-interval" in message

    html = to_xml(strategy_presets.preset_index(_FakeRequest(FormData()), {"auth": "admin"}))
    assert "严格源周期消融" not in html
    assert 'name="remove_source_interval"' not in html


def test_preset_selector_lists_examples_and_user_combinations(preset_home: Path) -> None:
    from quantide.web.pages.strategy_backtest_views import _preset_selector

    save_preset("web_preset", "Web Preset", ["ma20_slope"], label_kind="cs_rank")
    html = to_xml(_preset_selector())

    assert 'name="preset_id"' in html
    assert 'data-factor-preset' in html
    assert "不使用组合" in html
    assert 'value="example:momentum_trend_reversal"' in html
    assert 'value="web_preset"' in html
    assert 'data-features=\'["ma20_slope"]\'' in html
    assert "管理组合" in html


def test_preset_page_offers_both_examples_without_persisting_them(preset_home: Path) -> None:
    html = to_xml(strategy_presets.preset_index(None, {"auth": "admin"}))

    assert "机器学习选股" in html
    assert "动量与趋势反转" in html
    assert 'action="/strategy/presets/examples/momentum_trend_reversal/save"' in html
    assert not list((preset_home / "presets").glob("*.json")), "rendering must not save presets"


def test_copying_an_example_from_the_page_creates_a_new_combination(preset_home: Path) -> None:
    response = strategy_presets.preset_example_save("ml_stock_selection_daily")

    assert response.status_code == 303
    copied = list((preset_home / "presets").glob("ml_stock_selection_daily_copy.json"))
    assert copied
    saved = factor_presets.load_preset("ml_stock_selection_daily_copy")
    assert saved.name == "机器学习选股 副本"
    assert saved.label_kind is None
    # The read-only example itself is never written.
    assert not (preset_home / "presets" / "ml_stock_selection_daily.json").exists()


def test_copying_an_example_twice_never_overwrites(preset_home: Path) -> None:
    strategy_presets.preset_example_save("momentum_trend_reversal")
    strategy_presets.preset_example_save("momentum_trend_reversal")

    copies = sorted(path.stem for path in (preset_home / "presets").glob("*.json"))
    assert copies == ["momentum_trend_reversal_copy", "momentum_trend_reversal_copy2"]
