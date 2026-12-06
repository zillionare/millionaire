"""Durable strategy verdicts: one badge per scope, STALE on any change."""

from __future__ import annotations

import datetime as dt

import pytest

from quantide.service.strategy_reports import (
    MAX_FINGERPRINTS_PER_STRATEGY,
    current_badge,
    latest_report,
    load_report,
    record_report,
)
from quantide.service.strategy_wind_tunnel import (
    Status,
    StrategyCheck,
    StrategyWindTunnelReport,
)


def _report(
    *, fingerprint: str = "fp-1", preset_id: str | None = None, start: str = "2024-01-02",
    end: str = "2024-03-29", status: Status = Status.PASS, generated_at: str | None = None,
) -> StrategyWindTunnelReport:
    return StrategyWindTunnelReport(
        run_id="strategy-run-1",
        strategy_id="LightGBM30mStrategy",
        preset_id=preset_id,
        start=start,
        end=end,
        fingerprint=fingerprint,
        status=status,
        checks=(StrategyCheck("S1.contract", True, Status.PASS),),
        first_difference=None,
        generated_at=generated_at or dt.datetime(2026, 11, 24, tzinfo=dt.UTC).isoformat(),
    )


@pytest.fixture
def store(tmp_path):
    from quantide.config.paths import set_app_config_dir_override

    previous = set_app_config_dir_override(tmp_path)
    yield tmp_path
    set_app_config_dir_override(previous)


def test_report_round_trips_with_its_scope(store):
    record_report(_report(preset_id="p1"))
    stored = load_report("LightGBM30mStrategy", preset_id="p1", start="2024-01-02", end="2024-03-29")
    assert stored is not None
    assert stored["fingerprint"] == "fp-1"
    assert stored["status"] == "PASS"
    assert stored["preset_id"] == "p1"


def test_two_presets_have_independent_badges(store):
    record_report(_report(preset_id="p1", fingerprint="fp-p1"))
    record_report(_report(preset_id="p2", fingerprint="fp-p2", status=Status.FAIL))
    assert load_report("LightGBM30mStrategy", preset_id="p1", start="2024-01-02", end="2024-03-29")["status"] == "PASS"
    assert load_report("LightGBM30mStrategy", preset_id="p2", start="2024-01-02", end="2024-03-29")["status"] == "FAIL"


def test_current_badge_is_stale_when_the_fingerprint_moves(store):
    record_report(_report(fingerprint="fp-old"))
    assert current_badge("LightGBM30mStrategy", current_fingerprint="fp-old") is Status.PASS
    assert current_badge("LightGBM30mStrategy", current_fingerprint="fp-new") is Status.STALE


def test_current_badge_is_unverified_without_a_report(store):
    assert current_badge("LightGBM30mStrategy", current_fingerprint="fp") is Status.UNVERIFIED


def test_latest_report_prefers_the_newest_generated_at(store):
    record_report(_report(preset_id="old", generated_at="2026-01-01T00:00:00+00:00"))
    record_report(_report(preset_id="new", generated_at="2026-02-01T00:00:00+00:00"))
    latest = latest_report("LightGBM30mStrategy")
    assert latest is not None
    assert latest["preset_id"] == "new"


def test_a_corrupt_store_is_tolerated(store):
    from quantide.service.strategy_reports import REPORT_NAME

    path = store / "strategies" / REPORT_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not json", encoding="utf-8")
    assert latest_report("LightGBM30mStrategy") is None
    record_report(_report())
    assert latest_report("LightGBM30mStrategy") is not None


