"""AC-6007: BaoStock usage notice on the 30-minute surfaces (wizard + data source)."""

from __future__ import annotations

import datetime
import json
from pathlib import Path

import pytest

from quantide.web.pages.wizard_state import DATA_INIT_FORM_FIELDS

NOW = datetime.datetime(2026, 1, 5, 12, 0)


def _wizard_state(mode: str) -> dict[str, object]:
    return {
        DATA_INIT_FORM_FIELDS["epoch"]: "2005-01-01",
        DATA_INIT_FORM_FIELDS["data_source"]: "tushare",
        DATA_INIT_FORM_FIELDS["tushare_token"]: "token",
        DATA_INIT_FORM_FIELDS["history_years"]: 1,
        DATA_INIT_FORM_FIELDS["minute30_mode"]: mode,
    }


def _seed_budget(tmp_path: Path, payload: object) -> Path:
    path = tmp_path / "baostock-budget.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest.fixture()
def fixed_now(monkeypatch):
    from quantide.service import baostock_usage

    real = baostock_usage.read_local_usage

    def _read(path=None):
        return real(path=path, now=NOW)

    monkeypatch.setattr(baostock_usage, "read_local_usage", _read)
    return monkeypatch


@pytest.mark.parametrize("mode", ["example_pool", "all_shsz"])
def test_wizard_step5_shows_local_usage_and_unknown_remote_quota(
    tmp_path: Path, fixed_now, mode: str
) -> None:
    from quantide.web.pages import wizard_step_views

    fixed_now.setattr(
        "quantide.service.baostock_usage.budget_path",
        lambda: _seed_budget(tmp_path, {"day": NOW.date().isoformat(), "used": 42}),
    )

    html = str(wizard_step_views.Step5_DataSetup(_wizard_state(mode)))

    assert "本地观测" in html
    assert "42" in html
    assert "BaoStock 未提供公开额度接口" in html
    assert "远端剩余预算无法展示" in html
    assert "剩余预算 " not in html
    assert str(tmp_path) not in html


def test_wizard_step5_degrades_when_record_is_corrupt(tmp_path: Path, fixed_now) -> None:
    from quantide.web.pages import wizard_step_views

    path = tmp_path / "baostock-budget.json"
    path.write_text('{"day": "2026-01-05", "used": ', encoding="utf-8")
    fixed_now.setattr("quantide.service.baostock_usage.budget_path", lambda: path)

    html = str(wizard_step_views.Step5_DataSetup(_wizard_state("all_shsz")))

    assert "本地观测" in html
    assert "无法读取" in html
    assert "远端剩余预算无法展示" in html
    assert str(path) not in html


def test_wizard_step5_says_no_record_without_inventing_numbers(tmp_path: Path, fixed_now) -> None:
    from quantide.web.pages import wizard_step_views

    fixed_now.setattr(
        "quantide.service.baostock_usage.budget_path", lambda: tmp_path / "absent.json"
    )

    html = str(wizard_step_views.Step5_DataSetup(_wizard_state("all_shsz")))

    assert "今日尚无 BaoStock 请求记录" in html
    assert "远端剩余预算无法展示" in html


def test_datasource_page_shows_local_usage_and_unknown_remote_quota(
    tmp_path: Path, fixed_now
) -> None:
    from quantide.web.pages.system import datasource

    fixed_now.setattr(
        "quantide.service.baostock_usage.budget_path",
        lambda: _seed_budget(tmp_path, {"day": NOW.date().isoformat(), "used": 7}),
    )

    card = str(
        datasource._build_config_card(
            {"data_source": "baostock", "tushare_token": "", "epoch": "2005-01-01"}
        )
    )

    assert "本地观测" in card
    assert "7" in card
    assert "BaoStock 未提供公开额度接口" in card
    assert "远端剩余预算无法展示" in card
    assert str(tmp_path) not in card


def test_datasource_page_degrades_on_corrupt_record(tmp_path: Path, fixed_now) -> None:
    from quantide.web.pages.system import datasource

    path = tmp_path / "baostock-budget.json"
    path.write_text("not json", encoding="utf-8")
    fixed_now.setattr("quantide.service.baostock_usage.budget_path", lambda: path)

    card = str(
        datasource._build_config_card(
            {"data_source": "baostock", "tushare_token": "", "epoch": "2005-01-01"}
        )
    )

    assert "无法读取" in card
    assert "远端剩余预算无法展示" in card


def test_notice_component_survives_an_unexpected_reader_failure(fixed_now) -> None:
    from quantide.web.components import baostock_usage as component

    def _explode(_path=None):
        raise RuntimeError("boom")

    fixed_now.setattr("quantide.service.baostock_usage.read_local_usage", _explode)

    html = component.baostock_usage_notice(notice_id="baostock-usage-notice").__html__()

    assert "无法读取" in html
    assert "远端剩余预算无法展示" in html
    assert "boom" not in html
