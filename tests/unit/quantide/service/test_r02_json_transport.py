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
    source = (
        __import__("pathlib").Path(process_runner.__file__).read_text(encoding="utf-8")
    )
    assert "import pickle" not in source
    assert "pickle.load" not in source
    assert "pickle.dump" not in source
