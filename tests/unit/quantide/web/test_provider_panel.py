"""Data-source provider panel: verdict badges, ownership and enablement."""

from __future__ import annotations

from pathlib import Path

import pytest

from quantide.web.pages.provider_panel import (
    DATASET_ORDER,
    enable_from_form,
    provider_panel,
    status_badge,
)


def _html(node) -> str:
    return str(node)


def _listing(status: str = "PASS", *, enabled: dict[str, str] | None = None) -> dict:
    return {
        "providers": [
            {
                "provider_id": "good_st",
                "status": status,
                "capabilities": [
                    {"dataset": "st_status", "markets": ["SH", "SZ"], "interval": None}
                ],
            }
        ],
        "enabled": enabled or {},
        "skipped": [],
    }


def test_panel_renders_one_row_per_market():
    html = _html(provider_panel(_listing()))
    assert html.count("st_status") >= 2
    assert "good_st" in html
    assert "data-provider-panel" in html


def test_panel_marks_the_enabled_owner():
    html = _html(provider_panel(_listing(enabled={"st_status|SH|-": "good_st"})))
    assert "已启用" in html


def test_panel_shows_another_owner():
    html = _html(provider_panel(_listing(enabled={"st_status|SH|-": "other_st"})))
    assert "other_st" in html
    assert "已启用" not in html


@pytest.mark.parametrize(
    ("status", "label"),
    [
        ("PASS", "通过"),
        ("FAIL", "未通过"),
        ("INCONCLUSIVE", "证据不足"),
        ("STALE", "已过期"),
        ("UNVERIFIED", "未检验"),
    ],
)
def test_status_badge_covers_five_states(status, label):
    html = _html(status_badge(status))
    assert label in html
    assert status in html


def test_panel_empty_state_points_to_the_cli():
    html = _html(provider_panel({"providers": [], "enabled": {}, "skipped": []}))
    assert "provider init" in html
    assert "data-provider-empty" in html


def test_panel_lists_skipped_files():
    listing = _listing()
    listing["skipped"] = [{"path": "/x/bad.py", "reason": "SyntaxError", "detail": "line 1"}]
    html = _html(provider_panel(listing))
    assert "bad.py" in html
    assert "SyntaxError" in html
    assert "data-provider-skipped" in html


def test_panel_never_renders_a_token():
    html = _html(provider_panel(_listing()))
    assert "token" not in html.lower()


def test_dataset_order_matches_the_contract():
    assert DATASET_ORDER[:6] == (
        "calendar",
        "security_list",
        "bars:1d",
        "st_status",
        "limit_price",
        "adj_factor",
    )


def test_enable_from_form_rejects_unknown_provider(tmp_path, monkeypatch):
    from quantide.config.paths import set_app_config_dir_override

    previous = set_app_config_dir_override(tmp_path)
    try:
        message = enable_from_form("ghost", "st_status", "SH", None)
    finally:
        set_app_config_dir_override(previous)
    assert message.startswith("启用失败")


def test_enable_from_form_writes_the_shared_registry(tmp_path):
    from quantide.config.paths import set_app_config_dir_override
    from quantide.data.datasets.ports import DatasetCapability
    from quantide.data.datasets.registry import load_registry, record_check

    previous = set_app_config_dir_override(tmp_path)
    try:
        record_check(
            provider_id="good_st",
            version="1.0",
            source_hash="h",
            sample_version="v1",
            checker_version="1.0",
            fingerprint="fp",
            status="PASS",
            capabilities=(DatasetCapability(dataset="st_status", markets=("SH",)),),
        )
        message = enable_from_form("good_st", "st_status", "SH", None)
        assert load_registry().enabled["st_status|SH|-"] == "good_st"
    finally:
        set_app_config_dir_override(previous)
    assert "已启用" in message


def test_interval_mismatch_is_rejected(tmp_path):
    from quantide.config.paths import set_app_config_dir_override
    from quantide.data.datasets.ports import DatasetCapability
    from quantide.data.datasets.registry import record_check

    previous = set_app_config_dir_override(tmp_path)
    try:
        record_check(
            provider_id="good_st",
            version="1.0",
            source_hash="h",
            sample_version="v1",
            checker_version="1.0",
            fingerprint="fp",
            status="PASS",
            capabilities=(DatasetCapability(dataset="st_status", markets=("SH",)),),
        )
        message = enable_from_form("good_st", "st_status", "SH", "1d")
    finally:
        set_app_config_dir_override(previous)
    assert message.startswith("启用失败")
