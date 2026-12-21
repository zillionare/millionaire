"""Data-source provider panel: verdict badges, ownership and enablement."""

from __future__ import annotations

import pytest

from tests.support.provider_fixture import adapt_provider_source, all_caps

from tests.support.provider_fixture import adapt_provider_source, all_caps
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
        ("ACCEPTED", "已接受轻微差异"),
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


def test_panel_shows_why_a_verdict_is_stale():
    listing = _listing("STALE")
    listing["providers"][0]["stale_reason"] = "同版本样本集内容摘要已变化"
    html = _html(provider_panel(listing))
    assert "data-provider-stale-reason" in html
    assert "同版本样本集内容摘要已变化" in html


def test_panel_never_renders_a_token():
    html = _html(provider_panel(_listing()))
    assert "token" not in html.lower()


def test_panel_dataset_order_matches_the_contract():
    assert DATASET_ORDER == (
        "calendar",
        "security_list",
        "bars:1d",
        "adj_factor",
        "limit_price",
        "bars:30m",
        "st_status",
    )


def test_panel_offers_ghost_connect_or_switch_only_when_not_owned():
    listing = _listing()
    html = _html(provider_panel(listing))
    assert "接入" in html
    assert "/system/datasource/provider/connect" in html
    assert "q-btn q-btn--sm q-btn--ghost" in html

    switched = _listing(enabled={"st_status|SH|-": "other_st"})
    html = _html(provider_panel(switched))
    assert "切换" in html and "接入" in html

    owned = _listing(
        enabled={"st_status|SH|-": "good_st", "st_status|SZ|-": "good_st"}
    )
    assert "/system/datasource/provider/connect" not in _html(provider_panel(owned))

    stale = _html(provider_panel(_listing("STALE")))
    assert "/system/datasource/provider/connect" not in stale


def test_connect_from_form_reuses_switch_service(monkeypatch):
    from quantide.service import provider_switch
    from quantide.web.pages.provider_panel import connect_from_form

    monkeypatch.setattr(
        provider_switch,
        "connect_provider",
        lambda provider_id: {
            "status": "succeeded",
            "enabled_keys": ["bars:1d|SH|1d"],
            "factor_rebase": {"assets": [{"asset": "600000.SH", "multiplier": 2.0}]},
            "sync_task": {"task_id": "task-9"},
        },
    )
    monkeypatch.setattr(provider_switch, "clear_preview_cache", lambda: None)
    message = connect_from_form("good_st")
    assert "已接入 good_st" in message
    assert "复权因子" in message and "task-9" in message

    monkeypatch.setattr(
        provider_switch,
        "connect_provider",
        lambda provider_id: {
            "status": "failed",
            "error": "缺少必需数据集 calendar",
            "rolled_back": True,
            "sync_task": None,
        },
    )
    failed = connect_from_form("good_st")
    assert failed.startswith("接入失败")
    assert "缺少必需数据集 calendar" in failed and "已回滚" in failed


def test_enable_from_form_rejects_unknown_provider(tmp_path, monkeypatch):
    from quantide.config.paths import set_app_config_dir_override

    previous = set_app_config_dir_override(tmp_path)
    try:
        message = enable_from_form("ghost", "st_status", "SH", None)
    finally:
        set_app_config_dir_override(previous)
    assert message.startswith("启用失败")


_PROVIDER = '''
from __future__ import annotations

import polars as pl

from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin
from quantide.data.datasets.schema import empty_frame


def read(request: DatasetRequest) -> pl.DataFrame:
    return empty_frame(request.dataset)


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id={provider_id!r},
    version="1.0",
    capabilities=(DatasetCapability(dataset="st_status", markets=("SH",)),),
    read=read,
)
'''


def _pass_record(tmp_path, provider_id="good_st"):
    from quantide.data.datasets.ports import DatasetCapability
    from quantide.data.datasets.registry import record_check, source_hash_for
    from quantide.data.datasets.samples import SAMPLE_VERSION, load_manifest
    from quantide.data.datasets.wind_tunnel import CHECKER_VERSION, provider_fingerprint

    provider_file = tmp_path / "providers" / f"{provider_id}.py"
    provider_file.parent.mkdir(parents=True, exist_ok=True)
    provider_file.write_text(
        adapt_provider_source(_PROVIDER.format(provider_id=provider_id), provider_file.parent),
        encoding="utf-8",
    )
    capabilities = all_caps(("SH",))
    source_hash = source_hash_for(provider_file)
    sample_digest = load_manifest().sample_digest
    record_check(
        provider_id=provider_id,
        version="1.0",
        source_hash=source_hash,
        sample_version=SAMPLE_VERSION,
        sample_digest=sample_digest,
        checker_version=CHECKER_VERSION,
        fingerprint=provider_fingerprint(
            source_hash=source_hash,
            capabilities=capabilities,
            sample_version=SAMPLE_VERSION,
            sample_digest=sample_digest,
            checker_version=CHECKER_VERSION,
        ),
        status="PASS",
        capabilities=capabilities,
    )
    return provider_file


