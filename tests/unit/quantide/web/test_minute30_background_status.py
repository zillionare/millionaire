"""AC-6007: the visible all_shsz background status must not lie about completion."""

from __future__ import annotations

import datetime

import pytest

from quantide.web.pages import wizard_state

NOW = datetime.datetime(2026, 1, 5, 12, 0)


@pytest.fixture()
def status():
    previous = dict(wizard_state._sync_status)
    wizard_state._sync_status.clear()
    wizard_state._sync_status.update(previous)
    yield wizard_state._sync_status
    wizard_state._sync_status.clear()
    wizard_state._sync_status.update(previous)


def test_background_status_reports_running_without_claiming_done(status):
    from quantide.web.pages.wizard_sync import minute30_status_payload

    status.update(
        minute30_mode="all_shsz",
        minute30_running=True,
        minute30_done=False,
        minute30_progress=12,
        minute30_message="全部沪深标的 30 分钟线正在后台下载",
        minute30_error=None,
    )

    payload = minute30_status_payload()

    assert payload["mode"] == "all_shsz"
    assert payload["running"] is True
    assert payload["done"] is False
    assert payload["progress"] == 12
    assert "正在后台下载" in payload["message"]
    assert payload["usage"] == ""


def test_background_status_never_reports_done_while_still_running(status):
    from quantide.web.pages.wizard_sync import minute30_status_payload

    status.update(minute30_mode="all_shsz", minute30_running=True, minute30_done=False)

    payload = minute30_status_payload()

    assert payload["done"] is False
    assert payload["completed"] is False


def test_background_status_reports_done_only_after_it_finishes(status):
    from quantide.web.pages.wizard_sync import minute30_status_payload

    status.update(minute30_mode="all_shsz", minute30_running=False, minute30_done=True)

    payload = minute30_status_payload()

    assert payload["done"] is True
    assert payload["completed"] is True


def test_background_status_carries_throttle_diagnostic_only_when_throttled(monkeypatch, status):
    from quantide.service.baostock_usage import BaostockUsage
    from quantide.web.pages.wizard_sync import minute30_status_payload

    status.update(minute30_mode="all_shsz", minute30_running=True)

    monkeypatch.setattr(
        "quantide.service.baostock_usage.read_local_usage",
        lambda: BaostockUsage(state="ok", used_today=12, day="2026-01-05", blocked_until=""),
    )
    assert minute30_status_payload()["usage"] == ""

    monkeypatch.setattr(
        "quantide.service.baostock_usage.read_local_usage",
        lambda: BaostockUsage(
            state="ok",
            used_today=12,
            day="2026-01-05",
            blocked_until="2026-01-05T15:00:00",
        ),
    )
    usage = minute30_status_payload()["usage"]

    assert "限流保护" in usage
    assert "2026-01-05T15:00:00" in usage
    assert "/" not in usage
    assert "\\" not in usage


def test_no_background_status_for_none_mode(status):
    from quantide.web.pages.wizard_sync import minute30_status_payload

    status.update(minute30_mode="none")

    payload = minute30_status_payload()

    assert payload["mode"] == "none"
    assert payload["running"] is False
    assert payload["done"] is False


def test_sse_payload_exposes_the_background_status(monkeypatch, status):
    import asyncio
    import json

    from quantide.web.pages import init_wizard

    status.update(
        progress=100,
        stage="初始化数据下载完成",
        message="初始化数据下载完成",
        completed=True,
        error=None,
        minute30_mode="all_shsz",
        minute30_running=True,
        minute30_done=False,
        minute30_message="全部沪深标的 30 分钟线正在后台下载",
    )

    async def _first_event():
        response = await init_wizard.sync_progress(None)
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
            if len(chunks) >= 1:
                break
        return chunks[0]

    raw = asyncio.run(_first_event())
    data = json.loads(raw.split("data: ", 1)[1].strip())

    assert data["completed"] is True
    assert data["minute30"]["running"] is True
    assert data["minute30"]["done"] is False
    assert data["minute30"]["usage"] == ""


