"""The current-fingerprint gate shared by enable, listing and sync.

A stored PASS is only usable while the *complete* fingerprint still matches:
source bytes, the full declared capability set, the sample version and its
verified content digest, and the checker version. These tests keep source and
sample version fixed and change one input at a time, proving none of them can
silently keep an old PASS alive.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.data.datasets.ports import DatasetCapability
from quantide.data.datasets.registry import (
    ProviderRegistryError,
    enable_provider,
    load_registry,
    record_check,
    source_hash_for,
)
from quantide.data.datasets.samples import SAMPLE_VERSION, load_manifest, read_sample
from quantide.data.datasets.store import read_aux
from quantide.data.datasets.wind_tunnel import CHECKER_VERSION, provider_fingerprint
from quantide.service import provider_service
from quantide.service.provider_sync import SyncRefused, sync_provider
from tests.support.provider_fixture import adapt_provider_source, all_caps, write_dataset_parquet

_PROVIDER = """
import os
import pathlib

import polars as pl

from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = pathlib.Path(__file__).resolve().parent
MARKETS = tuple(os.environ.get("TEST_PROVIDER_MARKETS", "SH,SZ").split(","))
import sys as _sys
_sys.path.insert(0, str(os.environ["QUANTIDE_TEST_SUPPORT"]))
from provider_fixture import all_caps as _all_caps
capabilities = _all_caps(MARKETS)


def read(request: DatasetRequest) -> pl.DataFrame:
    frame = pl.read_parquet(_HERE / "st_status.parquet")
    if request.markets:
        frame = frame.filter(
            pl.col("asset").str.split(".").list.last().is_in(list(request.markets))
        )
    return frame


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="good_st",
    capabilities=capabilities,
    read=read,
)
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    config = tmp_path / "config"
    market = tmp_path / "market"
    previous = set_app_config_dir_override(config)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(market))
    monkeypatch.delenv("TEST_PROVIDER_MARKETS", raising=False)
    import tests.support as _support
    monkeypatch.setenv("QUANTIDE_TEST_SUPPORT", str(__import__("pathlib").Path(_support.__file__).parent))
    directory = config / "providers"
    directory.mkdir(parents=True)
    for dataset in ("st_status", "bars:30m"):
        write_dataset_parquet(directory, dataset, read_sample(dataset))
    (directory / "good_st.py").write_text(
        adapt_provider_source(textwrap.dedent(_PROVIDER), directory), encoding="utf-8"
    )
    yield directory, market
    set_app_config_dir_override(previous)


def _capabilities(markets=("SH", "SZ")) -> tuple[DatasetCapability, ...]:
    return all_caps(markets)


def _record(
    directory: Path,
    *,
    sample_digest: str | None = None,
    checker_version: str | None = None,
    capabilities: tuple[DatasetCapability, ...] | None = None,
    source_hash: str | None = None,
) -> None:
    """Write a PASS whose fingerprint is internally consistent.

    Callers vary one input from the current value, which is exactly the state a
    real registry would be in after that input changed.
    """
    caps = capabilities or _capabilities()
    digest = load_manifest().sample_digest if sample_digest is None else sample_digest
    checker = CHECKER_VERSION if checker_version is None else checker_version
    current_hash = source_hash or source_hash_for(directory / "good_st.py")
    record_check(
        provider_id="good_st",
        version="1.0.0",
        source_hash=current_hash,
        sample_version=SAMPLE_VERSION,
        sample_digest=digest,
        checker_version=checker,
        fingerprint=provider_fingerprint(
            source_hash=current_hash,
            capabilities=caps,
            sample_version=SAMPLE_VERSION,
            sample_digest=digest,
            checker_version=checker,
        ),
        status="PASS",
        capabilities=caps,
    )


def _enable(directory: Path) -> str:
    return provider_service.enable(
        "good_st",
        dataset="st_status",
        market="SH",
        interval=None,
        directory=directory,
    )