def test_enable_from_form_writes_the_shared_registry(tmp_path):
    from quantide.config.paths import set_app_config_dir_override
    from quantide.data.datasets.registry import load_registry

    previous = set_app_config_dir_override(tmp_path)
    try:
        _pass_record(tmp_path)
        message = enable_from_form("good_st", "st_status", "SH", None)
        assert load_registry().enabled["st_status|SH|-"] == "good_st"
    finally:
        set_app_config_dir_override(previous)
    assert "已启用" in message


def test_enable_from_form_refuses_a_stale_pass(tmp_path):
    """Editing the provider after registration invalidates the stored PASS."""
    from quantide.config.paths import set_app_config_dir_override
    from quantide.data.datasets.registry import load_registry

    previous = set_app_config_dir_override(tmp_path)
    try:
        provider_file = _pass_record(tmp_path)
        provider_file.write_text("PROVIDER_PLUGIN = None\n# edited\n", encoding="utf-8")
        message = enable_from_form("good_st", "st_status", "SH", None)
        assert "已过期" in message
        assert "st_status|SH|-" not in load_registry().enabled
    finally:
        set_app_config_dir_override(previous)


def test_enable_from_form_refuses_a_changed_sample_digest(tmp_path):
    """A same-version sample content change must reach the web gate too."""
    from quantide.config.paths import set_app_config_dir_override
    from quantide.data.datasets.ports import DatasetCapability
    from quantide.data.datasets.registry import load_registry, record_check, source_hash_for
    from quantide.data.datasets.samples import SAMPLE_VERSION
    from quantide.data.datasets.wind_tunnel import CHECKER_VERSION, provider_fingerprint

    previous = set_app_config_dir_override(tmp_path)
    try:
        provider_file = tmp_path / "providers" / "good_st.py"
        provider_file.parent.mkdir(parents=True, exist_ok=True)
        provider_file.write_text(
            adapt_provider_source(_PROVIDER.format(provider_id="good_st"), provider_file.parent),
            encoding="utf-8",
        )
        capabilities = all_caps(("SH",))
        source_hash = source_hash_for(provider_file)
        record_check(
            provider_id="good_st",
            version="1.0",
            source_hash=source_hash,
            sample_version=SAMPLE_VERSION,
            sample_digest="a-different-content-digest",
            checker_version=CHECKER_VERSION,
            fingerprint=provider_fingerprint(
                source_hash=source_hash,
                capabilities=capabilities,
                sample_version=SAMPLE_VERSION,
                sample_digest="a-different-content-digest",
                checker_version=CHECKER_VERSION,
            ),
            status="PASS",
            capabilities=capabilities,
        )
        message = enable_from_form("good_st", "st_status", "SH", None)
        assert "已过期" in message
        assert "st_status|SH|-" not in load_registry().enabled
    finally:
        set_app_config_dir_override(previous)


def test_enable_from_form_refuses_when_declarations_cannot_be_read(tmp_path, monkeypatch):
    """A timed-out child cannot prove the declaration, so the web gate refuses."""
    from quantide.config.paths import set_app_config_dir_override
    from quantide.data.datasets.registry import load_registry
    from quantide.service.provider_runner import IsolatedOutcome

    previous = set_app_config_dir_override(tmp_path)
    try:
        _pass_record(tmp_path)
        monkeypatch.setattr(
            "quantide.service.provider_runner.run_provider_discovery",
            lambda _root, **_kwargs: IsolatedOutcome("timeout", error="budget exceeded"),
        )
        message = enable_from_form("good_st", "st_status", "SH", None)
        assert message.startswith("启用失败")
        assert "无法确认" in message
        assert load_registry().enabled == {}
        assert load_registry().enable_history == []
    finally:
        set_app_config_dir_override(previous)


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


