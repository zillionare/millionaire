"""Factor-combination page and server-side selection rules."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fasthtml.common import to_xml
from starlette.datastructures import FormData

from quantide.service import factor_presets
from quantide.service.factor_presets import save_preset
from quantide.web.pages import strategy_presets


class _FakeRequest:
    def __init__(self, form: FormData) -> None:
        self._form = form
        self.query_params: dict[str, str] = {}

    async def form(self) -> FormData:
        return self._form


@pytest.fixture
def preset_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(factor_presets, "ensure_app_config_dir", lambda: tmp_path)
    return tmp_path


def _page() -> str:
    return to_xml(strategy_presets.preset_index(None, {"auth": "admin"}))


def test_sidebar_and_copy_use_factor_combination(preset_home: Path) -> None:
    html = _page()

    assert "因子组合与对比" in html
    assert "因子预设" not in html
    assert "新建因子组合" in html


def test_examples_are_rows_in_the_main_table_with_a_badge(preset_home: Path) -> None:
    html = _page()

    table_start = html.index("<table")
    table_end = html.index("</table>")
    table = html[table_start:table_end]
    assert "机器学习选股" in table
    assert "动量与趋势反转" in table
    assert table.count("示例") >= 2
    assert 'action="/strategy/presets/examples/momentum_trend_reversal/save"' in table
    # Examples never offer a delete control.
    assert 'action="/strategy/presets/momentum_trend_reversal/delete"' not in table
    assert not list((preset_home / "presets").glob("*.json"))


def test_user_combination_delete_uses_outline_style(preset_home: Path) -> None:
    save_preset("user_combo", "User Combo", ["ma20_slope"])

    html = _page()

    assert 'action="/strategy/presets/user_combo/delete"' in html
    assert "q-btn--outline-brand" in html


def test_new_combination_dialog_has_two_steps_and_no_label_binding(preset_home: Path) -> None:
    html = _page()

    assert 'id="factor-combination-dialog"' in html
    assert 'data-combo-step="1"' in html
    assert 'data-combo-step="2"' in html
    assert 'name="preset_id"' in html
    assert 'name="name"' in html
    assert 'name="features"' in html
    assert "label_kind" not in html


def test_new_combination_dialog_uses_div_overlay_not_native_dialog(preset_home: Path) -> None:
    """PicoCSS 会给 <dialog> 强制 100% 宽高和横向 flex，必须改用 Div 遮罩。"""
    html = to_xml(strategy_presets._new_combination_dialog())

    assert "<dialog" not in html
    assert "showModal" not in html
    assert "q-modal-overlay" in html
    assert "q-modal max-w-3xl" in html
    assert 'id="factor-combination-dialog"' in html
    assert 'role="dialog"' in html
    assert 'aria-modal="true"' in html
    assert "hidden" in html
    # 卡片内部结构沿用统一弹窗的头部/正文/底部语义。
    assert "q-modal__header" in html
    assert "combo-dialog__footer" in html


def test_combination_wizard_script_toggles_hidden_and_closes_on_overlay_or_escape() -> None:
    script = strategy_presets._WIZARD_SCRIPT

    assert "root.hidden = false;" in script
    assert "root.hidden = true;" in script
    assert "root.showModal" not in script
    assert "root.close(" not in script
    assert "form.closest('#factor-combination-dialog')" in script
    assert "form.closest('dialog')" not in script
    assert "closeFactorCombination();" in script
    assert "event.key !== 'Escape'" in script
    assert "target.id === 'factor-combination-dialog'" in script


def test_new_combination_form_posts_and_validates_on_submit(preset_home: Path) -> None:
    html = to_xml(strategy_presets._new_combination_dialog())
    start = html.index("<form")
    form_tag = html[start : html.index(">", start) + 1]

    assert 'method="post"' in form_tag
    assert 'action="/strategy/presets/create"' in form_tag
    assert "onsubmit=" in form_tag
    # Server-side rendering must not pre-bind submit handling to the button:
    # disabling a submit button from its click handler cancels submission.
    buttons = html[html.index("<button") :]
    assert 'onclick="return factorCombinationSubmit' not in buttons


def test_create_combination_rejects_empty_factor_list(preset_home: Path) -> None:
    response = asyncio.run(
        strategy_presets.preset_create(
            _FakeRequest(FormData([("preset_id", "combo_one"), ("name", "名称")]))
        )
    )

    assert response.status_code == 303
    assert "error=" in response.headers["location"]
    assert not list((preset_home / "presets").glob("*.json"))


def test_create_combination_rejects_invalid_id(preset_home: Path) -> None:
    response = asyncio.run(
        strategy_presets.preset_create(
            _FakeRequest(
                FormData(
                    [
                        ("preset_id", "Bad ID!"),
                        ("name", "名称"),
                        ("features", "ma20_slope"),
                    ]
                )
            )
        )
    )

    assert "error=" in response.headers["location"]
    assert "preset_id" in response.headers["location"]


def test_create_combination_does_not_overwrite_existing(preset_home: Path) -> None:
    save_preset("combo_existing", "Original", ["ma20_slope"])

    response = asyncio.run(
        strategy_presets.preset_create(
            _FakeRequest(
                FormData(
                    [
                        ("preset_id", "combo_existing"),
                        ("name", "Hijack"),
                        ("features", "bias_5"),
                    ]
                )
            )
        )
    )

    assert "error=" in response.headers["location"]
    assert factor_presets.load_preset("combo_existing").name == "Original"


def test_create_combination_rejects_builtin_example_id(preset_home: Path) -> None:
    response = asyncio.run(
        strategy_presets.preset_create(
            _FakeRequest(
                FormData(
                    [
                        ("preset_id", "momentum_trend_reversal"),
                        ("name", "Copy"),
                        ("features", "ma20_slope"),
                    ]
                )
            )
        )
    )

    assert "error=" in response.headers["location"]


def test_create_combination_rejects_fail_factor(preset_home: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(
        factor_presets,
        "factor_wind_tunnel_badge",
        lambda factor_id: SimpleNamespace(badge_status="FAIL"),
    )

    response = asyncio.run(
        strategy_presets.preset_create(
            _FakeRequest(
                FormData(
                    [
                        ("preset_id", "combo_blocked"),
                        ("name", "Blocked"),
                        ("features", "ma20_slope"),
                    ]
                )
            )
        )
    )

    assert "error=" in response.headers["location"]
    assert not list((preset_home / "presets").glob("combo_blocked.json"))


def test_delete_endpoint_refuses_builtin_examples(preset_home: Path) -> None:
    response = strategy_presets.preset_delete(None, "momentum_trend_reversal")

    assert response.status_code == 303
    assert "error=" in response.headers["location"]


def test_create_combination_persists_valid_input(preset_home: Path) -> None:
    response = asyncio.run(
        strategy_presets.preset_create(
            _FakeRequest(
                FormData(
                    [
                        ("preset_id", "combo_valid"),
                        ("name", "Valid"),
                        ("features", "ma20_slope"),
                        ("features", "bias_5"),
                    ]
                )
            )
        )
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/strategy/presets"
    saved = factor_presets.load_preset("combo_valid")
    assert saved.features == ("ma20_slope", "bias_5")
    assert saved.label_kind is None


def test_copy_edit_roundtrip_and_compare_to_immutable_example(preset_home, monkeypatch):
    import lxml.html
    from quantide.service import research_backtest, research_cli
    from tests.e2e.support.system_settings_session import system_settings_e2e_session

    base = "momentum_trend_reversal"
    key = f"{base}_copy"
    example = factor_presets.load_example_preset(base)
    calls = []

    def backtest(strategy_id, **kwargs):
        preset = kwargs["preset"]
        calls.append(preset)
        return dict(
            portfolio_id=preset.preset_id,
            preset_id=preset.preset_id,
            turnover=0,
            metrics={"annual_return": 0 if len(calls) == 1 else 0.03, "sharpe": 0},
            total_fees=0,
            equity_curve=[],
        )

    with system_settings_e2e_session() as session:
        client = session.client
        url = "/strategy/presets"
        first = lxml.html.fromstring(client.get(url).text)
        assert len(first.xpath('//select[@name="baseline"]/option')) == 2
        assert first.xpath('//table//button[normalize-space()="复制"]')
        copy = client.post(f"{url}/examples/{base}/save", follow_redirects=False)
        assert copy.status_code == 303 and copy.headers["location"] == f"{url}?edit={key}"
        page = lxml.html.fromstring(client.get(copy.headers["location"]).text)
        dialog = page.get_element_by_id("factor-combination-dialog")
        assert "hidden" not in dialog.attrib
        assert dialog.xpath('.//input[@name="preset_id" and @readonly]/@value') == [key]
        assert set(dialog.xpath('.//input[@name="features" and @checked]/@value')) == set(
            example.features
        )
        revision = dialog.xpath('.//input[@name="revision"]/@value')[0]
        action = dialog.xpath(".//form/@action")[0]
        data = {"revision": revision, "features": list(example.features[:-1]), "name": "我的组合"}
        saved = client.post(action, data=data, follow_redirects=False)
        assert saved.headers["location"] == url
        current = factor_presets.load_preset(key)
        assert current.features == example.features[:-1] and current.name == "我的组合"
        assert current.label_kind is None and current.preset_hash != revision
        assert factor_presets.load_example_preset(base) == example
        table = lxml.html.fromstring(client.get(url).text)
        cell = table.xpath("//table/tbody/tr[last()]/td[5]")[0]
        assert cell.text_content().strip() == current.updated_at[:10]
        assert cell.get("title") == current.updated_at.replace("T", " ")
        assert table.xpath(f'//a[@href="{url}?edit={key}"]')
        stale = client.post(action, data={**data, "name": "旧窗口"}, follow_redirects=False)
        assert "error=" in stale.headers["location"]
        assert factor_presets.load_preset(key).name == current.name
        monkeypatch.setattr(research_backtest, "run_single_backtest", backtest)
        monkeypatch.setattr(research_cli, "_ensure_data", lambda: None)
        report = client.post(
            url + "/ablation/run",
            data=dict(
                baseline="example:" + base,
                variant=key,
                start="2024-01-03",
                end="2024-03-01",
                principal="5000",
            ),
        )
        assert [item.features for item in calls] == [example.features, current.features]
        assert "基准：动量与趋势反转" in report.text and "我的组合" in report.text
        assert "+3.00 个百分点" in report.text and "0.00%" in report.text


def test_edit_preserves_cli_metadata_order_and_revalidates(preset_home, monkeypatch):
    from types import SimpleNamespace

    update = factor_presets.update_factor_combination
    saved = save_preset(
        "custom30",
        "名称",
        ["m30_open_return", "ma20_slope"],
        strategy_id="LightGBM30mStrategy",
        description="参数",
        strategy_params={"top_k": 8},
        label_kind="cs_rank",
    )
    for name, features in [(" ", ["ma20_slope"]), ("空", []), ("未知", ["missing"])]:
        with pytest.raises(ValueError):
            update(saved.preset_id, name, features, saved.preset_hash)
    with pytest.raises(ValueError, match="只读"):
        update("momentum_trend_reversal", "只读", ["ma20_slope"], "")
    edited = update(
        saved.preset_id, "新名称", ["ma20_slope", "m30_open_return", "bias_5"], saved.preset_hash
    )
    assert edited.features == (*saved.features, "bias_5")
    for name in (
        "strategy_id",
        "bar_interval",
        "strategy_params",
        "description",
        "alignment_rule",
        "label_kind",
    ):
        assert getattr(saved, name) == getattr(edited, name)
    monkeypatch.setattr(
        factor_presets, "factor_wind_tunnel_badge", lambda _: SimpleNamespace(badge_status="FAIL")
    )
    with pytest.raises(ValueError, match="FAIL"):
        update(saved.preset_id, "失败", ["bias_5"], edited.preset_hash)
    assert factor_presets.load_preset(saved.preset_id, validate=False) == edited


@pytest.mark.parametrize(
    "variants,principal",
    [
        ([], "1"),
        (["base"], "1"),
        (["valid"], "nan"),
        (["valid"], "0"),
        (["a", "b", "c", "d", "e", "f"], "1"),
        (["aa", "aa"], "1"),
    ],
)
def test_invalid_comparison_never_starts_or_truncates(variants, principal, monkeypatch):
    monkeypatch.setattr(
        strategy_presets, "run_ablation", lambda _: pytest.fail("invalid comparison ran")
    )
    form = FormData(
        [
            ("baseline", "base"),
            ("start", "2024-01-01"),
            ("end", "2024-02-01"),
            ("principal", principal),
            *[("variant", key) for key in variants],
        ]
    )
    response = asyncio.run(strategy_presets.preset_ablation_run(_FakeRequest(form)))
    assert response.status_code == 303 and "error=" in response.headers["location"]