def test_completion_page_hides_usage_when_normal_and_shows_when_throttled(monkeypatch, status):
    from quantide.service.baostock_usage import BaostockUsage
    from quantide.web.pages import wizard_step_views

    status.update(minute30_mode="all_shsz", minute30_running=True, minute30_done=False)

    monkeypatch.setattr(
        "quantide.service.baostock_usage.read_local_usage",
        lambda: BaostockUsage(state="ok", used_today=5, day="2026-01-05", blocked_until=""),
    )
    normal_html = str(
        wizard_step_views.Step6_Complete({"init_completed": True, "minute30_mode": "all_shsz"})
    )
    assert "30 分钟线" in normal_html
    assert "后台" in normal_html
    assert "本地观测" not in normal_html
    assert "限流保护" not in normal_html

    monkeypatch.setattr(
        "quantide.service.baostock_usage.read_local_usage",
        lambda: BaostockUsage(
            state="ok",
            used_today=5,
            day="2026-01-05",
            blocked_until="2026-01-05T16:00:00",
        ),
    )
    throttled_html = str(
        wizard_step_views.Step6_Complete({"init_completed": True, "minute30_mode": "all_shsz"})
    )
    assert "BaoStock 限流诊断" in throttled_html
    assert "2026-01-05T16:00:00" in throttled_html


def test_stream_keeps_running_while_the_background_job_is_active(status):
    from quantide.web.pages.wizard_sync import sync_should_finish

    status.update(completed=True, error=None, minute30_running=True, minute30_done=False)

    assert sync_should_finish() is False


def test_stream_finishes_once_the_background_job_stops(status):
    from quantide.web.pages.wizard_sync import sync_should_finish

    status.update(completed=True, error=None, minute30_running=False, minute30_done=True)
    assert sync_should_finish() is True

    status.update(completed=False, error="boom", minute30_running=False, minute30_done=False)
    assert sync_should_finish() is True

    status.update(completed=False, error=None, minute30_running=True)
    assert sync_should_finish() is False


def test_progress_dialog_exposes_the_usage_and_background_slots(monkeypatch, status):
    from quantide.service.baostock_usage import BaostockUsage
    from quantide.web.pages.wizard_layout import SyncProgressDialog

    status.update(minute30_mode="all_shsz", minute30_running=True)
    monkeypatch.setattr(
        "quantide.service.baostock_usage.read_local_usage",
        lambda: BaostockUsage(state="ok", used_today=1, day="2026-01-05", blocked_until=""),
    )

    html = SyncProgressDialog().__html__()

    assert 'id="sync-minute30"' in html
    assert 'id="sync-usage"' in html
    assert 'id="sync-enter-button"' in html
    assert "本地观测" not in html
    assert "限流保护" not in html

    monkeypatch.setattr(
        "quantide.service.baostock_usage.read_local_usage",
        lambda: BaostockUsage(
            state="ok",
            used_today=1,
            day="2026-01-05",
            blocked_until="2026-01-05T17:00:00",
        ),
    )
    throttled_html = SyncProgressDialog().__html__()
    assert "限流保护" in throttled_html
    assert "2026-01-05T17:00:00" in throttled_html


def test_progress_script_defers_redirect_and_shows_background_usage() -> None:
    from pathlib import Path

    script = (
        Path(__file__).resolve().parents[4]
        / "quantide"
        / "web"
        / "static"
        / "init-wizard-progress.js"
    ).read_text(encoding="utf-8")

    assert "data.minute30" in script
    assert "sync-usage" in script
    assert "sync-minute30" in script
    assert "sync-enter-button" in script
    assert "主初始化完成不代表" in script


def test_datasource_card_reports_the_running_background_job(monkeypatch, status):
    from quantide.service.baostock_usage import BaostockUsage
    from quantide.web.pages.system import datasource

    status.update(minute30_mode="all_shsz", minute30_running=True, minute30_done=False)
    monkeypatch.setattr(
        "quantide.service.baostock_usage.read_local_usage",
        lambda: BaostockUsage(state="ok", used_today=3, day="2026-01-05", blocked_until=""),
    )

    card = datasource._build_config_card(
        {"data_source": "baostock", "tushare_token": "", "epoch": "2005-01-01"}
    ).__html__()

    assert "30 分钟线" in card
    assert "正在后台下载" in card
    assert "本地观测" not in card
    assert "限流保护" not in card
