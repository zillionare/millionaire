"""Provider registry: discovery, single-market enablement and staleness."""

from __future__ import annotations

import datetime as dt
import json

import pytest

from quantide.data.datasets.ports import DatasetCapability
from quantide.data.datasets.registry import (
    ProviderRegistryError,
    RegistryState,
    enable_key,
    enable_provider,
    load_registry,
    record_check,
    resolve_enabled,
    save_registry,
    stale_record,
)
from quantide.data.datasets.wind_tunnel import provider_fingerprint

SAMPLE_DIGEST = "digest-a"
CHECKER_VERSION = "1.0.0"
CAPABILITIES = (DatasetCapability(dataset="st_status", markets=("SH", "SZ")),)


def _fingerprint(
    *,
    source_hash: str = "hash-a",
    sample_version: str = "v1",
    sample_digest: str = SAMPLE_DIGEST,
    checker_version: str = CHECKER_VERSION,
    capabilities: tuple[DatasetCapability, ...] = CAPABILITIES,
) -> str:
    return provider_fingerprint(
        source_hash=source_hash,
        capabilities=capabilities,
        sample_version=sample_version,
        sample_digest=sample_digest,
        checker_version=checker_version,
    )


def _record(path, provider_id="my_st", status="PASS", source_hash="hash-a", **overrides):
    capabilities = overrides.pop("capabilities", CAPABILITIES)
    sample_version = overrides.pop("sample_version", "v1")
    sample_digest = overrides.pop("sample_digest", SAMPLE_DIGEST)
    checker_version = overrides.pop("checker_version", CHECKER_VERSION)
    fingerprint = overrides.pop(
        "fingerprint",
        _fingerprint(
            source_hash=source_hash,
            sample_version=sample_version,
            sample_digest=sample_digest,
            checker_version=checker_version,
            capabilities=capabilities,
        ),
    )
    payload = {
        "provider_id": provider_id,
        "version": "1.0.0",
        "source_hash": source_hash,
        "sample_version": sample_version,
        "sample_digest": sample_digest,
        "checker_version": checker_version,
        "fingerprint": fingerprint,
        "status": status,
        "capabilities": capabilities,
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
    record = _record_frozen("hash-a")
    assert (
        stale_record(
            record,
            source_hash="hash-a",
            sample_version="v1",
            sample_digest=SAMPLE_DIGEST,
            checker_version=CHECKER_VERSION,
            capabilities=CAPABILITIES,
        )
        is False
    )
    assert stale_record(
        record,
        source_hash="hash-b",
        sample_version="v1",
        sample_digest=SAMPLE_DIGEST,
        checker_version=CHECKER_VERSION,
        capabilities=CAPABILITIES,
    )
    assert stale_record(
        record,
        source_hash="hash-a",
        sample_version="v2",
        sample_digest=SAMPLE_DIGEST,
        checker_version=CHECKER_VERSION,
        capabilities=CAPABILITIES,
    )


def test_stale_detects_same_version_sample_digest_change():
    record = _record_frozen("hash-a")
    assert stale_record(
        record,
        source_hash="hash-a",
        sample_version="v1",
        sample_digest="digest-b",
        checker_version=CHECKER_VERSION,
        capabilities=CAPABILITIES,
    )


def test_stale_detects_checker_version_change():
    record = _record_frozen("hash-a")
    assert stale_record(
        record,
        source_hash="hash-a",
        sample_version="v1",
        sample_digest=SAMPLE_DIGEST,
        checker_version="2.0.0",
        capabilities=CAPABILITIES,
    )


def test_stale_detects_declared_capability_change():
    record = _record_frozen("hash-a")
    assert stale_record(
        record,
        source_hash="hash-a",
        sample_version="v1",
        sample_digest=SAMPLE_DIGEST,
        checker_version=CHECKER_VERSION,
        capabilities=(DatasetCapability("st_status", ("SH",)),),
    )


def test_stale_rejects_a_record_without_sample_digest():
    """A legacy record cannot be proven current and must be re-checked."""
    record = _record_frozen("hash-a")
    legacy = type(record)(
        provider_id=record.provider_id,
        version=record.version,
        source_hash=record.source_hash,
        sample_version=record.sample_version,
        checker_version=record.checker_version,
        fingerprint=record.fingerprint,
        status=record.status,
        checked_at=record.checked_at,
        capabilities=record.capabilities,
    )
    assert stale_record(
        legacy,
        source_hash="hash-a",
        sample_version="v1",
        sample_digest=SAMPLE_DIGEST,
        checker_version=CHECKER_VERSION,
        capabilities=CAPABILITIES,
    )


def _record_frozen(source_hash: str):
    from quantide.data.datasets.registry import ProviderRecord

    return ProviderRecord(
        provider_id="my_st",
        version="1.0",
        source_hash=source_hash,
        sample_version="v1",
        sample_digest=SAMPLE_DIGEST,
        checker_version=CHECKER_VERSION,
        fingerprint=_fingerprint(source_hash=source_hash),
        status="PASS",
        checked_at=dt.datetime.now(dt.timezone.utc).isoformat(),
        capabilities=CAPABILITIES,
    )


def test_corrupt_registry_file_raises_not_silently_empty(tmp_path):
    """R-13: a corrupt registry must not look like an empty one."""
    from quantide.data.datasets.registry import ProviderRegistryError

    path = tmp_path / "registry.json"
    path.write_text("{ not json", encoding="utf-8")
    with pytest.raises(ProviderRegistryError, match="损坏"):
        load_registry(path)


def test_missing_registry_file_is_an_empty_state(tmp_path):
    """R-13: a missing file is a fresh install, not corruption."""
    state = load_registry(tmp_path / "registry.json")
    assert state.providers == {}
    assert state.enabled == {}


def test_registry_round_trip_keeps_schema_version(tmp_path):
    path = tmp_path / "registry.json"
    save_registry(RegistryState(), path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == "1.0"
    assert payload["enabled"] == {}


def test_registry_round_trip_keeps_complete_capabilities(tmp_path):
    """A reloaded record must still reproduce the stored fingerprint."""
    path = tmp_path / "registry.json"
    capability = DatasetCapability(
        dataset="bars:1d",
        markets=("SH", "SZ"),
        sec_types=("etf", "stock"),
        interval="1d",
        start="2020-01-01",
        end="2024-12-31",
        fields=("close", "volume"),
        units={"volume": "share"},
        timezone="Asia/Shanghai",
        pit=True,
    )
    _record(path, capabilities=(capability,), sample_version="v1")
    record = load_registry(path).providers["my_st"]
    assert record.capabilities == (capability,)
    assert (
        stale_record(
            record,
            source_hash="hash-a",
            sample_version="v1",
            sample_digest=SAMPLE_DIGEST,
            checker_version=CHECKER_VERSION,
            capabilities=(capability,),
        )
        is False
    )


def test_registry_lock_file_is_created(tmp_path):
    import os

    if os.name == "nt":
        pytest.skip("filelock.WindowsFileLock unlinks the lock file on release")
    path = tmp_path / "registry.json"
    _record(path)
    assert (tmp_path / "registry.json.txn.lock").exists()


@pytest.mark.parametrize(
    "payload",
    [
        '{"providers": []}',
        '{"providers": {"bad": "not-a-dict"}}',
        '{"providers": {"bad": {"capabilities": "not-a-list"}}}',
        '{"providers": {"bad": {"capabilities": ["not-a-dict"]}}}',
        '{"providers": {"bad": {"capabilities": [{"dataset": "st_status", "markets": "SH"}]}}}',
        '{"enabled": []}',
        '{"enabled": {"st_status|SH|-": 123}}',
        '{"enable_history": {}}',
        '{"enable_history": ["not-a-dict"]}',
    ],
)
def test_structurally_invalid_registry_json_raises_registry_error(tmp_path, payload):
    """N-8: structural errors in registry.json must fail loudly, not degrade silently."""
    from quantide.data.datasets.registry import ProviderRegistryError

    path = tmp_path / "registry.json"
    path.write_text(payload, encoding="utf-8")
    with pytest.raises(ProviderRegistryError, match="registry\\.json"):
        load_registry(path)


def test_record_check_persists_custom_source_path(tmp_path):
    """N-9: custom source_path persists through save/load round trip."""
    from quantide.data.datasets.ports import DatasetCapability
    from quantide.data.datasets.registry import source_hash_for

    path = tmp_path / "registry.json"
    custom_source = tmp_path / "custom_dir" / "my_st.py"
    custom_source.parent.mkdir(parents=True, exist_ok=True)
    custom_source.write_text("VALUE = 1\n", encoding="utf-8")
    src_hash = source_hash_for(custom_source)
    record_check(
        provider_id="my_st",
        version="1.0.0",
        source_hash=src_hash,
        source_path=custom_source,
        sample_version="v2",
        sample_digest="d",
        checker_version="c",
        fingerprint="fp",
        status="PASS",
        capabilities=(DatasetCapability(dataset="st_status", markets=("SH",)),),
        path=path,
    )
    loaded = load_registry(path).providers["my_st"]
    assert loaded.source_path == str(custom_source.resolve())
