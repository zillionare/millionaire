"""Sample manifest verification and idempotent installation."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import polars as pl
import pytest

from quantide.data.datasets import samples
from quantide.data.datasets.samples import (
    MAX_FILE_BYTES,
    SampleSetError,
    file_sha256,
    load_manifest,
    read_sample,
    verify_samples,
)
from quantide.data.datasets.schema import ALL_DATASETS
from quantide.data.datasets.validation import validate_frame


def _copy_bundle(target: Path) -> Path:
    shutil.copytree(samples.bundled_sample_dir(), target / "v1")
    return target / "v1"


def test_bundled_manifest_lists_every_dataset():
    manifest = load_manifest()
    assert manifest.sample_version == samples.SAMPLE_VERSION
    assert set(manifest.datasets) == set(ALL_DATASETS)


def test_bundled_samples_verify():
    manifest = verify_samples()
    assert manifest.sample_digest


def test_every_sample_file_passes_l1_validation():
    for dataset in ALL_DATASETS:
        frame = read_sample(dataset)
        assert frame.height > 0, dataset
        assert validate_frame(dataset, frame) == [], dataset


def test_recent_cases_cover_the_required_set():
    manifest = load_manifest()
    recent = set(manifest.cases["recent"])
    required = {
        "ex_dividend",
        "st_on",
        "st_off",
        "limit_20pct",
        "limit_30pct",
        "ipo_first_day",
        "suspended",
        "resumed",
        "holiday_edge",
        "listed",
        "delisted",
        "delisting_period",
        "lunch_edge",
    }
    assert required <= recent


def test_history_cases_cover_the_required_set():
    manifest = load_manifest()
    history = set(manifest.cases["history"])
    assert {"circuit_breaker_2016", "chinext_20pct_2020", "delisted", "rename"} <= history
    # `suspended_listing` is a legal status value, but Tushare's available
    # endpoints expose no real row for it; see DECISIONS D-17. The sample set
    # therefore does not claim that case.
    assert {"rename", "code_change"} <= set(manifest.cases["security_history"])


def test_every_file_is_within_the_size_budget(tmp_path):
    root = samples.bundled_sample_dir()
    for item in load_manifest().datasets.values():
        assert (root / item.file).stat().st_size <= MAX_FILE_BYTES


def test_tampered_file_fails_verification(tmp_path):
    root = _copy_bundle(tmp_path)
    item = load_manifest(root).datasets["bars:1d"]
    path = root / item.file
    frame = pl.read_parquet(path)
    frame.head(1).write_parquet(path)
    with pytest.raises(SampleSetError, match="sha256"):
        verify_samples(root)


def test_missing_file_fails_verification(tmp_path):
    root = _copy_bundle(tmp_path)
    item = load_manifest(root).datasets["calendar"]
    (root / item.file).unlink()
    with pytest.raises(SampleSetError, match="缺失"):
        verify_samples(root)


def test_manifest_without_version_is_rejected(tmp_path):
    root = _copy_bundle(tmp_path)
    path = root / samples.MANIFEST_NAME
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload.pop("sample_version")
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(SampleSetError, match="sample_version"):
        load_manifest(root)


def test_manifest_with_unknown_dataset_is_rejected(tmp_path):
    root = _copy_bundle(tmp_path)
    path = root / samples.MANIFEST_NAME
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["datasets"]["mystery"] = {"file": "calendar.parquet", "sha256": "0", "rows": 1}
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(SampleSetError, match="非法"):
        load_manifest(root)


def test_install_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(samples, "installed_sample_dir", lambda: tmp_path / "installed")
    source = _copy_bundle(tmp_path)
    first = samples.install_samples(root=source)
    assert first["installed"] is True
    second = samples.install_samples(root=source)
    assert second["installed"] is False
    assert second["reason"] == "already installed"
    verify_samples(tmp_path / "installed")


def test_install_force_rewrites(tmp_path, monkeypatch):
    monkeypatch.setattr(samples, "installed_sample_dir", lambda: tmp_path / "installed")
    source = _copy_bundle(tmp_path)
    samples.install_samples(root=source)
    again = samples.install_samples(root=source, force=True)
    assert again["installed"] is True


def test_failed_install_leaves_no_staging(tmp_path, monkeypatch):
    monkeypatch.setattr(samples, "installed_sample_dir", lambda: tmp_path / "installed")
    source = _copy_bundle(tmp_path)
    item = load_manifest(source).datasets["calendar"]
    (source / item.file).write_bytes(b"broken")
    with pytest.raises(SampleSetError):
        samples.install_samples(root=source)
    assert not (tmp_path / "installed" / ".staging").exists()


def test_sample_digest_changes_when_a_checksum_changes(tmp_path):
    root = _copy_bundle(tmp_path)
    baseline = load_manifest(root).sample_digest
    path = root / samples.MANIFEST_NAME
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["datasets"]["calendar"]["sha256"] = file_sha256(root / "calendar.parquet")
    path.write_text(json.dumps(payload), encoding="utf-8")
    changed = load_manifest(root).sample_digest
    payload["datasets"]["calendar"]["sha256"] = "0" * 64
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert load_manifest(root).sample_digest != baseline
    assert changed == baseline


def test_read_sample_filters_by_layer():
    frame = read_sample("bars:30m", layer="recent")
    assert not frame.is_empty()
    assert read_sample("bars:30m", layer="history").is_empty()


def test_unknown_dataset_returns_empty_frame():
    assert read_sample("security_history", layer="nonexistent").is_empty()
