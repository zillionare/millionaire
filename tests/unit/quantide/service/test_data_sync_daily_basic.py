"""daily_basic stage keeps partial progress and reports a single summary."""

from __future__ import annotations

import datetime

import pytest

import quantide.data.models.daily_basic as daily_basic_module
import quantide.service.data_sync as data_sync_module
from quantide.data.fetchers.budget import DataSourceErrorKind, SourceSyncError
from quantide.service.data_sync import DataSyncService, SyncParams


class _EmptyFrame:
    def is_empty(self) -> bool:
        return True


class _Column:
    def __init__(self, dates: list[datetime.date]) -> None:
        self._dates = dates

    def to_list(self) -> list[datetime.date]:
        return self._dates


class _Data:
    def __init__(self, dates: list[datetime.date]) -> None:
        self._dates = dates

    def is_empty(self) -> bool:
        return not self._dates

    def __getitem__(self, _key: str) -> _Column:
        return _Column(self._dates)


class _PartialStore:
    """Persist one success per month, then fail; a later run must retry the rest."""

    def __init__(self, error: BaseException) -> None:
        self.data = _Data([])
        self.updates: list[list[datetime.date]] = []
        self._error = error
        self._persisted = False

    def load(self) -> _PartialStore:
        return self

    def update(self, *, dates: list[datetime.date]) -> None:
        self.updates.append(list(dates))
        if not self._persisted:
            self._persisted = True
            self.data = _Data([dates[0]])
        raise self._error


class _Store:
    """Minimal store stub recording update attempts."""

    def __init__(self, error: str | BaseException) -> None:
        self.data = _EmptyFrame()
        self.updates: list[list[datetime.date]] = []
        self._error = error

    def load(self) -> _Store:
        return self

    def update(self, *, dates: list[datetime.date]) -> None:
        self.updates.append(list(dates))
        if isinstance(self._error, BaseException):
            raise self._error
        raise RuntimeError(self._error)


class _DailyBasicSupportedFetcher:
    def supports_dataset(self, dataset: str) -> bool:
        return dataset == "daily_basic"


@pytest.fixture
def patched_stage(monkeypatch):
    monkeypatch.setattr("quantide.config.settings.get_data_source", lambda: "tushare")
    monkeypatch.setattr("quantide.config.settings.get_tushare_token", lambda: "tok-test")
    monkeypatch.setattr(
        "quantide.data.fetchers.registry.get_data_fetcher",
        lambda name=None: _DailyBasicSupportedFetcher(),
    )
    monkeypatch.setattr(
        data_sync_module,
        "trading_sessions",
        lambda _calendar, start, end: [start, end],
    )

    def _install(error: str | BaseException) -> _Store:
        store = _Store(error)
        monkeypatch.setattr(daily_basic_module, "daily_basic", store)
        return store

    return _install


def _params() -> SyncParams:
    return SyncParams(
        start_date=datetime.date(2026, 1, 1),
        end_date=datetime.date(2026, 2, 28),
    )


def test_stage_continues_after_rate_limit_and_summarizes(db, patched_stage) -> None:
    store = patched_stage("daily_basic 未完成：请求受限 2 天。已保存成功部分，重新同步会继续补齐。")
    service = DataSyncService()
    task = service.create_task(_params())

    with pytest.raises(RuntimeError) as excinfo:
        service._sync_daily_basic(_params(), task.task_id)

    assert len(store.updates) == 2
    assert "另有 1 个月份未完成" in str(excinfo.value)

    refreshed = service.get_task(task.task_id)
    assert refreshed is not None
    assert 42 < refreshed.progress <= 57
    assert "daily_basic（2/2）" in refreshed.message


def test_stage_stops_on_permission_errors(db, patched_stage) -> None:
    store = patched_stage("抱歉，您没有访问该接口的权限")
    service = DataSyncService()
    task = service.create_task(_params())

    with pytest.raises(RuntimeError, match="权限"):
        service._sync_daily_basic(_params(), task.task_id)

    assert len(store.updates) == 1


def test_stage_uses_structured_kind_without_parsing_translated_text(db, patched_stage) -> None:
    failure = SourceSyncError(
        "daily_basic 未完成：权限不足 1 天",
        kind=DataSourceErrorKind.PERMISSION_DENIED,
    )
    store = patched_stage(failure)
    service = DataSyncService()
    task = service.create_task(_params())

    with pytest.raises(SourceSyncError) as excinfo:
        service._sync_daily_basic(_params(), task.task_id)

    assert excinfo.value.kind is DataSourceErrorKind.PERMISSION_DENIED
    assert len(store.updates) == 1


def test_only_persisted_dates_are_skipped_on_the_next_run(db, monkeypatch) -> None:
    monkeypatch.setattr("quantide.config.settings.get_data_source", lambda: "tushare")
    monkeypatch.setattr("quantide.config.settings.get_tushare_token", lambda: "tok-test")
    monkeypatch.setattr(
        "quantide.data.fetchers.registry.get_data_fetcher",
        lambda name=None: _DailyBasicSupportedFetcher(),
    )
    monkeypatch.setattr(
        data_sync_module,
        "trading_sessions",
        lambda _calendar, start, end: [start, end],
    )
    failure = SourceSyncError(
        "daily_basic 未完成：请求受限",
        kind=DataSourceErrorKind.RATE_LIMITED,
    )
    store = _PartialStore(failure)
    monkeypatch.setattr(daily_basic_module, "daily_basic", store)
    service = DataSyncService()

    with pytest.raises(SourceSyncError):
        service._sync_daily_basic(_params())
    with pytest.raises(SourceSyncError):
        service._sync_daily_basic(_params())

    first_day = datetime.date(2026, 1, 1)
    failed_day = datetime.date(2026, 1, 31)
    assert store.updates[0] == [first_day, failed_day]
    assert store.updates[2] == [failed_day]


def test_stage_continues_on_structured_rate_limit(db, patched_stage) -> None:
    failure = SourceSyncError(
        "daily_basic 未完成：请求受限 1 天",
        kind=DataSourceErrorKind.RATE_LIMITED,
    )
    store = patched_stage(failure)
    service = DataSyncService()
    task = service.create_task(_params())

    with pytest.raises(SourceSyncError) as excinfo:
        service._sync_daily_basic(_params(), task.task_id)

    assert excinfo.value.kind is DataSourceErrorKind.RATE_LIMITED
    assert len(store.updates) == 2
