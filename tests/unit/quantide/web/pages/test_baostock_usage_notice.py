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


WIZARD_FRIENDLY_HINT = (
    "30分钟线由 BaoStock 提供，在请求时可能受限额影响，建议保持默认以便快速演示；"
    "后续可在系统设置中打开"
)


@pytest.mark.parametrize("mode", ["example_pool", "all_shsz"])
def test_wizard_step5_shows_friendly_minute30_hint(
    tmp_path: Path, fixed_now, mode: str
) -> None:
    from quantide.web.pages import wizard_step_views

    fixed_now.setattr(
        "quantide.service.baostock_usage.budget_path",
        lambda: _seed_budget(tmp_path, {"day": NOW.date().isoformat(), "used": 42}),
    )

    html = str(wizard_step_views.Step5_DataSetup(_wizard_state(mode)))

    assert WIZARD_FRIENDLY_HINT in html
    assert "本地观测" not in html
    assert str(tmp_path) not in html


def test_wizard_step5_degrades_when_record_is_corrupt(tmp_path: Path, fixed_now) -> None:
    from quantide.web.pages import wizard_step_views

    path = tmp_path / "baostock-budget.json"
    path.write_text('{"day": "2026-01-05", "used": ', encoding="utf-8")
    fixed_now.setattr("quantide.service.baostock_usage.budget_path", lambda: path)

    html = str(wizard_step_views.Step5_DataSetup(_wizard_state("all_shsz")))

    assert WIZARD_FRIENDLY_HINT in html
    assert str(path) not in html


def test_wizard_step5_says_friendly_hint_without_internal_budget_jargon(
    tmp_path: Path, fixed_now
) -> None:
    from quantide.web.pages import wizard_step_views

    fixed_now.setattr(
        "quantide.service.baostock_usage.budget_path", lambda: tmp_path / "absent.json"
    )

    html = str(wizard_step_views.Step5_DataSetup(_wizard_state("all_shsz")))

    assert WIZARD_FRIENDLY_HINT in html
    assert "今日尚无 BaoStock 请求记录" not in html


def test_datasource_page_hides_baostock_diagnostic_when_not_throttled(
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

    assert "baostock-usage-notice" not in card
    assert "限流保护" not in card
    assert "本地观测" not in card
    assert str(tmp_path) not in card


def test_datasource_page_shows_baostock_diagnostic_only_when_throttled(
    tmp_path: Path, fixed_now
) -> None:
    from quantide.web.pages.system import datasource

    fixed_now.setattr(
        "quantide.service.baostock_usage.budget_path",
        lambda: _seed_budget(
            tmp_path,
            {
                "day": NOW.date().isoformat(),
                "used": 123,
                "blocked_until": "2026-01-05T14:30:00",
            },
        ),
    )

    card = str(
        datasource._build_config_card(
            {"data_source": "baostock", "tushare_token": "", "epoch": "2005-01-01"}
        )
    )

    assert "BaoStock 限流诊断" in card
    assert "123" in card
    assert "2026-01-05T14:30:00" in card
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

    assert "baostock-usage-notice" not in card
    assert str(path) not in card


def test_notice_component_survives_an_unexpected_reader_failure(fixed_now) -> None:
    from quantide.web.components import baostock_usage as component

    def _explode(_path=None):
        raise RuntimeError("boom")

    fixed_now.setattr("quantide.service.baostock_usage.read_local_usage", _explode)

    assert component.baostock_usage_notice(notice_id="baostock-usage-notice") is None
