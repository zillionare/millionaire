"""Data-level init-wizard E2E tests backed by the local Tushare stub."""

from __future__ import annotations

import json
import time
from pathlib import Path

import polars as pl
import pytest

from quantide.service.init_wizard import init_wizard
from tests.e2e.support.init_wizard_session import init_wizard_e2e_session
from tests.e2e.support.initialization_sources import complete_initialization_sources


ASSETS_ROOT = Path(__file__).resolve().parents[2] / "assets"


def _next_step(client, step: int, current_step: int, **form_data):
    payload = {"_current_step": str(current_step), "nav": "next"}
    payload.update(form_data)
    return client.post(f"/init-wizard/step/{step}", data=payload)


def _parse_sync_progress_payload(response_text: str) -> dict:
    lines = [line for line in response_text.splitlines() if line.startswith("data: ")]
    assert lines, response_text
    return json.loads(lines[-1][6:])


def _advance_to_data_setup(client, market_home, *, minute30_mode: str | None = "none") -> None:
    response = client.get("/init-wizard/", follow_redirects=False)
    assert response.status_code == 200

    response = _next_step(client, 2, 1)
    assert response.status_code == 200

    response = _next_step(
        client,
        3,
        2,
        app_home=str(market_home),
        app_port="9130",
        app_prefix="/quantide",
        localhost_only="true",
    )
    assert response.status_code == 200

    response = _next_step(
        client,
        4,
        3,
        admin_password="StrongPass!123",
        admin_password_confirm="StrongPass!123",
    )
    assert response.status_code == 200

    response = _next_step(client, 5, 4)
    assert response.status_code == 200

    step6_payload = {
        "epoch": "2024-01-01",
        "data_source": "tushare",
        "tushare_token": "stub-token",
        "history_years": "3",
    }
    if minute30_mode is not None:
        step6_payload["minute30_mode"] = minute30_mode
    response = _next_step(client, 6, 5, **step6_payload)
    assert response.status_code == 200
    assert "配置实时行情数据源" in response.text
    response = _next_step(client, 7, 6)
    assert "开始下载历史数据" in response.text


def _wait_for_sync_completion(client) -> dict:
    deadline = time.monotonic() + 10
    payload = {}
    while time.monotonic() < deadline:
        response = client.get("/init-wizard/sync-progress?force=true")
        assert response.status_code == 200
        payload = _parse_sync_progress_payload(response.text)
        if payload.get("completed") or payload.get("error"):
            return payload
    raise AssertionError(f"sync did not complete in time: {payload}")


@pytest.mark.e2e
@pytest.mark.release_gate
def test_init_wizard_download_uses_fixture_backed_tushare_data() -> None:
    """Core daily initialization path with minute30_mode='none' leaves minute store empty."""
    with init_wizard_e2e_session() as session, complete_initialization_sources() as sources:
        _advance_to_data_setup(session.client, session.market_home, minute30_mode="none")

        response = session.client.post(
            "/init-wizard/download",
            data={
                "epoch": "2024-01-01",
                "data_source": "tushare",
                "tushare_token": "stub-token",
                "history_years": "3",
                "minute30_mode": "none",
            },
        )
        assert response.status_code == 200
        assert "sync-progress-bar" in response.text

        payload = _wait_for_sync_completion(session.client)
        assert payload["completed"] is True
        assert payload["error"] is None
        assert payload["stage"] == "初始化数据下载完成"

        state = init_wizard.get_state(force_refresh=True)
        assert state.init_completed is True
        assert state.tushare_token == "stub-token"
        assert state.history_years == 3
        assert state.minute30_mode == "none"

        calendar_path = session.market_home / "data" / "calendar.parquet"
        stock_list_path = session.market_home / "data" / "stock_list.parquet"
        daily_path = session.market_home / "data" / "bars" / "daily"
        assert calendar_path.exists()
        assert stock_list_path.exists()
        assert any(daily_path.rglob("*.parquet"))

        calendar_df = pl.read_parquet(calendar_path)
        stock_df = pl.read_parquet(stock_list_path)
        actual_bars = pl.scan_parquet(str(daily_path / "**" / "*.parquet")).collect().sort(
            ["date", "asset"]
        )
        expected_bars = pl.read_parquet(ASSETS_ROOT / "2024_bars_ext_cols.parquet").sort(
            ["date", "asset"]
        )

        assert calendar_df.height > 200
        assert stock_df.height == 1
        assert "000001.SZ" in stock_df["asset"].to_list()

        expected_slice = expected_bars.filter(
            (pl.col("asset") == "000001.SZ")
            & (pl.col("date") >= pl.datetime(2024, 1, 2))
            & (pl.col("date") <= pl.datetime(2024, 5, 31))
        ).select(actual_bars.columns)
        actual_slice = actual_bars.filter(
            (pl.col("asset") == "000001.SZ")
            & (pl.col("date") >= pl.datetime(2024, 1, 2))
            & (pl.col("date") <= pl.datetime(2024, 5, 31))
        )

        assert actual_slice.height == 98
        assert actual_slice.equals(expected_slice)
        from quantide.data import get_index_bars_store, get_index_weight_store, get_minute_bars_store
        from quantide.data.models.daily_basic import daily_basic
        from quantide.data.models.sync_task import SYNC_STAGES
        from quantide.service.data_sync import data_sync_service
        from quantide.web.pages import wizard_state

        task = data_sync_service.get_task(wizard_state._sync_status["current_task"])
        assert task.status == "done"
        assert task.stage_list() == list(SYNC_STAGES)
        assert not daily_basic.data.is_empty()
        assert not get_index_bars_store().get(eager_mode=True).is_empty()
        assert get_index_weight_store().end is not None
        minute_frame = get_minute_bars_store().get(eager_mode=True)
        assert minute_frame.is_empty()
        assert sources[1].closed is False