def test_concurrent_writers_do_not_drop_a_verdict(store):
    """R-07: two interleaved record_report calls keep both verdicts.

    Before the fix each writer loaded the same base outside the lock, so the
    later write silently dropped the earlier writer's PASS.
    """
    import threading

    from quantide.service.strategy_reports import REPORT_NAME

    path = store / "strategies" / REPORT_NAME
    barrier = threading.Barrier(8)

    def _write(index: int) -> None:
        barrier.wait()
        record_report(_report(fingerprint=f"fp-{index}", preset_id=f"p{index}"))

    threads = [threading.Thread(target=_write, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    import json

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert len(payload["reports"]) == 8
    assert len(payload["by_fingerprint"]) == 8


def test_by_fingerprint_is_bounded_per_strategy(store):
    """R-07: ``by_fingerprint`` keeps only the most recent entries per strategy."""
    import json

    from quantide.service import strategy_reports
    from quantide.service.strategy_reports import REPORT_NAME

    limit = strategy_reports.MAX_FINGERPRINTS_PER_STRATEGY
    for index in range(limit + 5):
        record_report(_report(fingerprint=f"fp-{index}", generated_at=f"2026-01-{index:02d}T00:00:00+00:00"))

    path = store / "strategies" / REPORT_NAME
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert len(payload["by_fingerprint"]) == limit
    # The newest fingerprint survives.
    assert f"fp-{limit + 4}" in payload["by_fingerprint"]


def test_trim_fingerprints_preserves_deployed_runtime_fingerprint(store):
    """N-4: ``by_fingerprint`` retains protected fingerprints referenced by persisted specs."""
    import json

    from quantide.config.paths import get_strategy_runtime_state_path
    from quantide.service import strategy_reports

    state_path = get_strategy_runtime_state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "strategy_runtimes": [
                    {
                        "runtime_id": "paper:acct:deployed",
                        "mode": "paper",
                        "strategy_name": "LightGBM30mStrategy",
                        "status": "stopped",
                        "gate_fingerprint": "fp-deployed",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    record_report(
        _report(
            fingerprint="fp-deployed",
            preset_id="deployed-preset",
            generated_at="2026-01-01T00:00:00+00:00",
        )
    )
    limit = strategy_reports.MAX_FINGERPRINTS_PER_STRATEGY
    for index in range(limit + 5):
        record_report(
            _report(
                fingerprint=f"fp-{index}",
                preset_id=f"p{index}",
                generated_at=f"2026-02-{index + 1:02d}T00:00:00+00:00"
                if index < 28
                else f"2026-03-{index - 27:02d}T00:00:00+00:00",
            )
        )

    deployed = load_report("LightGBM30mStrategy", fingerprint="fp-deployed")
    assert deployed is not None
    assert deployed["status"] == "PASS"
    assert load_report("LightGBM30mStrategy", fingerprint=f"fp-{limit + 4}") is not None
    assert load_report("LightGBM30mStrategy", fingerprint="fp-0") is None


def _capture_warnings():
    """Collect loguru warning messages emitted while the block runs."""
    from loguru import logger

    messages: list[str] = []

    def sink(message) -> None:
        messages.append(message.record["message"])

    handler_id = logger.add(sink, level="WARNING", format="{message}")
    return messages, handler_id, logger


class _ExplodingRuntimeManager:
    """Live manager whose fingerprint maps cannot be read (non-ImportError)."""

    @property
    def _runtime_specs(self):
        raise AttributeError("runtime specs unavailable")

    @property
    def _backtest_history(self):
        raise AttributeError("backtest history unavailable")

    @property
    def _state_file(self):
        raise AttributeError("state file unavailable")


def test_non_import_failure_of_fingerprint_enumeration_is_logged(store, monkeypatch):
    """AC-6010: a non-ImportError is logged, never silently swallowed."""
    from quantide.service import strategy_runtime

    monkeypatch.setattr(strategy_runtime, "strategy_runtime_manager", _ExplodingRuntimeManager())
    messages, handler_id, logger = _capture_warnings()
    try:
        record_report(_report(fingerprint="fp-logged"))
    finally:
        logger.remove(handler_id)

    assert any("指纹枚举失败" in message for message in messages), messages
    assert any("AttributeError" in message for message in messages), messages
    assert load_report("LightGBM30mStrategy", fingerprint="fp-logged") is not None


def test_failed_enumeration_still_reads_persisted_specs(store, monkeypatch):
    """AC-6010: the remaining sources are still consulted after a failure."""
    import json

    from quantide.config.paths import get_strategy_runtime_state_path
    from quantide.service import strategy_reports, strategy_runtime

    state_path = get_strategy_runtime_state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "strategy_runtimes": [
                    {"runtime_id": "paper:acct:x", "gate_fingerprint": "fp-persisted"}
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(strategy_runtime, "strategy_runtime_manager", _ExplodingRuntimeManager())
    messages, handler_id, logger = _capture_warnings()
    try:
        protected, complete = strategy_reports._protected_fingerprints(
            store / "strategies" / "strategy_reports.json"
        )
    finally:
        logger.remove(handler_id)

    assert messages
    assert complete is False
    assert "fp-persisted" in protected


def test_missing_optional_component_still_trims_without_a_warning(store, monkeypatch):
    """AC-6010: only ImportError degrades silently; trimming still applies."""
    import json
    import sys

    from quantide.service import strategy_reports
    from quantide.service.strategy_reports import REPORT_NAME

    monkeypatch.setitem(sys.modules, "quantide.service.strategy_runtime", None)
    messages, handler_id, logger = _capture_warnings()
    try:
        limit = strategy_reports.MAX_FINGERPRINTS_PER_STRATEGY
        for index in range(limit + 3):
            record_report(
                _report(
                    fingerprint=f"fp-{index}",
                    preset_id=f"p{index}",
                    generated_at=f"2026-04-{index + 1:02d}T00:00:00+00:00",
                )
            )
    finally:
        logger.remove(handler_id)

    assert messages == []
    payload = json.loads((store / "strategies" / REPORT_NAME).read_text(encoding="utf-8"))
    assert len(payload["by_fingerprint"]) == limit


def test_failed_enumeration_keeps_every_stored_fingerprint(store, monkeypatch):
    """AC-6010/N-4: an unread live manager must not be read as "nothing protected".

    If enumeration fails, the protected set is incomplete, so trimming could
    delete a report a running strategy still points at.  The store must keep
    every fingerprint instead, and normal trimming must resume afterwards.
    """
    import json

    from quantide.service import strategy_reports, strategy_runtime
    from quantide.service.strategy_reports import REPORT_NAME

    path = store / "strategies" / REPORT_NAME
    limit = strategy_reports.MAX_FINGERPRINTS_PER_STRATEGY
    for index in range(limit):
        record_report(
            _report(
                fingerprint=f"fp-{index}",
                preset_id=f"p{index}",
                generated_at=f"2026-05-{index + 1:02d}T00:00:00+00:00",
            )
        )
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert len(payload["by_fingerprint"]) == limit
    oldest = min(payload["by_fingerprint"])

    monkeypatch.setattr(strategy_runtime, "strategy_runtime_manager", _ExplodingRuntimeManager())
    messages, handler_id, logger = _capture_warnings()
    try:
        record_report(_report(fingerprint="fp-during-failure", preset_id="p-failure"))
    finally:
        logger.remove(handler_id)

    assert messages
    payload = json.loads(path.read_text(encoding="utf-8"))
    # Nothing was evicted: the failure did not become "no protection".
    assert len(payload["by_fingerprint"]) == limit + 1
    assert oldest in payload["by_fingerprint"]
    assert "fp-during-failure" in payload["by_fingerprint"]

    # A later successful enumeration trims again, so the store stays bounded.
    monkeypatch.undo()
    record_report(_report(fingerprint="fp-after", preset_id="p-after"))
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert len(payload["by_fingerprint"]) == limit


_CHILD_SCRIPT = """
import json
import sys
from pathlib import Path

from quantide.config.paths import set_app_config_dir_override
from quantide.service import strategy_reports, strategy_runtime


class Exploding:
    @property
    def _runtime_specs(self):
        raise AttributeError("runtime specs unavailable")

    @property
    def _backtest_history(self):
        raise AttributeError("backtest history unavailable")

    @property
    def _state_file(self):
        raise AttributeError("state file unavailable")


set_app_config_dir_override(Path(sys.argv[1]))
limit = strategy_reports.MAX_FINGERPRINTS_PER_STRATEGY
for index in range(limit):
    strategy_reports.record_report(
        strategy_reports.StrategyWindTunnelReport(
            run_id="r",
            strategy_id="LightGBM30mStrategy",
            preset_id=f"p{index}",
            start="2024-01-02",
            end="2024-03-29",
            fingerprint=f"fp-{index}",
            status=strategy_reports.Status.PASS,
            checks=(),
            first_difference=None,
            generated_at=f"2026-06-{index + 1:02d}T00:00:00+00:00",
        )
    )
strategy_runtime.strategy_runtime_manager = Exploding()
strategy_reports.record_report(
    strategy_reports.StrategyWindTunnelReport(
        run_id="r",
        strategy_id="LightGBM30mStrategy",
        preset_id="p-failing",
        start="2024-01-02",
        end="2024-03-29",
        fingerprint="fp-during-failure",
        status=strategy_reports.Status.PASS,
        checks=(),
        first_difference=None,
        generated_at="2026-07-01T00:00:00+00:00",
    )
)
payload = json.loads(
    (Path(sys.argv[1]) / "strategies" / strategy_reports.REPORT_NAME).read_text(encoding="utf-8")
)
print("COUNT", len(payload["by_fingerprint"]))
print("OLDEST", "fp-0" in payload["by_fingerprint"])
"""


def test_non_import_failure_is_logged_by_a_real_child_process(tmp_path):
    """AC-6010: real disk store + real process, warning visible on stderr.

    The in-process test proves the branch; this runs the same fault in a fresh
    interpreter so the evidence is not produced by the test's own logging
    configuration.
    """
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo = Path(__file__).resolve().parents[4]
    env = {
        **os.environ,
        "QUANTIDE_CONFIG_HOME": str(tmp_path / "cfg"),
        "QUANTIDE_DATA_HOME": str(tmp_path / "market"),
        "QUANTIDE_LOG_HOME": str(tmp_path / "logs"),
        "PYTHONPATH": str(repo),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
    }
    completed = subprocess.run(
        [sys.executable, "-c", _CHILD_SCRIPT, str(tmp_path / "cfg")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        env=env,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    assert "指纹枚举失败" in completed.stderr
    assert "AttributeError" in completed.stderr
    # Nothing was evicted while enumeration was broken.
    assert f"COUNT {MAX_FINGERPRINTS_PER_STRATEGY + 1}" in completed.stdout
    assert "OLDEST True" in completed.stdout


def test_module_level_import_failure_is_also_logged(store, monkeypatch):
    """AC-6010: a non-ImportError while loading the module is logged too.

    ``from ... import strategy_runtime_manager`` can fail with something other
    than ImportError (for example a module ``__getattr__`` that raises).  That
    must not be silent, and it must not be mistaken for "nothing protected".
    """
    import json
    import sys
    import types

    from quantide.service import strategy_reports
    from quantide.service.strategy_reports import REPORT_NAME

    broken = types.ModuleType("quantide.service.strategy_runtime")

    def _explode(name: str):
        raise RuntimeError(f"{name} is unavailable")

    broken.__getattr__ = _explode  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "quantide.service.strategy_runtime", broken)

    limit = strategy_reports.MAX_FINGERPRINTS_PER_STRATEGY
    for index in range(limit):
        record_report(
            _report(
                fingerprint=f"fp-{index}",
                preset_id=f"p{index}",
                generated_at=f"2026-08-{index + 1:02d}T00:00:00+00:00",
            )
        )
    oldest = "fp-0"

    messages, handler_id, logger = _capture_warnings()
    try:
        record_report(_report(fingerprint="fp-module-failure", preset_id="p-module"))
    finally:
        logger.remove(handler_id)

    assert any("模块加载失败" in message for message in messages), messages
    assert any("RuntimeError" in message for message in messages), messages
    payload = json.loads((store / "strategies" / REPORT_NAME).read_text(encoding="utf-8"))
    assert len(payload["by_fingerprint"]) == limit + 1
    assert oldest in payload["by_fingerprint"]


class _EmptyRuntimeManager:
    """Live manager that legitimately holds no specs; only its state file matters."""

    _runtime_specs: dict = {}
    _backtest_history: dict = {}

    def __init__(self, state_path):
        self._path = state_path

    def _state_file(self):
        return self._path


def test_unreadable_state_file_preserves_protected_reports(store, monkeypatch):
    """AC-6010: a truncated ``strategy_runtimes.json`` is unknown, not empty.

    ``read_json_dict`` maps an unparseable file to ``{}``.  For the protection
    set that would silently mean "nothing is deployed" and let trimming delete
    a pinned report.  The entry point must instead warn, keep every report, and
    leave the broken file byte-identical until the user fixes it.
    """
    import json

    from quantide.config.paths import get_strategy_runtime_state_path
    from quantide.service import strategy_reports, strategy_runtime
    from quantide.service.strategy_reports import REPORT_NAME

    state_path = get_strategy_runtime_state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "strategy_runtimes": [
                    {"runtime_id": "paper:acct:pinned", "gate_fingerprint": "fp-pinned"}
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        strategy_runtime, "strategy_runtime_manager", _EmptyRuntimeManager(state_path)
    )

    limit = strategy_reports.MAX_FINGERPRINTS_PER_STRATEGY
    for index in range(limit):
        record_report(
            _report(
                fingerprint=f"fp-{index}",
                preset_id=f"p{index}",
                generated_at=f"2026-09-{index + 1:02d}T00:00:00+00:00",
            )
        )
    path = store / "strategies" / REPORT_NAME
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert "fp-pinned" not in payload["by_fingerprint"]
    assert len(payload["by_fingerprint"]) == limit

    # A report written while the state file is valid stays protected.
    record_report(_report(fingerprint="fp-pinned", preset_id="p-pinned"))
    assert load_report("LightGBM30mStrategy", fingerprint="fp-pinned") is not None

    # Now truncate the state file: it still exists, but cannot be parsed.
    broken = state_path.read_text(encoding="utf-8")[:20]
    state_path.write_text(broken, encoding="utf-8")

    messages, handler_id, logger = _capture_warnings()
    try:
        record_report(_report(fingerprint="fp-new", preset_id="p-new"))
    finally:
        logger.remove(handler_id)

    assert any("运行时状态文件无法读取" in message for message in messages), messages
    assert not any(broken in message for message in messages), "raw content leaked"
    assert state_path.read_text(encoding="utf-8") == broken

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert len(payload["by_fingerprint"]) == limit + 2
    assert "fp-pinned" in payload["by_fingerprint"]

    # After repair the old protection is honoured again and trimming resumes.
    state_path.write_text(
        json.dumps(
            {
                "strategy_runtimes": [
                    {"runtime_id": "paper:acct:pinned", "gate_fingerprint": "fp-pinned"}
                ]
            }
        ),
        encoding="utf-8",
    )
    record_report(_report(fingerprint="fp-after-repair", preset_id="p-after"))
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert len(payload["by_fingerprint"]) == limit + 1
    assert "fp-pinned" in payload["by_fingerprint"]


_STATE_FILE_CHILD_SCRIPT = """
import json
import sys
from pathlib import Path

from quantide.config.paths import set_app_config_dir_override, get_strategy_runtime_state_path
from quantide.service import strategy_reports, strategy_runtime


class Empty:
    _runtime_specs = {}
    _backtest_history = {}

    def _state_file(self):
        return get_strategy_runtime_state_path()


def write_report(fingerprint, generated_at):
    strategy_reports.record_report(
        strategy_reports.StrategyWindTunnelReport(
            run_id="r",
            strategy_id="LightGBM30mStrategy",
            preset_id=fingerprint,
            start="2024-01-02",
            end="2024-03-29",
            fingerprint=fingerprint,
            status=strategy_reports.Status.PASS,
            checks=(),
            first_difference=None,
            generated_at=generated_at,
        )
    )


config_home = Path(sys.argv[1])
set_app_config_dir_override(config_home)
strategy_runtime.strategy_runtime_manager = Empty()

state_path = get_strategy_runtime_state_path()
state_path.parent.mkdir(parents=True, exist_ok=True)
state_path.write_text(
    json.dumps({"strategy_runtimes": [{"gate_fingerprint": "fp-pinned"}]}), encoding="utf-8"
)

limit = strategy_reports.MAX_FINGERPRINTS_PER_STRATEGY
for index in range(limit):
    write_report(f"fp-{index}", f"2026-09-{index + 1:02d}T00:00:00+00:00")
write_report("fp-pinned", "2026-09-30T00:00:00+00:00")

report_path = config_home / "strategies" / strategy_reports.REPORT_NAME
before = json.loads(report_path.read_text(encoding="utf-8"))
print("BEFORE", len(before["by_fingerprint"]), "fp-pinned" in before["by_fingerprint"])

broken = state_path.read_text(encoding="utf-8")[:25]
state_path.write_text(broken, encoding="utf-8")
write_report("fp-new", "2026-10-01T00:00:00+00:00")
print("STATE_UNCHANGED", state_path.read_text(encoding="utf-8") == broken)

after = json.loads(report_path.read_text(encoding="utf-8"))
print("AFTER", len(after["by_fingerprint"]), "fp-pinned" in after["by_fingerprint"],
      "fp-new" in after["by_fingerprint"])

state_path.write_text(
    json.dumps({"strategy_runtimes": [{"gate_fingerprint": "fp-pinned"}]}), encoding="utf-8"
)
write_report("fp-repaired", "2026-10-02T00:00:00+00:00")
fixed = json.loads(report_path.read_text(encoding="utf-8"))
print("FIXED", len(fixed["by_fingerprint"]), "fp-pinned" in fixed["by_fingerprint"])
"""


def test_truncated_state_file_is_a_real_disk_regression(tmp_path):
    """AC-6010: same fault through a real process and a real out-of-tree store."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo = Path(__file__).resolve().parents[4]
    config_home = tmp_path / "cfg"
    env = {
        **os.environ,
        "QUANTIDE_CONFIG_HOME": str(config_home),
        "QUANTIDE_DATA_HOME": str(tmp_path / "market"),
        "QUANTIDE_LOG_HOME": str(tmp_path / "logs"),
        "PYTHONPATH": str(repo),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
    }
    completed = subprocess.run(
        [sys.executable, "-c", _STATE_FILE_CHILD_SCRIPT, str(config_home)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        env=env,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    limit = MAX_FINGERPRINTS_PER_STRATEGY
    assert f"BEFORE {limit + 1} True" in completed.stdout
    assert "运行时状态文件无法读取" in completed.stderr
    assert "STATE_UNCHANGED True" in completed.stdout
    assert f"AFTER {limit + 2} True True" in completed.stdout
    assert f"FIXED {limit + 1} True" in completed.stdout


def test_valid_but_empty_state_file_trims_without_a_warning(store, monkeypatch):
    """AC-6010: an existing, readable, empty state file is legitimately empty."""
    import json

    from quantide.config.paths import get_strategy_runtime_state_path
    from quantide.service import strategy_reports, strategy_runtime
    from quantide.service.strategy_reports import REPORT_NAME

    state_path = get_strategy_runtime_state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        strategy_runtime, "strategy_runtime_manager", _EmptyRuntimeManager(state_path)
    )

    messages, handler_id, logger = _capture_warnings()
    try:
        limit = strategy_reports.MAX_FINGERPRINTS_PER_STRATEGY
        for index in range(limit + 2):
            record_report(
                _report(
                    fingerprint=f"fp-{index}",
                    preset_id=f"p{index}",
                    generated_at=f"2026-11-{index + 1:02d}T00:00:00+00:00",
                )
            )
    finally:
        logger.remove(handler_id)

    assert messages == []
    payload = json.loads((store / "strategies" / REPORT_NAME).read_text(encoding="utf-8"))
    assert len(payload["by_fingerprint"]) == limit


def _write_state(store, payload_text: str):
    from quantide.config.paths import get_strategy_runtime_state_path

    state_path = get_strategy_runtime_state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(payload_text, encoding="utf-8")
    return state_path


def test_invalid_protection_field_type_skips_trimming(store, monkeypatch):
    """AC-6010: a parseable state file with a wrong field type is still untrusted.

    ``{"strategy_runtimes": "not-a-collection"}`` parses fine, so a reader that
    only checks JSON validity would report "nothing protected" and trim the
    pinned report away.  The protection entry point must diagnose the structural
    error, keep every report, and leave the file untouched.
    """
    import json

    from quantide.service import strategy_reports, strategy_runtime
    from quantide.service.strategy_reports import REPORT_NAME

    state_path = _write_state(
        store, '{"strategy_runtimes": [{"gate_fingerprint": "fp-pinned"}]}'
    )
    monkeypatch.setattr(
        strategy_runtime, "strategy_runtime_manager", _EmptyRuntimeManager(state_path)
    )
    limit = strategy_reports.MAX_FINGERPRINTS_PER_STRATEGY
    for index in range(limit):
        record_report(
            _report(
                fingerprint=f"fp-{index}",
                preset_id=f"p{index}",
                generated_at=f"2026-09-{index + 1:02d}T00:00:00+00:00",
            )
        )
    record_report(_report(fingerprint="fp-pinned", preset_id="p-pinned"))

    broken = '{"strategy_runtimes": "not-a-collection"}'
    state_path.write_text(broken, encoding="utf-8")

    messages, handler_id, logger = _capture_warnings()
    try:
        record_report(_report(fingerprint="fp-new", preset_id="p-new"))
    finally:
        logger.remove(handler_id)

    assert any("运行时状态字段结构无效" in message for message in messages), messages
    assert any("strategy_runtimes" in message for message in messages), messages
    assert state_path.read_text(encoding="utf-8") == broken

    payload = json.loads((store / "strategies" / REPORT_NAME).read_text(encoding="utf-8"))
    assert len(payload["by_fingerprint"]) == limit + 2
    assert "fp-pinned" in payload["by_fingerprint"]
    assert "fp-new" in payload["by_fingerprint"]

    # Repair: the pinned fingerprint is honoured again and trimming resumes.
    state_path.write_text(
        json.dumps({"strategy_runtimes": [{"gate_fingerprint": "fp-pinned"}]}), encoding="utf-8"
    )
    record_report(_report(fingerprint="fp-repaired", preset_id="p-repaired"))
    payload = json.loads((store / "strategies" / REPORT_NAME).read_text(encoding="utf-8"))
    assert len(payload["by_fingerprint"]) == limit + 1
    assert "fp-pinned" in payload["by_fingerprint"]


@pytest.mark.parametrize(
    "payload_text",
    [
        '{"strategy_runtimes": [{"gate_fingerprint": 123}]}',
        '{"strategy_runtimes": ["not-a-spec"]}',
        '{"strategy_runtimes": {"a": {"gate_snapshot": "not-a-dict"}}}',
        '{"runtime_specs": 7}',
        '{"backtest_history": true}',
    ],
)
def test_each_malformed_protection_shape_is_diagnosed(store, monkeypatch, payload_text):
    """AC-6010: element and snapshot shapes are checked, not silently coerced."""
    from quantide.service import strategy_reports, strategy_runtime

    state_path = _write_state(store, payload_text)
    monkeypatch.setattr(
        strategy_runtime, "strategy_runtime_manager", _EmptyRuntimeManager(state_path)
    )
    limit = strategy_reports.MAX_FINGERPRINTS_PER_STRATEGY
    for index in range(limit):
        record_report(
            _report(
                fingerprint=f"fp-{index}",
                preset_id=f"p{index}",
                generated_at=f"2026-09-{index + 1:02d}T00:00:00+00:00",
            )
        )

    messages, handler_id, logger = _capture_warnings()
    try:
        record_report(_report(fingerprint="fp-extra", preset_id="p-extra"))
    finally:
        logger.remove(handler_id)

    assert any("结构无效" in message for message in messages), messages
    assert state_path.read_text(encoding="utf-8") == payload_text
    import json

    from quantide.service.strategy_reports import REPORT_NAME

    payload = json.loads((store / "strategies" / REPORT_NAME).read_text(encoding="utf-8"))
    assert len(payload["by_fingerprint"]) == limit + 1


def test_valid_mapping_and_missing_sections_are_trusted(store, monkeypatch):
    """AC-6010: documented shapes (dict of specs, absent sections) do not warn."""
    from quantide.service import strategy_reports, strategy_runtime

    state_path = _write_state(
        store,
        '{"strategy_runtimes": {"rt-1": {"gate_fingerprint": "fp-pinned"}},'
        ' "runtime_specs": {"rt-2": {"pass_fingerprint": "fp-two"}},'
        ' "unrelated": "ignored"}',
    )
    monkeypatch.setattr(
        strategy_runtime, "strategy_runtime_manager", _EmptyRuntimeManager(state_path)
    )
    messages, handler_id, logger = _capture_warnings()
    try:
        protected, complete = strategy_reports._protected_fingerprints(
            store / "strategies" / "strategy_reports.json"
        )
    finally:
        logger.remove(handler_id)

    assert messages == []
    assert complete is True
    assert protected == {"fp-pinned", "fp-two"}


_STRUCTURE_CHILD_SCRIPT = """
import json
import sys
from pathlib import Path

from quantide.config.paths import get_strategy_runtime_state_path, set_app_config_dir_override
from quantide.service import strategy_reports, strategy_runtime


class Empty:
    _runtime_specs = {}
    _backtest_history = {}

    def _state_file(self):
        return get_strategy_runtime_state_path()


def write_report(fingerprint, generated_at):
    strategy_reports.record_report(
        strategy_reports.StrategyWindTunnelReport(
            run_id="r",
            strategy_id="LightGBM30mStrategy",
            preset_id=fingerprint,
            start="2024-01-02",
            end="2024-03-29",
            fingerprint=fingerprint,
            status=strategy_reports.Status.PASS,
            checks=(),
            first_difference=None,
            generated_at=generated_at,
        )
    )


config_home = Path(sys.argv[1])
set_app_config_dir_override(config_home)
strategy_runtime.strategy_runtime_manager = Empty()
state_path = get_strategy_runtime_state_path()
state_path.parent.mkdir(parents=True, exist_ok=True)
state_path.write_text(
    json.dumps({"strategy_runtimes": [{"gate_fingerprint": "fp-pinned"}]}), encoding="utf-8"
)

limit = strategy_reports.MAX_FINGERPRINTS_PER_STRATEGY
for index in range(limit):
    write_report(f"fp-{index}", f"2026-09-{index + 1:02d}T00:00:00+00:00")
write_report("fp-pinned", "2026-09-30T00:00:00+00:00")

broken = json.dumps({"strategy_runtimes": "not-a-collection"})
state_path.write_text(broken, encoding="utf-8")
write_report("fp-new", "2026-10-01T00:00:00+00:00")
print("STATE_UNCHANGED", state_path.read_text(encoding="utf-8") == broken)

report_path = config_home / "strategies" / strategy_reports.REPORT_NAME
after = json.loads(report_path.read_text(encoding="utf-8"))
print("AFTER", len(after["by_fingerprint"]), "fp-pinned" in after["by_fingerprint"],
      "fp-new" in after["by_fingerprint"])

state_path.write_text(
    json.dumps({"strategy_runtimes": [{"gate_fingerprint": "fp-pinned"}]}), encoding="utf-8"
)
write_report("fp-repaired", "2026-10-02T00:00:00+00:00")
fixed = json.loads(report_path.read_text(encoding="utf-8"))
print("FIXED", len(fixed["by_fingerprint"]), "fp-pinned" in fixed["by_fingerprint"])
"""


def test_invalid_field_type_is_a_real_disk_regression(tmp_path):
    """AC-6010: same malformed-field fault through a real process and store."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo = Path(__file__).resolve().parents[4]
    config_home = tmp_path / "cfg"
    env = {
        **os.environ,
        "QUANTIDE_CONFIG_HOME": str(config_home),
        "QUANTIDE_DATA_HOME": str(tmp_path / "market"),
        "QUANTIDE_LOG_HOME": str(tmp_path / "logs"),
        "PYTHONPATH": str(repo),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
    }
    completed = subprocess.run(
        [sys.executable, "-c", _STRUCTURE_CHILD_SCRIPT, str(config_home)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        env=env,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    limit = MAX_FINGERPRINTS_PER_STRATEGY
    assert "运行时状态字段结构无效" in completed.stderr
    assert "STATE_UNCHANGED True" in completed.stdout
    assert f"AFTER {limit + 2} True True" in completed.stdout
    assert f"FIXED {limit + 1} True" in completed.stdout


class _MalformedLiveManager:
    """Live manager whose spec mapping is the wrong JSON shape."""

    _runtime_specs: list = []
    _backtest_history: dict = {}

    def _state_file(self):
        return None


def test_malformed_live_spec_mapping_skips_trimming(store, monkeypatch):
    """AC-6010: the live manager's spec map is validated too."""
    from quantide.service import strategy_reports, strategy_runtime

    monkeypatch.setattr(
        strategy_runtime, "strategy_runtime_manager", _MalformedLiveManager()
    )
    messages, handler_id, logger = _capture_warnings()
    try:
        protected, complete = strategy_reports._protected_fingerprints(
            store / "strategies" / "strategy_reports.json"
        )
    finally:
        logger.remove(handler_id)

    assert messages
    assert complete is False
    assert protected == set()
