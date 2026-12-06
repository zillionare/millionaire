"""AC-5112 v2 oracle: incompatible ``model_format_version`` is refused at EVERY layer.

Reproduces the reviewer's finding: if ONLY ``latest.json`` carries an incompatible
``model_format_version`` while its referenced version metadata stays compatible,
``load()`` must refuse at the latest layer (decoder_calls == 0) instead of
following the ref and decoding a compatible version artifact.

Covers four cases on the real ``ModelStore`` decode paths:
  1. latest-only incompatible   -> refuse, decoder_calls == 0
  2. version-only incompatible  -> refuse, decoder_calls == 0
  3. both incompatible          -> refuse, decoder_calls == 0
  4. normal control             -> loads, decoder_calls == 1

Also pins: new version fields are the LAST dataclass fields (positional semantics),
and boolean is never treated as an integer version.
"""

from __future__ import annotations

import json
import pickle
from pathlib import Path

import pytest

import quantide.service.model_store as module
from quantide.service.model_store import (
    ModelArtifact,
    ModelIncompatibleError,
    ModelStore,
)


def _meta(key: str = "demo") -> ModelArtifact:
    return ModelArtifact(
        model_key=key,
        strategy_name="Demo",
        config_hash="c",
        train_end="2024-01-02",
        effective_from="2024-01-02",
    )


def _set_format(path: Path, value: object) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    data["model_format_version"] = value
    path.write_text(json.dumps(data), encoding="utf-8")


def _latest_path(store: ModelStore, key: str) -> Path:
    _, _, meta_path = store._paths(key)
    return meta_path


def _version_meta_paths(store: ModelStore, key: str) -> list[Path]:
    return sorted((store._dir(key) / "versions").glob("*.json"))


@pytest.fixture
def counting(monkeypatch):
    calls = {"n": 0}
    real_load, real_loads = pickle.load, pickle.loads

    def counting_load(handle):
        calls["n"] += 1
        return real_load(handle)

    def counting_loads(payload):
        calls["n"] += 1
        return real_loads(payload)

    monkeypatch.setattr(module.pickle, "load", counting_load)
    monkeypatch.setattr(module.pickle, "loads", counting_loads)
    return calls


def _store_with_model(tmp_path: Path) -> tuple[ModelStore, str]:
    store = ModelStore(root=tmp_path)
    store.save(key="demo", model={"weights": [1.0]}, metadata=_meta())
    return store, "demo"


# ------------------------------------------------------------- layer oracles


def test_normal_control_loads_and_decodes_once(tmp_path: Path, counting) -> None:
    store, key = _store_with_model(tmp_path)
    model, meta = store.load(key)
    assert model == {"weights": [1.0]}
    assert meta is not None and meta.model_format_version == 1
    assert counting["n"] == 1


def test_latest_only_incompatible_refused_before_following_ref(tmp_path: Path, counting) -> None:
    """Reviewer case: only latest.json is bad; version metadata is compatible."""
    store, key = _store_with_model(tmp_path)
    _set_format(_latest_path(store, key), 999)
    # version metadata deliberately stays compatible (format 1)

    with pytest.raises(ModelIncompatibleError) as excinfo:
        store.load(key)

    diagnostic = excinfo.value.to_dict()
    assert diagnostic["reason"] == "IncompatibleModelFormat"
    assert diagnostic["layer"] == "latest"
    assert diagnostic["model_format_version"] == 999
    assert counting["n"] == 0  # no decode: did not follow the ref


def test_version_only_incompatible_refused_before_decoding(tmp_path: Path, counting) -> None:
    store, key = _store_with_model(tmp_path)
    for meta_path in _version_meta_paths(store, key):
        _set_format(meta_path, 999)

    with pytest.raises(ModelIncompatibleError) as excinfo:
        store.load(key)

    assert excinfo.value.to_dict()["layer"] == "version"
    assert counting["n"] == 0


def test_both_layers_incompatible_refused_without_decode(tmp_path: Path, counting) -> None:
    store, key = _store_with_model(tmp_path)
    _set_format(_latest_path(store, key), 999)
    for meta_path in _version_meta_paths(store, key):
        _set_format(meta_path, 999)

    with pytest.raises(ModelIncompatibleError) as excinfo:
        store.load(key)
    # Latest is checked first, so the reported layer is latest.
    assert excinfo.value.to_dict()["layer"] == "latest"
    assert counting["n"] == 0


def test_load_ref_version_only_incompatible_refused(tmp_path: Path, counting) -> None:
    store, key = _store_with_model(tmp_path)
    payload = json.loads(_latest_path(store, key).read_text(encoding="utf-8"))
    ref = payload["extra"]["model_ref"]
    for meta_path in _version_meta_paths(store, key):
        _set_format(meta_path, 999)

    with pytest.raises(ModelIncompatibleError) as excinfo:
        store.load_ref(ref)
    assert excinfo.value.to_dict()["layer"] == "version"
    assert counting["n"] == 0


# --------------------------------------------------------- semantics guards


def test_boolean_is_not_an_integer_version(tmp_path: Path) -> None:
    store, key = _store_with_model(tmp_path)
    _set_format(_latest_path(store, key), True)
    with pytest.raises(ModelIncompatibleError) as excinfo:
        store.load(key)
    assert excinfo.value.to_dict()["model_format_version"] is True


def test_new_fields_are_last_to_preserve_positional_arguments() -> None:
    """Both new version fields must be the LAST dataclass fields."""
    artifact_fields = list(ModelArtifact.__dataclass_fields__)
    assert artifact_fields[-1] == "model_format_version"

    from quantide.factors.plugins import FactorPlugin

    plugin_fields = list(FactorPlugin.__dataclass_fields__)
    assert plugin_fields[-1] == "api_version"


def test_legacy_missing_format_version_still_loads(tmp_path: Path, counting) -> None:
    store, key = _store_with_model(tmp_path)
    for path in [_latest_path(store, key), *_version_meta_paths(store, key)]:
        data = json.loads(path.read_text(encoding="utf-8"))
        data.pop("model_format_version", None)
        path.write_text(json.dumps(data), encoding="utf-8")

    model, _ = store.load(key)
    assert model == {"weights": [1.0]}
    assert counting["n"] == 1