@pytest.mark.e2e
@pytest.mark.release_gate
def test_init_wizard_default_example_pool_downloads_only_30_assets_in_separate_task() -> None:
    """Default example_pool downloads only the 30-asset 1-year window in its own task."""
    import datetime as dt
    from unittest.mock import patch

    from quantide.data import get_minute_bars_store
    from quantide.data.datasets.example_pool import EXAMPLE_POOL_30M
    from quantide.service.data_sync import data_sync_service
    from quantide.web.pages import wizard_state
    from tests.e2e.support.initialization_sources import FixtureMinuteFetcher
    from tests.e2e.support.tushare_stub import TushareStubConfig, patched_tushare_fetcher

    extra_asset = "688981.SH"
    assert extra_asset not in EXAMPLE_POOL_30M
    recorded_params = []
    original_create_task = data_sync_service.create_task

    def _recording_create_task(params):
        recorded_params.append(params)
        return original_create_task(params)

    with (
        init_wizard_e2e_session() as session,
        patched_tushare_fetcher(TushareStubConfig(assets=(*EXAMPLE_POOL_30M, extra_asset))) as src,
        patch(
            "quantide.data.fetchers.baostock_minute.BaostockMinuteFetcher",
            return_value=FixtureMinuteFetcher(src._bars),
        ),
        patch.object(data_sync_service, "create_task", side_effect=_recording_create_task),
    ):
        _advance_to_data_setup(session.client, session.market_home, minute30_mode=None)

        response = session.client.post(
            "/init-wizard/download",
            data={
                "epoch": "2024-01-01",
                "data_source": "tushare",
                "tushare_token": "stub-token",
                "history_years": "3",
            },
        )
        assert response.status_code == 200
        payload = _parse_sync_progress_payload(
            _wait_for_sync_completion(session.client)
            and session.client.get("/init-wizard/sync-progress?force=true").text
        )
        assert payload["completed"] is True
        assert payload["error"] is None

        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if (
                len(recorded_params) >= 3
                and not wizard_state._sync_status.get("is_running")
            ):
                break
            time.sleep(0.05)

        state = init_wizard.get_state(force_refresh=True)
        assert state.minute30_mode == "example_pool"
        assert len(recorded_params) >= 3

        core_params, minute_params, follow_up_params = recorded_params[:3]
        assert core_params.include_minute is False
        assert core_params.start_date == dt.date(2024, 1, 1)

        assert minute_params.include_minute is True
        assert minute_params.minute_assets == list(EXAMPLE_POOL_30M)
        assert len(minute_params.minute_assets) == 30
        assert minute_params.start_date == dt.date(2024, 1, 1)
        assert minute_params.end_date == dt.date(2024, 12, 31)

        assert follow_up_params.include_minute is True
        assert follow_up_params.minute_assets == []
        assert follow_up_params.origin == "minute30_one_off"
        assert wizard_state._sync_status.get("minute30_error") is None

        minute_frame = get_minute_bars_store().get(eager_mode=True)
        downloaded_assets = set(minute_frame["asset"].unique().to_list())
        assert set(EXAMPLE_POOL_30M) <= downloaded_assets