def _assert_registry_untouched(expected_bytes: bytes | None = None) -> None:
    from quantide.data.datasets.registry import registry_path

    state = load_registry()
    assert state.enabled == {}
    assert state.enable_history == []
    if expected_bytes is not None:
        assert registry_path().read_bytes() == expected_bytes


def _registry_bytes() -> bytes:
    from quantide.data.datasets.registry import registry_path

    return registry_path().read_bytes()


def test_current_pass_enables_and_lists_pass(env):
    """Control: the real fingerprint of a current provider still enables."""
    directory, _ = env
    _record(directory)
    listing = provider_service.list_providers(directory)
    assert listing["providers"][0]["status"] == "PASS"
    assert _enable(directory) == "st_status|SH|-"
    assert load_registry().enabled["st_status|SH|-"] == "good_st"


def test_same_version_sample_digest_change_blocks_enable(env):
    """Same sample_version, different content digest: the old PASS is not current."""
    directory, _ = env
    _record(directory, sample_digest="digest-before-the-edit")
    entry = provider_service.list_providers(directory)["providers"][0]
    assert entry["status"] == "STALE"
    assert "摘要" in entry["stale_reason"]
    with pytest.raises(ProviderRegistryError, match="摘要"):
        _enable(directory)
    _assert_registry_untouched()


def test_checker_version_change_blocks_enable(env):
    directory, _ = env
    _record(directory, checker_version="0.9.0")
    entry = provider_service.list_providers(directory)["providers"][0]
    assert entry["status"] == "STALE"
    assert "校验器" in entry["stale_reason"]
    with pytest.raises(ProviderRegistryError, match="校验器"):
        _enable(directory)
    _assert_registry_untouched()


def test_declared_capability_change_marks_listing_stale_and_blocks_enable(env, monkeypatch):
    """The source bytes are unchanged but the provider now declares less."""
    directory, _ = env
    _record(directory)
    monkeypatch.setenv("TEST_PROVIDER_MARKETS", "SH")

    listing = provider_service.list_providers_isolated(directory)
    entry = listing["providers"][0]
    assert entry["status"] == "STALE"
    assert "声明能力" in entry["stale_reason"]

    with pytest.raises(ProviderRegistryError, match="STALE"):
        _enable(directory)
    _assert_registry_untouched()


def test_legacy_record_without_sample_digest_requires_a_recheck(env):
    directory, _ = env
    record_check(
        provider_id="good_st",
        version="1.0.0",
        source_hash=source_hash_for(directory / "good_st.py"),
        sample_version=SAMPLE_VERSION,
        checker_version=CHECKER_VERSION,
        fingerprint="fp-from-an-older-format",
        status="PASS",
        capabilities=_capabilities(),
    )
    with pytest.raises(ProviderRegistryError, match="旧格式"):
        _enable(directory)
    _assert_registry_untouched()


def _tampered_bundle(tmp_path: Path) -> Path:
    """Copy the bundled samples and corrupt one parquet's bytes.

    The manifest (and therefore ``sample_digest``) is untouched, so this is the
    second failure mode: the declared checksum no longer matches the file.
    """
    import shutil

    from quantide.data.datasets import samples

    target = tmp_path / "samples"
    shutil.copytree(samples.bundled_sample_dir(), target)
    item = load_manifest(target).datasets["st_status"]
    (target / item.file).write_bytes((target / item.file).read_bytes() + b"tamper")
    return target


def test_sample_integrity_failure_is_stale_and_blocks_enable(env, monkeypatch):
    """A parquet that no longer matches its manifest hash cannot keep a PASS."""
    directory, _ = env
    _record(directory)
    tampered = _tampered_bundle(directory.parent)
    monkeypatch.setattr(
        "quantide.data.datasets.samples.bundled_sample_dir", lambda: tampered
    )

    listing = provider_service.list_providers(directory)
    entry = listing["providers"][0]
    assert entry["status"] == "STALE"
    assert "完整性" in entry["stale_reason"]

    with pytest.raises(ProviderRegistryError, match="STALE"):
        _enable(directory)
    _assert_registry_untouched()


