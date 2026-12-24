"""数据同步服务的单元测试。"""

from __future__ import annotations

import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

from quantide.service.data_sync import (
    DataSyncService,
    SyncParams,
    _lower_background_priority,
    _month_end_snapshots,
)


def test_month_ranges_split_by_calendar_month():
    """区间按自然月切分。"""
    ranges = DataSyncService._month_ranges(
        datetime.date(2024, 1, 15), datetime.date(2024, 3, 10)
    )
    assert ranges == [
        (datetime.date(2024, 1, 15), datetime.date(2024, 1, 31)),
        (datetime.date(2024, 2, 1), datetime.date(2024, 2, 29)),
        (datetime.date(2024, 3, 1), datetime.date(2024, 3, 10)),
    ]


def test_sync_params_round_trip():
    """同步参数可序列化还原。"""
    params = SyncParams(
        start_date=datetime.date(2015, 1, 1),
        end_date=datetime.date(2026, 10, 19),
        index_codes=["000300.SH", "000905.SH"],
    )
    restored = SyncParams.from_dict(params.to_dict())
    assert restored.start_date == params.start_date
    assert restored.end_date == params.end_date
    assert restored.index_codes == params.index_codes


def test_lower_background_priority_is_best_effort_and_once(monkeypatch):
    import quantide.service.data_sync as module

    nice = Mock(return_value=5)
    monkeypatch.setattr(module, "os", SimpleNamespace(name="posix", nice=nice))
    monkeypatch.setattr(module, "_BACKGROUND_PRIORITY_APPLIED", False)

    assert _lower_background_priority() is True
    assert _lower_background_priority() is True
    nice.assert_called_once_with(5)


def test_lower_background_priority_ignores_permission_error(monkeypatch):
    import quantide.service.data_sync as module

    nice = Mock(side_effect=PermissionError)
    monkeypatch.setattr(module, "os", SimpleNamespace(name="posix", nice=nice))
    monkeypatch.setattr(module, "_BACKGROUND_PRIORITY_APPLIED", False)

    assert _lower_background_priority() is False
    nice.assert_called_once_with(5)


