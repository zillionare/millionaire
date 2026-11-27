"""Durable strategy verdicts: one badge per scope, STALE on any change."""

from __future__ import annotations

import datetime as dt

import pytest

from quantide.service.strategy_reports import (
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
