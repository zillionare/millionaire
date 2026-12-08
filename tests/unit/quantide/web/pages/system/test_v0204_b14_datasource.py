"""B14-datasource: datasource configuration page coverage.

The data-coverage overview moved to ``/system/market`` and the manual sync entry
point moved to ``/system/jobs``; this module keeps the configuration-form paths
covered.
"""

from __future__ import annotations

import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from quantide.web.pages.system import datasource as ds_mod
from quantide.web.pages.system.datasource import (
    _load_datasource_config,
    save_config as ds_save_config,
)


def test_load_datasource_config_exception_uses_settings_branch():
    with patch.object(ds_mod, "db") as mock_db:
        table = MagicMock()
        table.get = MagicMock(side_effect=RuntimeError("db down"))
        mock_db.__getitem__.return_value = table
        out = _load_datasource_config()
    assert "data_source" in out
    assert out["history_years"] == 1


def test_load_datasource_config_row_none_falls_to_settings():
    with patch.object(ds_mod, "db") as mock_db:
        table = MagicMock()
        table.get = MagicMock(return_value=None)
        mock_db.__getitem__.return_value = table
        out = _load_datasource_config()
    assert out["history_years"] == 1


@pytest.mark.asyncio
async def test_save_config_success_renders_success_message():
    req = MagicMock()
    req.form = AsyncMock(
        return_value={
            "data_source": "tushare",
            "tushare_token": "abc",
            "epoch": "2024-01-01",
            "history_years": "5",
        }
    )
    saved_cfg = {
        "data_source": "tushare",
        "tushare_token": "abc",
        "epoch": 7,
        "history_years": 5,
    }
    with patch("quantide.web.pages.system._auth.require_admin", return_value=None), patch.object(
        ds_mod, "_load_datasource_config"
    ) as load, patch.object(
        ds_mod, "init_wizard"
    ) as mock_iw, patch.object(ds_mod, "_render_page", return_value="rendered") as render:
        load.side_effect = [{}, saved_cfg]
        mock_iw.save_data_init_config = MagicMock()
        out = await ds_save_config(req)
    assert out == "rendered"
    call_kwargs = mock_iw.save_data_init_config.call_args.kwargs
    assert call_kwargs["epoch"] == datetime.date(2024, 1, 1)
    assert call_kwargs["history_years"] == 5
    assert render.call_args.kwargs["success_message"] == "数据源配置已保存"


@pytest.mark.asyncio
async def test_save_config_invalid_epoch_renders_error_message():
    req = MagicMock()
    req.form = AsyncMock(
        return_value={
            "data_source": "tushare",
            "tushare_token": "",
            "epoch": "not-a-date",
            "history_years": "3",
        }
    )
    with patch("quantide.web.pages.system._auth.require_admin", return_value=None), patch.object(
        ds_mod, "_load_datasource_config", return_value={}
    ), patch.object(
        ds_mod, "init_wizard"
    ) as mock_iw, patch.object(ds_mod, "_render_page", return_value="rendered") as render:
        mock_iw.save_data_init_config = MagicMock(side_effect=ValueError("bad date"))
        out = await ds_save_config(req)
    assert out == "rendered"
    assert "保存失败" in render.call_args.kwargs["error_message"]


@pytest.mark.asyncio
async def test_save_config_offloads_blocking_calls_via_run_blocking():
    """R-18: save_config must never run provider_listing or config I/O directly on event loop."""
    req = MagicMock()
    req.form = AsyncMock(
        return_value={
            "data_source": "tushare",
            "tushare_token": "abc",
            "epoch": "2024-01-01",
            "history_years": "5",
        }
    )
    saved_cfg = {
        "data_source": "tushare",
        "tushare_token": "abc",
        "epoch": 7,
        "history_years": 5,
    }
    offloaded: list[str] = []

    async def _spy_run_blocking(func, *args, **kwargs):
        offloaded.append(getattr(func, "__name__", repr(func)))
        return func(*args, **kwargs)

    with patch("quantide.web.pages.system._auth.require_admin", return_value=None), patch.object(
        ds_mod, "_load_datasource_config", side_effect=[{}, saved_cfg]
    ), patch.object(
        ds_mod, "init_wizard"
    ) as mock_iw, patch.object(
        ds_mod, "provider_listing", return_value={"providers": [], "skipped": [], "enabled": {}}
    ), patch.object(
        ds_mod, "_render_page", return_value="rendered"
    ) as render, patch(
        "quantide.service.background.run_blocking", side_effect=_spy_run_blocking
    ):
        mock_iw.save_data_init_config = MagicMock()
        out = await ds_save_config(req)

    assert out == "rendered"
    assert any("provider_listing" in name for name in offloaded)
    assert "listing" in render.call_args.kwargs