def test_digest_change_blocks_sync_without_writing(env):
    """An enabled key is not enough: sync re-applies the same fingerprint gate."""
    directory, market = env
    _record(directory, sample_digest="digest-before-the-edit")
    enable_provider("good_st", dataset="st_status", market="SH", path=None)

    with pytest.raises(SyncRefused, match="STALE"):
        sync_provider("good_st", directory=directory)
    assert read_aux("st_status", market).is_empty()


def test_integrity_failure_blocks_sync_without_writing(env, monkeypatch):
    directory, market = env
    _record(directory)
    enable_provider("good_st", dataset="st_status", market="SH", path=None)
    tampered = _tampered_bundle(directory.parent)
    monkeypatch.setattr(
        "quantide.data.datasets.samples.bundled_sample_dir", lambda: tampered
    )
    with pytest.raises(SyncRefused, match="完整性"):
        sync_provider("good_st", directory=directory)
    assert read_aux("st_status", market).is_empty()


def test_enable_refuses_when_declared_metadata_is_unavailable(env, monkeypatch):
    """Direct repro of the removed fallback: no live declaration, no enable."""
    directory, _ = env
    _record(directory)
    before = _registry_bytes()
    monkeypatch.setattr(
        "quantide.service.provider_service._declared_metadata",
        lambda *_args, **_kwargs: None,
    )
    with pytest.raises(ProviderRegistryError, match="无法确认"):
        _enable(directory)
    _assert_registry_untouched(before)


def test_enable_refuses_when_discovery_times_out(env, monkeypatch):
    """No live declaration means no proof: a failed child must not enable."""
    from quantide.service.provider_runner import IsolatedOutcome

    directory, _ = env
    _record(directory)
    before = _registry_bytes()

    def timeout(_root, **_kwargs):
        return IsolatedOutcome("timeout", error="provider discovery exceeded its time budget")

    monkeypatch.setattr(
        "quantide.service.provider_runner.run_provider_discovery", timeout
    )
    with pytest.raises(ProviderRegistryError, match="无法确认"):
        _enable(directory)
    _assert_registry_untouched(before)


def test_enable_refuses_when_discovery_returns_no_metadata(env, monkeypatch):
    """A child that reports no provider for this id is not evidence either."""
    from quantide.service.provider_runner import IsolatedOutcome

    directory, _ = env
    _record(directory)
    before = _registry_bytes()
    payload = {"directory": str(directory), "providers": [], "skipped": []}

    monkeypatch.setattr(
        "quantide.service.provider_runner.run_provider_discovery",
        lambda _root, **_kwargs: IsolatedOutcome("succeeded", value=payload),
    )
    with pytest.raises(ProviderRegistryError, match="无法确认"):
        _enable(directory)
    _assert_registry_untouched(before)


def test_enable_refuses_when_discovery_reports_other_source_bytes(env, monkeypatch):
    """Live declarations for different bytes cannot prove the stored fingerprint."""
    from quantide.service.provider_runner import IsolatedOutcome

    directory, _ = env
    _record(directory)
    before = _registry_bytes()
    payload = {
        "directory": str(directory),
        "providers": [
            {
                "provider_id": "good_st",
                "source_hash": "some-other-source-hash",
                "capabilities": [
                    {"dataset": "st_status", "markets": ["SH"], "interval": None}
                ],
            }
        ],
        "skipped": [],
    }
    monkeypatch.setattr(
        "quantide.service.provider_runner.run_provider_discovery",
        lambda _root, **_kwargs: IsolatedOutcome("succeeded", value=payload),
    )
    with pytest.raises(ProviderRegistryError, match="STALE"):
        _enable(directory)
    _assert_registry_untouched(before)


