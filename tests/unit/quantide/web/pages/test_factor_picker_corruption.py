"""AC-6011: corrupt wind-tunnel records degrade the factor picker, not the gate."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fasthtml.common import to_xml

from quantide.config.paths import set_app_config_dir_override
from quantide.service import factor_audit
from quantide.web.components.factor_picker import factor_picker

_BROKEN_RECORDS = '{"schema_version": "1.0", "factors": '
_NOTICE = "记录损坏"


@pytest.fixture()
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the record store at an isolated config directory."""
    directory = tmp_path / "config"
    directory.mkdir(parents=True, exist_ok=True)
    previous = set_app_config_dir_override(directory)
    yield directory
    set_app_config_dir_override(previous)


def _records_path(config_dir: Path) -> Path:
    return config_dir / "wind-tunnel-records.json"


def test_corrupt_records_render_a_notice_instead_of_raising(config_dir: Path) -> None:
    """A truncated record file must not break the picker render."""
    path = _records_path(config_dir)
    path.write_text(_BROKEN_RECORDS, encoding="utf-8")
    before = path.read_bytes()

    html = to_xml(factor_picker("1d", field="param_features"))

    assert _NOTICE in html
    assert "无法显示验证状态" in html
    assert "data-factor-picker" in html
    # Display degradation must not touch the broken file.
    assert path.read_bytes() == before


def test_records_are_read_once_per_render(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One record read per render, not one per factor row."""
    _records_path(config_dir).write_text(
        json.dumps({"schema_version": "1.0", "factors": {}}), encoding="utf-8"
    )
    calls = {"count": 0}
    original = factor_audit._load_records

    def _counting_load() -> dict[str, dict[str, object]]:
        calls["count"] += 1
        return original()

    monkeypatch.setattr(factor_audit, "_load_records", _counting_load)

    html = to_xml(factor_picker("1d", field="param_features"))

    assert 'data-factor-picker="1"' in html
    assert calls["count"] == 1


def test_corrupt_records_are_read_only_once_per_render(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken store is read once, then rendered as unknown."""
    _records_path(config_dir).write_text(_BROKEN_RECORDS, encoding="utf-8")
    calls = {"count": 0}

    def _broken_load() -> dict[str, dict[str, object]]:
        calls["count"] += 1
        raise ValueError("因子风洞记录损坏或无法读取")

    monkeypatch.setattr(factor_audit, "_load_records", _broken_load)

    html = to_xml(factor_picker("1d", field="param_features"))

    assert calls["count"] == 1
    assert _NOTICE in html


def test_healthy_records_keep_their_badges(config_dir: Path) -> None:
    """A readable record store still renders the normal badge states."""
    _records_path(config_dir).write_text(
        json.dumps({"schema_version": "1.0", "factors": {}}), encoding="utf-8"
    )

    html = to_xml(factor_picker("1d", field="param_features"))

    assert _NOTICE not in html
    assert 'data-wind-tunnel="UNVERIFIED"' in html


def test_corrupt_records_degrade_the_preset_page(config_dir: Path) -> None:
    """The real factor-combination page renders instead of returning 500."""
    from quantide.web.pages import strategy_presets

    path = _records_path(config_dir)
    path.write_text(_BROKEN_RECORDS, encoding="utf-8")
    before = path.read_bytes()

    html = to_xml(strategy_presets.preset_index(None, {"auth": "admin"}))

    assert _NOTICE in html
    assert "无法显示验证状态" in html
    assert path.read_bytes() == before


def test_corrupt_records_still_reject_the_execution_gate(config_dir: Path) -> None:
    """Unknown badge state must never be treated as a pass by the gate."""
    from quantide.factors.registry import resolve_feature_selection

    _records_path(config_dir).write_text(_BROKEN_RECORDS, encoding="utf-8")

    with pytest.raises((ValueError, RuntimeError)):
        resolve_feature_selection(["bias_5"], "1d")


def test_non_object_record_entry_is_a_parse_error(config_dir: Path) -> None:
    """A parseable file with a non-object entry is corruption, not a crash."""
    _records_path(config_dir).write_text(
        json.dumps({"schema_version": "1.0", "factors": {"bias_5": "oops"}}),
        encoding="utf-8",
    )

    html = to_xml(factor_picker("1d", field="param_features"))

    assert _NOTICE in html
    with pytest.raises(ValueError):
        factor_audit.factor_wind_tunnel_badge("bias_5")


def test_preset_page_survives_a_real_http_request(config_dir: Path, tmp_path: Path) -> None:
    """Real app + real request: 200 with the notice, record file untouched."""
    from starlette.testclient import TestClient

    from quantide.app_factory import create_app
    from tests.e2e.support.auth_fixture import sign_in_test_admin

    app = create_app(app_config_dir=config_dir, enforce_single_instance=False)
    path = _records_path(config_dir)
    path.write_text(_BROKEN_RECORDS, encoding="utf-8")
    before = path.read_bytes()

    with TestClient(app) as client:
        sign_in_test_admin(client)
        response = client.get("/strategy/presets")

    assert response.status_code == 200
    assert _NOTICE in response.text
    assert path.read_bytes() == before
