"""Jobs page refresh: renamed tasks, plain-language tooltips and one-off minute completion."""

from __future__ import annotations

import datetime

import pytest
from bs4 import BeautifulSoup
from fasthtml.common import to_xml

from quantide.web.pages import wizard_state
from quantide.web.pages.system import jobs as jobs_mod

NEW_NAMES = ("行情数据维护", "资产快照", "股票列表同步", "交易日历同步")
OLD_NAMES = ("每日数据维护", "日终快照")


@pytest.fixture
def status():
    previous = dict(wizard_state._sync_status)
    yield wizard_state._sync_status
    wizard_state._sync_status.clear()
    wizard_state._sync_status.update(previous)


@pytest.fixture
def oneoff_task(db):
    """Create a persisted jobs-page one-off minute30 task and remove it afterwards."""
    from quantide.service.data_sync import DataSyncService, SyncParams

    service = DataSyncService()
    created: list[str] = []

    def _create(origin: str = jobs_mod.MINUTE30_ORIGIN, status: str = "done"):
        params = SyncParams(
            datetime.date(2025, 12, 17),
            datetime.date(2026, 12, 17),
            stages=["minute_bars"],
            origin=origin,
        )
        task = service.create_task(params)
        created.append(task.task_id)
        service._update_task(
            task.task_id,
            status=status,
            finished_at=datetime.datetime(2026, 12, 17, 18, 30) if status == "done" else None,
        )
        return task.task_id

    yield service, _create
    for task_id in created:
        db.execute("DELETE FROM data_sync_tasks WHERE task_id = ?", [task_id])


def test_renamed_jobs_use_new_names_and_old_names_absent(db):
    html = to_xml(
        jobs_mod._build_jobs_table([jobs_mod._get_job_status(j) for j in jobs_mod.PREDEFINED_JOBS])
    )
    for name in NEW_NAMES:
        assert name in html
    for old in OLD_NAMES:
        assert old not in html
    assert jobs_mod.PREDEFINED_JOBS["daily_bars_sync"]["name"] == "行情数据维护"
    assert jobs_mod.PREDEFINED_JOBS["daily_snapshot"]["name"] == "资产快照"


def test_job_names_have_hover_tooltips_and_keep_description_column(db, status):
    status["minute30_running"] = False
    table = jobs_mod._build_jobs_table(
        [
            jobs_mod._get_job_status(j)
            for j in jobs_mod.PREDEFINED_JOBS
            if j not in jobs_mod.HIDDEN_JOB_IDS
        ]
    )
    soup = BeautifulSoup(to_xml(table), "html.parser")
    titles = {
        span.get_text(strip=True): span.get("title")
        for row in soup.select("tr[data-job-id]")
        for span in row.select("span[title]")
    }
    for name in (*NEW_NAMES, "沪深 30 分钟线"):
        title = titles.get(name)
        assert title, f"missing tooltip for {name}"
        for forbidden in ("cron", "job", "hub"):
            assert forbidden not in title.lower()
    assert "17:35" in titles["行情数据维护"]
    assert "15:05" in titles["资产快照"]
    assert "16:00" in titles["股票列表同步"]
    assert "每周一 09:00" in titles["交易日历同步"]
    assert "行情数据维护" in titles["沪深 30 分钟线"]
    minute_row = soup.select_one("#minute30-sync")
    assert "初始化完成后自动在后台补齐全部沪深股票最近一年的数据" in minute_row.get_text()


def test_market_snapshot_is_not_listed_or_linked(db, status):
    status["minute30_running"] = False
    html = to_xml(
        jobs_mod._build_jobs_table([jobs_mod._get_job_status(j) for j in jobs_mod.PREDEFINED_JOBS])
    )
    assert "market_snapshot" not in html
    assert "行情快照" not in html
    # Still registered for the scheduler and maintenance path.
    assert "market_snapshot" in jobs_mod.PREDEFINED_JOBS
    assert "market_snapshot" in jobs_mod.JOB_FUNCTIONS


def test_market_snapshot_history_is_hidden(db):
    jobs_mod._save_job_history("market_snapshot", "行情快照", "error", "旧记录", 10)
    try:
        assert jobs_mod._get_job_history("market_snapshot") == []
        assert all(r.job_id != "market_snapshot" for r in jobs_mod._get_all_job_history(50))
    finally:
        db.execute("DELETE FROM job_history WHERE job_id = ?", ["market_snapshot"])


def test_legacy_history_names_map_to_new_display_names_without_db_write(db):
    executed_at = datetime.datetime(2026, 12, 1, 17, 35).isoformat()
    for job_id, old_name, new_name in (
        ("daily_bars_sync", "每日数据维护", "行情数据维护"),
        ("daily_snapshot", "日终快照", "资产快照"),
    ):
        record = jobs_mod.JobHistoryRecord(
            job_id=job_id,
            job_name=old_name,
            executed_at=executed_at,
            status="success",
            message="ok",
        )
        db["job_history"].insert(record.to_dict())
        try:
            latest = jobs_mod._get_job_history(job_id, limit=1)[0]
            assert latest.job_name == new_name
            stored = list(db["job_history"].rows_where("id = ?", [record.id]))[0]["job_name"]
            assert stored == old_name
        finally:
            db.execute("DELETE FROM job_history WHERE id = ?", [record.id])


