"""Schedule formatting, dispatch, status and history in data sync settings."""

from __future__ import annotations

import datetime
from unittest.mock import MagicMock, patch

import pytest

from quantide.web.pages.system import jobs as jobs_mod
from quantide.web.pages.system.jobs import (
    PREDEFINED_JOBS,
    JobHistoryRecord,
    _build_detail_panel,
    _build_history_table,
    _build_job_status_badge,
    _build_jobs_table,
    _build_status_dot,
    _format_cron,
    _get_job_status,
    _job_enabled_state,
    _run_scheduled,
    job_detail,
    run_job,
    toggle_job,
)

# ---------------------------------------------------------------------------
# _format_cron
# ---------------------------------------------------------------------------


def test_format_cron_weekdays():
    """[AC-NFR1101-01] test_format_cron_weekdays."""
    assert _format_cron("0 18 * * 1-5") == "每天 18:00 (周一至周五)"


def test_format_cron_every_day():
    """[AC-NFR1101-01] test_format_cron_every_day."""
    assert _format_cron("30 9 * * *") == "每天 9:30"


def test_format_cron_monday():
    """[AC-NFR1101-01] test_format_cron_monday."""
    assert _format_cron("0 10 * * 1") == "每周一 10:00"


def test_format_cron_every_n_minutes():
    # "*/5 * * * *" - falls through to fallback; just exercise the path
    """[AC-NFR1101-01] test_format_cron_every_n_minutes."""
    out = _format_cron("*/5 * * * *")
    assert isinstance(out, str) and out


def test_format_cron_unsupported_returns_raw():
    """[AC-NFR1101-01] Non-standard cron returns input unchanged."""
    raw = "0 0 * * * 2024"
    assert _format_cron(raw) == raw


def test_format_cron_too_short_returns_raw():
    """[AC-NFR1101-01] test_format_cron_too_short_returns_raw."""
    assert _format_cron("a b c") == "a b c"


# ---------------------------------------------------------------------------
# _run_* task functions (sync flows)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fail", [False, True])
def test_scheduled_maintenance_records_one_outcome(db, monkeypatch, fail):
    job = MagicMock(return_value="已更新", side_effect=RuntimeError("boom") if fail else None)
    monkeypatch.setattr(jobs_mod.maintenance, "maintain_data", job)
    with patch.object(jobs_mod, "_save_job_history") as save:
        _run_scheduled("daily_bars_sync")
    job.assert_called_once_with()
    save.assert_called_once()
    assert save.call_args.args[0] == "daily_bars_sync"
    assert save.call_args.args[2:4] == (("error", "boom") if fail else ("success", "已更新"))


def test_run_daily_snapshot(db, monkeypatch):
    now = datetime.datetime(2026, 12, 28, 15, 5)
    monkeypatch.setattr(jobs_mod.maintenance, "market_now", lambda: now)
    monkeypatch.setattr(jobs_mod.trade_calendar, "is_trade_day", lambda day: day == now.date())
    with patch.object(jobs_mod, "_save_job_history") as mock_save:
        _run_scheduled("daily_snapshot")
    mock_save.assert_called_once()
    saved_args = mock_save.call_args.args
    assert saved_args[0] == "daily_snapshot"
    assert saved_args[2] == "success"


def test_run_market_snapshot_skip_writes_no_history(db):
    """A skipped internal snapshot (outside session / no quotes) logs nothing to history."""
    with (
        patch.object(
            jobs_mod.maintenance,
            "snapshot_market",
            return_value=jobs_mod.maintenance.SkippedJob("尚未收到行情，已跳过"),
        ) as snapshot,
        patch.object(jobs_mod, "_save_job_history") as mock_save,
    ):
        _run_scheduled("market_snapshot")
    snapshot.assert_called_once_with()
    mock_save.assert_not_called()


# ---------------------------------------------------------------------------
# JobHistoryRecord + _build_* UI components
# ---------------------------------------------------------------------------