def test_windows_background_priority_does_not_require_nice(monkeypatch):
    import quantide.service.data_sync as module

    monkeypatch.setattr(module, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(module, "_BACKGROUND_PRIORITY_APPLIED", False)
    assert _lower_background_priority() is False
    assert not module._BACKGROUND_PRIORITY_APPLIED


def test_task_lifecycle_is_persisted(db):
    """任务创建、查询与状态更新都落库。"""
    service = DataSyncService()
    params = SyncParams(
        start_date=datetime.date(2024, 1, 1), end_date=datetime.date(2024, 3, 31)
    )
    task = service.create_task(params)
    assert task.task_id

    fetched = service.get_task(task.task_id)
    assert fetched is not None
    assert fetched.status == "pending"
    assert fetched.to_params()["start_date"] == "2024-01-01"

    service._update_task(task.task_id, status="running", progress=50, message="x")
    again = service.get_task(task.task_id)
    assert again.status == "running"
    assert again.progress == 50

    listed = service.list_tasks()
    assert any(t.task_id == task.task_id for t in listed)


def test_run_records_stages_and_completion(db):
    """执行成功后记录已完成阶段。"""
    service = DataSyncService()
    params = SyncParams(
        start_date=datetime.date(2024, 1, 1), end_date=datetime.date(2024, 1, 31)
    )
    task = service.create_task(params)

    with patch.object(DataSyncService, "_run_stage") as mock_stage:
        assert service.run(task.task_id) is True
    assert mock_stage.call_count == 7  # 七个阶段各一次

    done = service.get_task(task.task_id)
    assert done.status == "done"
    assert done.progress == 100
    assert len(done.stage_list()) == 7


def test_daily_ready_precedes_failed_minutes(db, monkeypatch):
    from quantide.service import data_sync
    from quantide.service.data_readiness import data_readiness_monitor

    service = DataSyncService()
    today = datetime.date(2026, 12, 24)
    task = service.create_task(
        SyncParams(start_date=today, end_date=today, stages=["daily_bars", "minute_bars"])
    )
    events = []

    def publish(topic, msg_content):
        if topic == data_sync.DATA_SYNC_COMPLETED_TOPIC:
            events.append(msg_content)

    def run_stage(stage, params, task_id):
        if stage == "minute_bars":
            assert service.get_task(task_id).stage_list() == ["daily_bars"]
            assert len(events) == 1
            raise RuntimeError("minute download failed")

    monkeypatch.setattr(data_sync.msg_hub, "publish", publish)
    monkeypatch.setattr(data_sync, "market_now", lambda: datetime.datetime(2026, 12, 24, 17, 35))
    monkeypatch.setattr(data_readiness_monitor, "is_daily_ready", lambda now: True)
    monkeypatch.setattr(service, "_run_stage", run_stage)
    assert not service.run(task.task_id)
    assert service.get_task(task.task_id).error == "minute download failed"
    assert events == [
        {"task_id": task.task_id, "stage": "daily_bars", "day": today.isoformat(), "completed": True}
    ]
    events.clear()
    monkeypatch.setattr(data_readiness_monitor, "is_daily_ready", lambda now: False)
    data_sync._notify_daily_ready(task.task_id, SyncParams(start_date=today, end_date=today))
    assert not events


def test_run_supports_two_argument_stage_monkeypatches(db):
    """Older tests and embedders patch _run_stage with (stage, params)."""
    service = DataSyncService()
    params = SyncParams(
        start_date=datetime.date(2024, 1, 1), end_date=datetime.date(2024, 1, 31)
    )
    task = service.create_task(params)
    stages: list[str] = []

    def two_arguments(stage, _params):
        stages.append(stage)

    with patch.object(DataSyncService, "_run_stage", side_effect=two_arguments):
        assert service.run(task.task_id) is True
    assert len(stages) == 7


def test_run_marks_failed_on_stage_error(db):
    """阶段异常时任务标记为失败并记录错误。"""
    service = DataSyncService()
    params = SyncParams(
        start_date=datetime.date(2024, 1, 1), end_date=datetime.date(2024, 1, 31)
    )
    task = service.create_task(params)

    with patch.object(
        DataSyncService, "_run_stage", side_effect=RuntimeError("抓取失败")
    ):
        assert service.run(task.task_id) is False

    failed = service.get_task(task.task_id)
    assert failed.status == "failed"
    assert "抓取失败" in failed.error


def test_run_resumes_skipping_completed_stages(db):
    """重跑时跳过已完成阶段（断点续传）。"""
    service = DataSyncService()
    params = SyncParams(
        start_date=datetime.date(2024, 1, 1), end_date=datetime.date(2024, 1, 31)
    )
    task = service.create_task(params)
    service._update_task(task.task_id, stages=["calendar", "stock_list"])

    with patch.object(DataSyncService, "_run_stage") as mock_stage:
        assert service.run(task.task_id) is True
    assert mock_stage.call_count == 5


def test_run_is_exclusive(db):
    """同一时间只允许一个任务执行。"""
    service = DataSyncService()
    params = SyncParams(
        start_date=datetime.date(2024, 1, 1), end_date=datetime.date(2024, 1, 31)
    )
    task = service.create_task(params)

    with patch.object(DataSyncService, "_run_stage", side_effect=RuntimeError("x")):
        service.run(task.task_id)
    # 失败后锁应已释放
    assert service.is_running is False


def test_cancel_stops_between_stages(db):
    """取消请求会让任务在阶段之间停止。"""
    service = DataSyncService()
    params = SyncParams(
        start_date=datetime.date(2024, 1, 1), end_date=datetime.date(2024, 1, 31)
    )
    task = service.create_task(params)

    def _cancel_after_first(*args, **kwargs):
        service._cancel.set()

    with patch.object(DataSyncService, "_run_stage", side_effect=_cancel_after_first):
        assert service.run(task.task_id) is False

    cancelled = service.get_task(task.task_id)
    assert cancelled.status == "cancelled"


def test_month_end_snapshots_uses_calendar(asset_dir):
    """成分快照日来自交易日历的月末。"""
    from quantide.data.models.calendar import calendar

    calendar.load(asset_dir / "baseline_calendar.parquet")
    snapshots = _month_end_snapshots(
        datetime.date(2024, 1, 1), datetime.date(2024, 3, 31)
    )
    assert snapshots
    assert all(isinstance(d, datetime.date) for d in snapshots)
    assert len(snapshots) == 3


def test_sync_calendar_updates_full_range(monkeypatch):
    """日历同步必须走完整 update，不能按本次起始日截断历史。"""
    from quantide.data.models.calendar import calendar

    calls: list[bool] = []
    monkeypatch.setattr(calendar, "update", lambda: calls.append(True))
    DataSyncService()._sync_calendar(
        SyncParams(
            start_date=datetime.date(2026, 10, 20),
            end_date=datetime.date(2026, 10, 23),
        )
    )
    assert calls == [True]


def test_daily_event_awaits_all_planned_inputs_and_recovers_friday(db, monkeypatch):
    from quantide.service import data_sync, daily_selection
    from quantide.service.data_readiness import data_readiness_monitor

    friday = datetime.date(2024, 1, 5)
    monday = datetime.datetime(2024, 1, 8, 2)
    service = DataSyncService()
    events = []
    stages = ["daily_bars", "daily_basic", "index_bars", "index_weight", "minute_bars"]
    task = service.create_task(SyncParams(friday, friday, stages=stages))
    monkeypatch.setattr(data_sync, "market_now", lambda: monday)
    monkeypatch.setattr(daily_selection, "overnight_day", lambda _: friday)
    monkeypatch.setattr(daily_selection, "close_moment",
                        lambda day: datetime.datetime.combine(day, datetime.time(15)))
    monkeypatch.setattr(data_readiness_monitor, "is_daily_ready", lambda tm: tm.date() == friday)

    def publish(topic, msg_content):
        if topic == data_sync.DATA_SYNC_COMPLETED_TOPIC:
            events.append(msg_content)

    def run(stage, params, task_id):
        assert service.daily_pending(friday) == (stage != "minute_bars")
        assert len(events) == int(stage == "minute_bars")
        if stage == "minute_bars":
            raise RuntimeError("unavailable")

    monkeypatch.setattr(data_sync.msg_hub, "publish", publish)
    monkeypatch.setattr(service, "_run_stage", run)
    assert not service.run(task.task_id)
    assert service.get_task(task.task_id).stage_list() == stages[:-1]
    assert len(events) == 1 and events[0]["day"] == "2024-01-05"
