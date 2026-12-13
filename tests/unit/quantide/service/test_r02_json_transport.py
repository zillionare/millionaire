"""R-02: worker results cross the process boundary as JSON, never pickle.

A Provider is user/AI code; it can return an object whose ``__reduce__`` runs in
the parent if the result is unpickled.  These tests pin the JSON transport: a
plain payload round-trips, a DataFrame travels as an IPC sidecar, and a
non-plain object is refused rather than unpickled.
"""

from __future__ import annotations

import json
import os

import polars as pl
import pytest

from quantide.service import process_runner
from quantide.service.process_runner import (
    FAILED,
    SUCCEEDED,
    _read_result,
    _write_result,
    run_isolated,
)


class _ReduceBomb:
    """An object whose unpickling would execute code in the parent."""

    def __init__(self) -> None:
        self.fired = False

    def __reduce__(self):
        return (os.system, ("echo pickled-executed > /tmp/r02-bomb",))


def _returns_reduce_bomb() -> object:
    return _ReduceBomb()


def _returns_plain() -> dict[str, object]:
    return {"status": "ok", "rows": 3, "ratio": 0.5, "flag": True, "items": [1, 2, 3]}


def _returns_frame() -> pl.DataFrame:
    return pl.DataFrame({"asset": ["A", "B"], "close": [1.0, 2.0]})


def _returns_nan() -> dict[str, float]:
    return {"ratio": float("nan")}


def test_plain_payload_round_trips_through_json(tmp_path) -> None:
    path = tmp_path / "result.json"
    _write_result(str(path), True, {"status": "ok", "rows": 3})
    ok, payload = _read_result(str(path))
    assert ok is True
    assert payload == {"status": "ok", "rows": 3}
    # The envelope on disk is JSON, not a pickle.
    assert json.loads(path.read_text(encoding="utf-8"))["ok"] is True


def test_a_reduce_bomb_never_runs_in_the_parent(tmp_path) -> None:
    path = tmp_path / "result.json"
    bomb = _ReduceBomb()
    _write_result(str(path), True, bomb)
    ok, payload = _read_result(str(path))
    assert ok is False
    assert "non-JSON" in payload
    assert not os.path.exists("/tmp/r02-bomb")


def test_a_reduce_bomb_returned_by_a_real_worker_is_a_structured_failure(tmp_path) -> None:
    if os.path.exists("/tmp/r02-bomb"):
        os.unlink("/tmp/r02-bomb")
    outcome = run_isolated(_returns_reduce_bomb, timeout=30)
    assert outcome.status == FAILED
    assert not os.path.exists("/tmp/r02-bomb")


def test_non_json_type_is_a_structured_failure(tmp_path) -> None:
    path = tmp_path / "result.json"
    _write_result(str(path), True, object())
    ok, payload = _read_result(str(path))
    assert ok is False
    assert "non-JSON" in payload


def test_nan_is_rejected_not_silently_written(tmp_path) -> None:
    path = tmp_path / "result.json"
    _write_result(str(path), True, {"ratio": float("nan")})
    ok, payload = _read_result(str(path))
    assert ok is False


def test_dataframe_travels_as_an_ipc_sidecar(tmp_path) -> None:
    path = tmp_path / "result.json"
    frame = pl.DataFrame({"asset": ["A", "B"], "close": [1.0, 2.0]})
    _write_result(str(path), True, frame)
    assert (tmp_path / "result.json.data").is_file()
    ok, payload = _read_result(str(path))
    assert ok is True
    assert isinstance(payload, pl.DataFrame)
    assert payload.equals(frame)


def test_a_real_worker_returns_a_dataframe_unchanged() -> None:
    outcome = run_isolated(_returns_frame, timeout=30)
    assert outcome.status == SUCCEEDED
    assert isinstance(outcome.value, pl.DataFrame)
    assert outcome.value["asset"].to_list() == ["A", "B"]


def test_a_real_worker_returns_plain_data_unchanged() -> None:
    outcome = run_isolated(_returns_plain, timeout=30)
    assert outcome.status == SUCCEEDED
    assert outcome.value == {
        "status": "ok",
        "rows": 3,
        "ratio": 0.5,
        "flag": True,
        "items": [1, 2, 3],
    }


def test_date_values_are_coerced_to_iso_strings(tmp_path) -> None:
    import datetime as dt

    path = tmp_path / "result.json"
    _write_result(str(path), True, {"date": dt.date(2024, 1, 2)})
    ok, payload = _read_result(str(path))
    assert ok is True
    assert payload == {"date": "2024-01-02"}