def test_job_history_record_from_dict():
    """[AC-NFR1101-01] JobHistoryRecord.from_dict parses dict to record."""

    class _R(dict):
        def get(self, k, d=None):
            return super().get(k, d)

    d = {
        "job_id": "x",
        "job_name": "X",
        "executed_at": "2024-01-01 10:00:00",
        "status": "success",
        "message": "ok",
        "duration_ms": 100,
    }
    rec = JobHistoryRecord.from_dict(d)
    assert rec is not None
    assert rec.job_id == "x"


def test_build_job_status_badge_enabled():
    """[AC-NFR1101-01] test_build_job_status_badge_enabled."""
    out = _build_job_status_badge(True)
    assert out is not None


def test_build_job_status_badge_disabled():
    """[AC-NFR1101-01] test_build_job_status_badge_disabled."""
    out = _build_job_status_badge(False)
    assert out is not None


def test_build_status_dot_enabled():
    """[AC-NFR1101-01] test_build_status_dot_enabled."""
    out = _build_status_dot(True)
    assert out == "🟢"


def test_build_status_dot_disabled():
    """[AC-NFR1101-01] test_build_status_dot_disabled."""
    out = _build_status_dot(False)
    assert out == "🔴"


def test_build_history_table_empty():
    """[AC-NFR1101-01] test_build_history_table_empty."""
    out = _build_history_table([])
    assert out is not None


def test_build_history_table_success():
    """[AC-NFR1101-01] test_build_history_table_success."""
    rec = JobHistoryRecord(
        id="1",
        job_id="x",
        job_name="X",
        executed_at=__import__("datetime").datetime(2024, 1, 1, 10, 0),
        status="success",
        message="ok",
        duration_ms=100,
    )
    out = _build_history_table([rec])
    assert out is not None


def test_build_history_table_error():
    """[AC-NFR1101-01] test_build_history_table_error."""
    rec = JobHistoryRecord(
        id="1",
        job_id="x",
        job_name="X",
        executed_at=__import__("datetime").datetime(2024, 1, 1, 10, 0),
        status="error",
        message="boom",
        duration_ms=100,
    )
    out = _build_history_table([rec])
    assert out is not None


# ---------------------------------------------------------------------------
# _get_job_status
# ---------------------------------------------------------------------------


def test_get_job_status_no_scheduler_job(db):
    """[AC-NFR1101-01] When scheduler has no job, has_scheduler_job=False."""
    with patch.object(jobs_mod, "scheduler") as mock_sched:
        mock_sched.scheduler.get_job = MagicMock(return_value=None)
        out = _get_job_status("x")
    assert out["id"] == "x"
    assert out["has_scheduler_job"] is False
    assert out["next_run"] is None


def test_get_job_status_with_scheduler_job(db):
    """[AC-NFR1101-01] When scheduler has a job, includes next_run_time."""
    fake_job = MagicMock()
    fake_job.next_run_time = __import__("datetime").datetime(2024, 1, 1, 10, 0)
    with patch.object(jobs_mod, "scheduler") as mock_sched:
        mock_sched.scheduler.get_job = MagicMock(return_value=fake_job)
        out = _get_job_status("x")
    assert out["has_scheduler_job"] is True
    assert out["next_run"] is not None


def test_get_job_status_with_history(db):
    """[AC-NFR1101-01] When history exists, includes last_run."""
    rec = JobHistoryRecord(
        id="1",
        job_id="x",
        job_name="X",
        executed_at=__import__("datetime").datetime(2024, 1, 1, 10, 0),
        status="success",
        message="ok",
        duration_ms=100,
    )
    with patch.object(jobs_mod, "scheduler") as mock_sched:
        mock_sched.scheduler.get_job = MagicMock(return_value=None)
        with patch.object(jobs_mod, "_get_job_history", return_value=[rec]):
            out = _get_job_status("x")
    assert out["last_run"] == rec


