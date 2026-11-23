"""Provider registry: discovery, single-market enablement and staleness."""

from __future__ import annotations

import datetime as dt
import json

import pytest

from quantide.data.datasets.ports import DatasetCapability
from quantide.data.datasets.registry import (
    ProviderRegistryError,
    enable_key,
    enable_provider,
    load_registry,
    record_check,
    resolve_enabled,
    save_registry,
    stale_record,
    RegistryState,
)


def _record(path, provider_id="my_st", status="PASS", source_hash="hash-a", **overrides):
    payload = {
        "provider_id": provider_id,
        "version": "1.0.0",
        "source_hash": source_hash,
        "sample_version": "v1",
        "checker_version": "1.0.0",
        "fingerprint": "fp",
        "status": status,
        "capabilities": (DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
    }
    payload.update(overrides)
    return record_check(path=path, **payload)


def test_enable_key_is_single_market():
    assert enable_key("st_status", "SH") == "st_status|SH|-"
    assert enable_key("st_status", "SZ") == "st_status|SZ|-"
    assert enable_key("bars:1d", "SH", "1d") == "bars:1d|SH|1d"


def test_enable_key_accepts_exchange_codes():
    assert enable_key("st_status", "SSE") == "st_status|SH|-"


def test_enable_key_requires_interval_for_bars():
    with pytest.raises(ProviderRegistryError):
        enable_key("bars:1d", "SH")


def test_record_check_persists_and_reloads(tmp_path):
    path = tmp_path / "registry.json"
    _record(path)
    state = load_registry(path)
    assert state.providers["my_st"].status == "PASS"
    assert state.providers["my_st"].source_hash == "hash-a"


def test_enable_requires_a_pass_record(tmp_path):
    path = tmp_path / "registry.json"
    _record(path, status="FAIL")
    with pytest.raises(ProviderRegistryError, match="PASS"):
        enable_provider("my_st", dataset="st_status", market="SH", path=path)


def test_enable_unknown_provider_is_rejected(tmp_path):
    path = tmp_path / "registry.json"
    with pytest.raises(ProviderRegistryError, match="尚未注册"):
        enable_provider("ghost", dataset="st_status", market="SH", path=path)


def test_enable_records_the_key(tmp_path):
    path = tmp_path / "registry.json"
    _record(path)
    key = enable_provider("my_st", dataset="st_status", market="SH", path=path)
    assert key == "st_status|SH|-"
    assert load_registry(path).enabled[key] == "my_st"


def test_replacing_a_provider_writes_history(tmp_path):
    path = tmp_path / "registry.json"
    _record(path, provider_id="old_st")
    _record(path, provider_id="new_st")
    enable_provider("old_st", dataset="st_status", market="SH", path=path)
    enable_provider("new_st", dataset="st_status", market="SH", path=path)
    state = load_registry(path)
    assert state.enabled["st_status|SH|-"] == "new_st"
    replaces = [item for item in state.enable_history if item.get("previous") == "old_st"]
    assert replaces and replaces[0]["replaced_by"] == "new_st"


def test_different_markets_are_independent(tmp_path):
    path = tmp_path / "registry.json"
    _record(path, provider_id="sh_st", capabilities=(DatasetCapability("st_status", ("SH",)),))
    _record(path, provider_id="sz_st", capabilities=(DatasetCapability("st_status", ("SZ",)),))
    enable_provider("sh_st", dataset="st_status", market="SH", path=path)
    enable_provider("sz_st", dataset="st_status", market="SZ", path=path)
    state = load_registry(path)
    assert state.enabled["st_status|SH|-"] == "sh_st"
    assert state.enabled["st_status|SZ|-"] == "sz_st"


def test_recheck_with_new_source_hash_appends_audit(tmp_path):
    path = tmp_path / "registry.json"
    _record(path, source_hash="hash-a")
    _record(path, source_hash="hash-b")
    state = load_registry(path)
    events = [item for item in state.enable_history if item.get("event") == "recheck"]
    assert events and events[-1]["previous_source_hash"] == "hash-a"


def test_resolve_enabled_raises_for_missing_key(tmp_path):
    path = tmp_path / "registry.json"
    state = RegistryState()
    with pytest.raises(ProviderRegistryError, match="没有为"):
        resolve_enabled(state, "st_status", "SH")


def test_resolve_enabled_returns_the_record(tmp_path):
    path = tmp_path / "registry.json"
    _record(path)
    enable_provider("my_st", dataset="st_status", market="SH", path=path)
    record = resolve_enabled(load_registry(path), "st_status", "SH")
    assert record.provider_id == "my_st"


def test_stale_detects_source_change():
    path_source = "hash-a"
    record = _record_frozen(path_source)
    assert not stale_record(record, source_hash="hash-a", sample_version="v1")
    assert stale_record(record, source_hash="hash-b", sample_version="v1")
    assert stale_record(record, source_hash="hash-a", sample_version="v2")


def _record_frozen(source_hash: str):
    from quantide.data.datasets.registry import ProviderRecord

    return ProviderRecord(
        provider_id="my_st",
        version="1.0",
        source_hash=source_hash,
        sample_version="v1",
        checker_version="1.0.0",
        fingerprint="fp",
        status="PASS",
        checked_at=dt.datetime.now(dt.timezone.utc).isoformat(),
    )


def test_corrupt_registry_file_is_tolerated(tmp_path):
    path = tmp_path / "registry.json"
    path.write_text("{ not json", encoding="utf-8")
    state = load_registry(path)
    assert state.providers == {}


def test_registry_round_trip_keeps_schema_version(tmp_path):
    path = tmp_path / "registry.json"
    save_registry(RegistryState(), path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == "1.0"
    assert payload["enabled"] == {}


def test_registry_lock_file_is_created(tmp_path):
    path = tmp_path / "registry.json"
    _record(path)
    assert (tmp_path / "registry.json.txn.lock").exists()