def test_legacy_history_name_maps_unknown_job_id_by_old_name(db):
    record = jobs_mod.JobHistoryRecord(
        job_id="renamed-legacy-id",
        job_name="每日数据维护",
        executed_at=datetime.datetime(2026, 12, 1, 17, 35).isoformat(),
    )
    db["job_history"].insert(record.to_dict())
    try:
        assert jobs_mod._get_job_history("renamed-legacy-id", limit=1)[0].job_name == "行情数据维护"
    finally:
        db.execute("DELETE FROM job_history WHERE id = ?", [record.id])


def test_minute30_button_hidden_after_persisted_completion(oneoff_task, status):
    _service, create = oneoff_task
    create()
    # Simulate a service restart: no in-memory wizard status survives.
    status.update(minute30_running=False, minute30_done=False, minute30_mode="")
    row = BeautifulSoup(to_xml(jobs_mod._minute_row()), "html.parser")
    form = row.find("form", action="/system/jobs/run/minute30")
    assert form is None
    assert "立即同步" not in row.get_text()
    assert "已完成（2026-12-17 18:30）" in row.get_text()


def test_minute30_running_state_renders_disabled_running_button(oneoff_task, status):
    _service, create = oneoff_task
    create(status="running")
    status.update(minute30_running=True)
    row = BeautifulSoup(to_xml(jobs_mod._minute_row()), "html.parser")
    assert row.find("form", action="/system/jobs/run/minute30") is None
    assert "立即同步" not in row.get_text()
    assert "已完成" not in row.get_text()
    button = row.find("button")
    assert button is not None
    assert button.get_text(strip=True) == "同步中"
    assert button.has_attr("disabled")
    assert button["data-status"] == "running"
    assert button["aria-label"] == "同步中：沪深 30 分钟线"


def test_job_lock_held_renders_disabled_running_button(status):
    lock = jobs_mod._JOB_LOCKS["calendar_sync"]
    status["minute30_running"] = False
    assert lock.acquire(blocking=False)
    try:
        soup = BeautifulSoup(
            to_xml(jobs_mod._sync_button("calendar_sync", "交易日历同步")), "html.parser"
        )
    finally:
        lock.release()
    assert soup.find("form") is None
    assert "立即同步" not in soup.get_text()
    button = soup.find("button")
    assert button is not None
    assert button.get_text(strip=True) == "同步中"
    assert button.has_attr("disabled")
    assert button["data-status"] == "running"

    unlocked = BeautifulSoup(
        to_xml(jobs_mod._sync_button("calendar_sync", "交易日历同步")), "html.parser"
    )
    form = unlocked.find("form", action="/system/jobs/run/calendar_sync")
    assert form is not None
    assert form.find("button", attrs={"type": "submit"}).get_text(strip=True) == "立即同步"
    assert "onsubmit" in form.attrs


def test_minute30_failed_or_other_origin_task_keeps_action(oneoff_task, status):
    _service, create = oneoff_task
    status.update(minute30_running=False)
    create(status="failed")
    assert "已完成" not in to_xml(jobs_mod._minute_row())
    create(origin="wizard_background")
    assert "已完成" not in to_xml(jobs_mod._minute_row())


def test_scheduled_minute_download_has_live_progress(oneoff_task, status):
    service, create = oneoff_task
    status.update(minute30_running=False)
    task_id = create(origin="minute30_maintenance", status="running")
    service._update_task(task_id, progress=30, message="分钟回补 300/1000")
    panel = BeautifulSoup(to_xml(jobs_mod._build_detail_panel("minute30")), "html.parser")
    assert panel.find(attrs={"hx-get": "/system/jobs/detail/minute30"})["hx-trigger"] == "every 2s"
    assert "300/1000" in panel.get_text() and "运行中" in panel.get_text()
    assert "立即同步" not in panel.get_text()
    assert "立即同步" not in to_xml(jobs_mod._minute_row())
    service._update_task(task_id, status="done")
    assert "已完成" not in to_xml(jobs_mod._minute_row())


def test_minute_connection_failure_is_visible_without_raw_vendor_error(oneoff_task):
    service, create = oneoff_task
    task = create(origin="minute30_maintenance", status="failed")
    service._update_task(task, error="BaoStock 登录失败: 网络接收错误。 token=private")
    html = to_xml(jobs_mod._build_detail_panel("minute30"))
    assert "BaoStock 网络连接失败" in html and "自动重试" in html
    assert "private" not in html