# ---------------------------------------------------------------------------
# run_job + job_detail + _build_jobs_table + _build_detail_panel + _get_job_status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_job_unknown():
    """Unknown job_id → redirect to /system/jobs/."""
    with patch("quantide.web.pages.system.jobs.require_admin", return_value=None):
        resp = await run_job(MagicMock(), "unknown-job")
    assert "redirect" in str(resp).lower() or "system/jobs" in str(resp).lower()


@pytest.mark.asyncio
async def test_run_job_success(db):
    """Known job_id → calls _run_job_now."""
    with (
        patch("quantide.web.pages.system.jobs.require_admin", return_value=None),
        patch("quantide.web.pages.system.jobs._run_job_now") as mock_run,
    ):
        # Pick a real predefined job
        jid = list(PREDEFINED_JOBS.keys())[0]
        resp = await run_job(MagicMock(), jid)
    mock_run.assert_called_once_with(jid)
    assert resp.status_code == 303


@pytest.mark.asyncio
async def test_run_job_exception(db):
    """When _run_job_now raises, still redirects."""
    with (
        patch("quantide.web.pages.system.jobs.require_admin", return_value=None),
        patch("quantide.web.pages.system.jobs._run_job_now") as mock_run,
    ):
        mock_run.side_effect = Exception("boom")
        jid = list(PREDEFINED_JOBS.keys())[0]
        resp = await run_job(MagicMock(), jid)
    assert resp is not None


@pytest.mark.asyncio
async def test_job_detail_unknown():
    resp = await job_detail("unknown-job")
    assert resp is not None


@pytest.mark.asyncio
async def test_job_detail_known(db):
    """Known job_id → returns _build_detail_panel output."""
    with patch("quantide.web.pages.system.jobs._build_detail_panel", return_value="detail"):
        jid = list(PREDEFINED_JOBS.keys())[0]
        resp = await job_detail(jid)
    assert resp == "detail"


def test_build_jobs_table_empty():
    """[AC-NFR1101-01] test_build_jobs_table_empty."""
    out = _build_jobs_table([])
    assert out is not None


def test_build_detail_panel():
    """[AC-NFR1101-01] test_build_detail_panel."""
    jid = list(PREDEFINED_JOBS.keys())[0]
    out = _build_detail_panel(jid)
    assert out is not None


def test_build_detail_panel_unknown():
    """[AC-NFR1101-01] test_build_detail_panel_unknown."""
    out = _build_detail_panel("unknown-job")
    assert out is not None


# ---------------------------------------------------------------------------
# toggle_job
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_toggle_job_unknown():
    """Unknown job_id → redirect."""
    with patch("quantide.web.pages.system.jobs.require_admin", return_value=None):
        resp = await toggle_job(MagicMock(), "unknown-job")
    assert resp is not None


@pytest.mark.asyncio
async def test_toggle_job_toggle_enable(db):
    """When currently disabled → enables."""
    with (
        patch("quantide.web.pages.system.jobs.require_admin", return_value=None),
        patch("quantide.web.pages.system.jobs._toggle_job") as mock_toggle,
    ):
        jid = list(PREDEFINED_JOBS.keys())[0]
        # Force current state to False
        _job_enabled_state[jid] = False
        try:
            assert (await toggle_job(MagicMock(), jid)).status_code == 303
        finally:
            _job_enabled_state.pop(jid, None)
        mock_toggle.assert_called_once_with(jid, True)


@pytest.mark.asyncio
async def test_toggle_job_toggle_disable(db):
    """When currently enabled → disables."""
    with (
        patch("quantide.web.pages.system.jobs.require_admin", return_value=None),
        patch("quantide.web.pages.system.jobs._toggle_job") as mock_toggle,
    ):
        jid = list(PREDEFINED_JOBS.keys())[0]
        _job_enabled_state[jid] = True
        try:
            assert (await toggle_job(MagicMock(), jid)).status_code == 303
        finally:
            _job_enabled_state.pop(jid, None)
        mock_toggle.assert_called_once_with(jid, False)
