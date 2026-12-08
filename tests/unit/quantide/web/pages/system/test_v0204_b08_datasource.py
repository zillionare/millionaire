"""B08-datasource: datasource configuration page helpers and loaders."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from quantide.web.pages.system import datasource as ds_mod
from quantide.web.pages.system.datasource import (
    _build_config_card,
    _build_flash,
    _load_datasource_config,
)


# ---------------------------------------------------------------------------
# _build_flash
# ---------------------------------------------------------------------------


def test_build_flash_success():
    assert _build_flash("All good", "success") is not None


def test_build_flash_error():
    assert _build_flash("Boom", "error") is not None


def test_build_flash_info_falls_back_to_success():
    assert _build_flash("Note", "info") is not None


# ---------------------------------------------------------------------------
# _build_config_card
# ---------------------------------------------------------------------------


def test_build_config_card_full():
    out = _build_config_card(
        {
            "data_source": "tushare",
            "tushare_token": "abc",
            "epoch": 5,
            "history_years": 3,
        }
    )
    assert out is not None


def test_build_config_card_missing_keys():
    assert _build_config_card({}) is not None


# ---------------------------------------------------------------------------
# _load_datasource_config — DB-backed loading (autouse seeds app_state)
# ---------------------------------------------------------------------------


def test_load_datasource_config_with_seeded_state(db):
    out = _load_datasource_config()
    assert "data_source" in out
    assert "epoch" in out
    assert "history_years" in out


def test_load_datasource_config_db_exception_falls_back(db):
    ds_mod.db["app_state"].get = MagicMock(side_effect=Exception("boom"))
    out = _load_datasource_config()
    assert "data_source" in out


# ---------------------------------------------------------------------------
# index + save_config
# ---------------------------------------------------------------------------


from quantide.web.pages.system.datasource import (  # noqa: E402
    index as ds_index,
    save_config as ds_save_config,
)


@pytest.mark.asyncio
async def test_ds_index():
    with patch.object(
        ds_mod, "_load_datasource_config", return_value={"data_source": "tushare"}
    ), patch.object(ds_mod, "_render_page", return_value="rendered"):
        out = await ds_index(MagicMock())
    assert out == "rendered"


@pytest.mark.asyncio
async def test_ds_save_config_invalid_epoch_renders_error():
    with patch("quantide.web.pages.system._auth.require_admin", return_value=None), patch.object(
        ds_mod, "_load_datasource_config", return_value={}
    ), patch.object(
        ds_mod, "init_wizard"
    ) as mock_iw, patch.object(ds_mod, "_render_page", return_value="rendered") as render:
        mock_iw.save_data_init_config = MagicMock(side_effect=ValueError("invalid date"))
        req = MagicMock()
        req.form = AsyncMock(
            return_value={
                "data_source": "tushare",
                "tushare_token": "",
                "epoch": "garbage",
                "history_years": "3",
            }
        )
        resp = await ds_save_config(req)
    assert resp == "rendered"
    assert "保存失败" in render.call_args.kwargs["error_message"]


def test_datasource_page_has_no_status_or_sync_cards():
    """Coverage moved to /system/market and /system/jobs."""
    for name in (
        "_build_data_status_card",
        "_get_data_status",
        "_build_sync_history_card",
        "_get_sync_history",
        "_build_demo_bundle_card",
        "_build_risk_extension_card",
    ):
        assert not hasattr(ds_mod, name), name
    assert not hasattr(ds_mod, "sync_data")