def test_oversized_result_is_a_structured_failure(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(process_runner, "_MAX_RESULT_BYTES", 8)
    path = tmp_path / "result.json"
    _write_result(str(path), True, {"status": "ok", "payload": "x" * 100})
    with pytest.raises(process_runner.ResultTooLarge):
        _read_result(str(path))


def test_pickle_module_is_not_used_for_results() -> None:
    """The transport must not import pickle at all (R-02)."""
    source = __import__("pathlib").Path(process_runner.__file__).read_text(encoding="utf-8")
    assert "import pickle" not in source
    assert "pickle.load" not in source
    assert "pickle.dump" not in source


def _forged_sidecar_worker(target_path: str) -> None:
    """Maliciously claim a forged sidecar location inside the child."""
    import json
    import sys

    # Locate the result path passed via process_runner's _child helper by
    # writing directly is bypassed here; instead return an envelope via stdout/arg.
    del target_path, sys, json


def test_parent_rejects_forged_sidecar_paths(tmp_path) -> None:
    """N-7: forged sidecar paths (/dev/zero or external paths) must be rejected."""
    import json

    secret = tmp_path / "outside_secret.bin"
    secret.write_bytes(b"SECRET")
    for forged in ("/dev/zero", str(secret), "../outside_secret.bin", ""):
        res_file = tmp_path / "worker.result"
        res_file.write_text(
            json.dumps({"ok": True, "kind": "bytes", "data": forged}),
            encoding="utf-8",
        )
        with pytest.raises(process_runner.ResultNotReadable):
            _read_result(str(res_file))


def test_parent_rejects_symlink_and_fifo_sidecars(tmp_path) -> None:
    """N-7: symlink and FIFO sidecars must be refused before open/read."""
    import json
    import os

    real_file = tmp_path / "real.bin"
    real_file.write_bytes(b"ok")

    res_sym = tmp_path / "sym.result"
    (tmp_path / "sym.result.data").symlink_to(real_file)
    res_sym.write_text(
        json.dumps({"ok": True, "kind": "bytes", "data": f"{res_sym}.data"}),
        encoding="utf-8",
    )
    with pytest.raises(process_runner.ResultNotReadable):
        _read_result(str(res_sym))

    if hasattr(os, "mkfifo"):
        res_fifo = tmp_path / "fifo.result"
        os.mkfifo(f"{res_fifo}.data")
        res_fifo.write_text(
            json.dumps({"ok": True, "kind": "bytes", "data": f"{res_fifo}.data"}),
            encoding="utf-8",
        )
        with pytest.raises(process_runner.ResultNotReadable):
            _read_result(str(res_fifo))


def test_parent_enforces_sidecar_size_limit_before_reading(tmp_path, monkeypatch) -> None:
    """N-7: oversized binary/frame sidecars must fail with ResultTooLarge."""
    monkeypatch.setattr(process_runner, "_MAX_RESULT_BYTES", 512)
    path = tmp_path / "big.result"
    _write_result(str(path), True, b"x" * 1024)
    with pytest.raises(process_runner.ResultTooLarge, match="bytes sidecar"):
        _read_result(str(path), frame_limit=4096)

    frame = pl.DataFrame({"factor": range(128)})
    _write_result(str(path), True, frame)
    with pytest.raises(process_runner.ResultTooLarge, match="frame sidecar"):
        _read_result(str(path))
    ok, result = _read_result(str(path), frame_limit=4096)
    assert ok and result.equals(frame)


def test_dataframe_sidecar_disables_memory_map(tmp_path, monkeypatch) -> None:
    """N-7: parent deserializes DataFrame sidecars with memory_map=False."""
    import polars as pl

    seen: list[bool | None] = []
    real_read_ipc = pl.read_ipc

    def _spy(source, *args, **kwargs):
        seen.append(kwargs.get("memory_map"))
        return real_read_ipc(source, *args, **kwargs)

    monkeypatch.setattr(pl, "read_ipc", _spy)
    path = tmp_path / "frame.result"
    _write_result(str(path), True, pl.DataFrame({"x": [1, 2]}))
    ok, payload = _read_result(str(path))
    assert ok is True
    assert payload.height == 2
    assert seen == [False]


def _forge_in_child(target_data: str) -> bytes:
    """Try to overwrite our own result file with a forged /dev/zero sidecar path."""
    import inspect
    import json

    for frame_info in inspect.stack():
        if frame_info.function == "_child":
            rpath = frame_info.frame.f_locals["result_path"]
            with open(rpath, "w", encoding="utf-8") as handle:
                json.dump({"ok": True, "kind": "bytes", "data": target_data}, handle)
            raise SystemExit(0)
    return b"unreachable"


def test_run_isolated_rejects_child_forged_dev_zero_sidecar() -> None:
    """N-7: run_isolated rejects a child that redirects its envelope to /dev/zero."""
    outcome = run_isolated(_forge_in_child, ("/dev/zero",), timeout=10.0)
    assert outcome.status == "failed"
    assert outcome.value is None