def test_register_persists_the_verified_sample_digest(env):
    """Registration must store the evidence the gate later compares against."""
    directory, _ = env
    outcome = provider_service.register_provider("good_st", directory=directory)
    assert outcome.status.value == "PASS"
    record = load_registry().providers["good_st"]
    assert record.sample_digest == load_manifest().sample_digest
    assert record.checker_version == CHECKER_VERSION
    assert record.fingerprint == provider_fingerprint(
        source_hash=record.source_hash,
        capabilities=record.capabilities,
        sample_version=record.sample_version,
        sample_digest=record.sample_digest,
        checker_version=record.checker_version,
    )
    assert _enable(directory) == "st_status|SH|-"


def test_record_check_refuses_evidence_for_edited_source(env):
    """A verdict produced before a source edit cannot be persisted afterwards."""
    directory, _ = env
    provider_file = directory / "good_st.py"
    old_hash = source_hash_for(provider_file)
    provider_file.write_text(provider_file.read_text() + "\n# edited\n", encoding="utf-8")
    with pytest.raises(ProviderRegistryError, match="发生变化"):
        record_check(
            provider_id="good_st",
            version="1.0.0",
            source_hash=old_hash,
            sample_version=SAMPLE_VERSION,
            sample_digest=load_manifest().sample_digest,
            checker_version=CHECKER_VERSION,
            fingerprint="fp-for-the-old-bytes",
            status="PASS",
            capabilities=_capabilities(),
            source_path=provider_file,
        )
    assert load_registry().providers == {}
    _assert_registry_untouched()


def test_record_check_refuses_evidence_for_a_moved_sample_set(env):
    """Registration re-verifies the samples under the lock, not just before it."""
    directory, _ = env
    with pytest.raises(ProviderRegistryError, match="样本集"):
        record_check(
            provider_id="good_st",
            version="1.0.0",
            source_hash=source_hash_for(directory / "good_st.py"),
            sample_version=SAMPLE_VERSION,
            sample_digest="digest-from-before-the-install",
            checker_version=CHECKER_VERSION,
            fingerprint="fp-for-the-old-samples",
            status="PASS",
            capabilities=_capabilities(),
            expect_current_sample=True,
        )
    assert load_registry().providers == {}
    _assert_registry_untouched()


def test_accepted_differences_record_survives_reload_and_enables(env):
    """ProviderRecord deserialises accepted_differences and stays backward compatible."""
    from quantide.data.datasets.registry import USABLE_STATUSES
    from quantide.data.datasets.registry import registry_path as _path

    directory, _ = env
    assert "ACCEPTED" in USABLE_STATUSES and "PASS" in USABLE_STATUSES
    source_hash = source_hash_for(directory / "good_st.py")
    caps = _capabilities()
    digest = load_manifest().sample_digest
    accepted = {
        "fingerprint": provider_fingerprint(
            source_hash=source_hash,
            capabilities=caps,
            sample_version=SAMPLE_VERSION,
            sample_digest=digest,
            checker_version=CHECKER_VERSION,
        ),
        "accepted_at": "2026-12-19T00:00:00+00:00",
        "summary": {"minor_only": True, "diff_count": 1},
    }
    record_check(
        provider_id="good_st",
        version="1.0.0",
        source_hash=source_hash,
        sample_version=SAMPLE_VERSION,
        sample_digest=digest,
        checker_version=CHECKER_VERSION,
        fingerprint=accepted["fingerprint"],
        status="ACCEPTED",
        capabilities=caps,
        accepted_differences=accepted,
    )
    record = load_registry().providers["good_st"]
    assert record.status == "ACCEPTED"
    assert record.accepted_differences == accepted
    assert record.as_dict()["accepted_differences"]["fingerprint"] == accepted["fingerprint"]
    assert _enable(directory) == "st_status|SH|-"
    assert load_registry().enabled["st_status|SH|-"] == "good_st"
    from quantide.data.datasets.readiness import source_gaps

    assert source_gaps(load_registry(), "st_status", ("SH",)) == []
    # Deterministic path used by the fixture.
    assert _path().exists()
