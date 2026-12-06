"""The wizard's 30-minute choice maps to a concrete minute-sync request."""

from __future__ import annotations

import datetime as dt

import pytest

from quantide.data.datasets.example_pool import EXAMPLE_POOL_30M
from quantide.service.minute30_plan import (
    ALL_SHSZ_NOTE,
    minute30_request,
    sync_params_fields,
)

END = dt.date(2024, 12, 31)


def test_example_pool_downloads_only_the_fixed_pool_for_one_year():
    request = minute30_request("example_pool", end=END)
    assert request.assets == EXAMPLE_POOL_30M
    assert len(request.assets) == 30
    assert request.start == dt.date(2023, 12, 31)
    assert request.end == END
    assert request.background is False
    assert request.downloads is True


def test_example_pool_handles_a_leap_day_window():
    request = minute30_request("example_pool", end=dt.date(2024, 2, 29))
    assert request.start == dt.date(2023, 2, 28)


def test_all_shsz_is_a_background_job_that_names_beijing():
    request = minute30_request("all_shsz", end=END)
    assert request.assets == ()
    assert request.background is True
    assert request.downloads is True
    assert request.note == ALL_SHSZ_NOTE
    assert "北交所" in request.note


def test_none_downloads_nothing():
    request = minute30_request("none", end=END)
    assert request.downloads is False
    assert request.assets == ()
    assert "补齐入口" in request.note


def test_unknown_mode_is_rejected_not_treated_as_all():
    with pytest.raises(ValueError, match="30 分钟线"):
        minute30_request("bogus", end=END)


def test_sync_params_fields_for_example_pool_lists_the_assets():
    fields = sync_params_fields(minute30_request("example_pool", end=END))
    assert fields.include_minute is True
    assert fields.minute_assets == EXAMPLE_POOL_30M


def test_sync_params_fields_for_all_shsz_leaves_assets_empty():
    fields = sync_params_fields(minute30_request("all_shsz", end=END))
    assert fields.include_minute is True
    assert fields.minute_assets == ()


def test_sync_params_fields_for_none_skips_minutes():
    fields = sync_params_fields(minute30_request("none", end=END))
    assert fields.include_minute is False
    assert fields.minute_assets == ()