def test_panel_renders_error_banner_with_registry_self_rescue():
    """N-8: provider_panel must visibly render error + registry.json recovery hint."""
    html = _html(
        provider_panel(
            {
                "providers": [],
                "enabled": {},
                "skipped": [],
                "error": "注册表损坏（registry.json）",
            }
        )
    )
    assert "registry.json" in html
    assert "注册表损坏" in html
    assert "data-provider-error" in html or "role=\"alert\"" in html


def test_list_providers_isolated_caches_discovery_until_mtime_changes(tmp_path, monkeypatch):
    """R-18: discovery subprocess results are cached across reloads while file mtimes match."""
    from quantide.config.paths import set_app_config_dir_override
    from quantide.service import provider_runner, provider_service
    from quantide.service.provider_runner import IsolatedOutcome

    config = tmp_path / "config"
    directory = config / "providers"
    directory.mkdir(parents=True)
    provider_file = directory / "cached_st.py"
    provider_file.write_text("VALUE = 1\n", encoding="utf-8")

    previous = set_app_config_dir_override(config)
    calls = 0

    def _fake_discovery(root):
        nonlocal calls
        calls += 1
        return IsolatedOutcome("succeeded", value={"directory": str(root), "providers": [], "skipped": []})

    monkeypatch.setattr(provider_runner, "run_provider_discovery", _fake_discovery)
    if hasattr(provider_service, "clear_provider_discovery_cache"):
        provider_service.clear_provider_discovery_cache()
    try:
        provider_service.list_providers_isolated(directory)
        provider_service.list_providers_isolated(directory)
        assert calls == 1

        # Modifying file invalidates cache immediately without waiting for TTL.
        provider_file.write_text("VALUE = 2\n# updated\n", encoding="utf-8")
        provider_service.list_providers_isolated(directory)
        assert calls == 2
    finally:
        set_app_config_dir_override(previous)


def test_list_providers_isolated_does_not_cache_discovery_failures(tmp_path, monkeypatch):
    """R-18: failed child discovery must not poison subsequent listing calls."""
    from quantide.config.paths import set_app_config_dir_override
    from quantide.service import provider_runner, provider_service
    from quantide.service.provider_runner import IsolatedOutcome

    config = tmp_path / "config"
    directory = config / "providers"
    directory.mkdir(parents=True)
    (directory / "err_st.py").write_text("VALUE = 1\n", encoding="utf-8")

    previous = set_app_config_dir_override(config)
    calls = 0

    def _flaky_discovery(root):
        nonlocal calls
        calls += 1
        if calls == 1:
            return IsolatedOutcome("failed", error="boom")
        return IsolatedOutcome("succeeded", value={"directory": str(root), "providers": [], "skipped": []})

    monkeypatch.setattr(provider_runner, "run_provider_discovery", _flaky_discovery)
    if hasattr(provider_service, "clear_provider_discovery_cache"):
        provider_service.clear_provider_discovery_cache()
    try:
        first = provider_service.list_providers_isolated(directory)
        second = provider_service.list_providers_isolated(directory)
        assert calls == 2
        assert first["skipped"][0]["reason"] == "DiscoveryFailed"
        assert second["skipped"] == []
    finally:
        set_app_config_dir_override(previous)


@pytest.mark.asyncio
async def test_datasource_index_shows_error_instead_of_500_on_corrupt_registry(tmp_path, monkeypatch):
    """N-8: /system/datasource renders visible registry recovery banner instead of 500."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from fasthtml.common import to_xml
    from starlette.requests import Request

    from quantide.config.paths import set_app_config_dir_override
    from quantide.data.datasets.registry import registry_path
    from quantide.web.auth.manager import AuthManager
    from quantide.web.pages.system import datasource as ds_mod

    monkeypatch.setattr(AuthManager, "get_instance", staticmethod(lambda: None))
    cfg = tmp_path / "cfg"
    cfg.mkdir(parents=True, exist_ok=True)
    previous = set_app_config_dir_override(cfg)
    registry_path().parent.mkdir(parents=True, exist_ok=True)
    registry_path().write_text('{"providers": []}', encoding="utf-8")
    req = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/system/datasource/",
            "query_string": b"",
            "headers": [],
        }
    )
    req.state.user = SimpleNamespace(username="admin")
    try:
        with patch.object(ds_mod, "_load_datasource_config", return_value={"data_source": "tushare"}):
            resp = await ds_mod.index(req)
        html = to_xml(resp)
    finally:
        set_app_config_dir_override(previous)
    assert "registry.json" in html
    assert "data-provider-error" in html
