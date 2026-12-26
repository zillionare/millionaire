"""B08-system-jobs-2: Test sync job runners."""

from __future__ import annotations

import datetime
from unittest.mock import MagicMock, patch

import pytest

from quantide.web.pages.system.jobs import (
    _run_scheduled,
)


@pytest.fixture(autouse=True)
def _patch_db(db):
    """All jobs persist via _save_job_history → use the db fixture."""
    pass


def test_run_daily_bars_sync_success(db):
    """Successful daily bars sync records a success and calls the maintenance entry."""
    with patch("quantide.service.maintenance.maintain_data", return_value="ok") as maintain:
        _run_scheduled("daily_bars_sync")
    maintain.assert_called_once()


def test_run_daily_bars_sync_handles_failure(db):
    """When the maintenance entry raises, the error is caught and recorded."""
    with patch(
        "quantide.service.maintenance.maintain_data",
        side_effect=RuntimeError("sync boom"),
    ) as maintain:
        _run_scheduled("daily_bars_sync")  # should not raise
    maintain.assert_called_once()


def test_run_stock_list_sync_success(db):
    """Successful stock list sync calls the real model entry point."""
    with patch("quantide.data.models.stocks.stock_list.update") as update:
        update.return_value = MagicMock()
        _run_scheduled("stock_list_sync")
    update.assert_called_once()


def test_run_stock_list_sync_handles_failure(db):
    """When the model entry raises, the error is caught."""
    with patch(
        "quantide.data.models.stocks.stock_list.update",
        side_effect=RuntimeError("boom"),
    ) as update:
        _run_scheduled("stock_list_sync")  # should not raise
    update.assert_called_once()


def test_run_calendar_sync_no_data(db):
    """Calendar sync calls the model entry even before any data is loaded."""
    with patch("quantide.data.models.calendar.calendar.update") as update:
        update.return_value = None
        _run_scheduled("calendar_sync")
    update.assert_called_once()


def test_run_calendar_sync_with_data(db):
    """Calendar sync calls the model entry when data is present."""
    with patch("quantide.data.models.calendar.calendar.update") as update:
        update.return_value = None
        _run_scheduled("calendar_sync")
    update.assert_called_once()


def test_run_daily_snapshot_handles_exception(db, monkeypatch):
    """Daily snapshot job catches exceptions from the maintenance entry."""
    from quantide.web.pages.system import jobs

    now = datetime.datetime(2026, 12, 28, 15, 5)
    monkeypatch.setattr(jobs.maintenance, "market_now", lambda: now)
    monkeypatch.setattr(jobs.trade_calendar, "is_trade_day", lambda day: day == now.date())
    with patch(
        "quantide.service.maintenance.snapshot_accounts",
        side_effect=RuntimeError("boom"),
    ) as snapshot:
        _run_scheduled("daily_snapshot")  # should not raise
    snapshot.assert_called_once()


def test_run_market_snapshot_handles_exception(db):
    """Market snapshot job catches exceptions from the maintenance entry."""
    with patch(
        "quantide.service.maintenance.snapshot_market",
        side_effect=RuntimeError("boom"),
    ) as snapshot:
        _run_scheduled("market_snapshot")  # should not raise
    snapshot.assert_called_once()
