"""Durable records for historical data gaps that cannot be filled automatically."""

from __future__ import annotations

import datetime
import json
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from loguru import logger

from quantide.config.paths import ensure_app_config_dir
from quantide.core.atomic_files import write_json

ADJUSTMENT_GAP_DATASET = "daily_bars"
ADJUSTMENT_GAP_REASON = "missing_adj_factor"
ADJUSTMENT_GAP_EVENT_TARGET = "data:gap:daily_bars:missing_adj_factor"
RETRY_DATA_GAP_HREF = "/system/jobs/retry-data-gap"

_STORE_LOCKS_GUARD = threading.Lock()
_STORE_LOCKS: dict[Path, threading.RLock] = {}


def _store_lock(path: Path) -> threading.RLock:
    """Return one shared re-entrant lock per resolved gap-store file path."""
    key = path.resolve()
    with _STORE_LOCKS_GUARD:
        lock = _STORE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _STORE_LOCKS[key] = lock
        return lock


def _normalize_day(value: Any) -> datetime.date:
    if hasattr(value, "date"):
        value = value.date()
    if isinstance(value, datetime.date):
        return value
    return datetime.date.fromisoformat(str(value))


def _is_adjustment_gap(record: DataGapRecord) -> bool:
    return record.dataset == ADJUSTMENT_GAP_DATASET and record.reason_code == ADJUSTMENT_GAP_REASON


def _matches_active_adjustment_gap(record: DataGapRecord) -> bool:
    return (
        record.resolved_at is None
        and _is_adjustment_gap(record)
        and bool(record.asset)
        and record.start == record.end
    )


def _upsert_gap_records(
    records: list[DataGapRecord],
    incoming: list[DataGapRecord],
    now: datetime.datetime,
) -> list[DataGapRecord]:
    index_by_key: dict[tuple[str, datetime.date, datetime.date, str], int] = {}
    for index, existing in enumerate(records):
        index_by_key.setdefault(
            (existing.dataset, existing.start, existing.end, existing.asset),
            index,
        )
    saved: list[DataGapRecord] = []
    for item in incoming:
        key = (item.dataset, item.start, item.end, item.asset)
        existing_index = index_by_key.get(key)
        if existing_index is not None:
            existing = records[existing_index]
            updated = replace(
                existing,
                reason_code=item.reason_code,
                source=item.source,
                retryable=item.retryable,
                attempts=existing.attempts + 1,
                last_attempt=now,
                resolved_at=None,
                retry_after=item.retry_after,
            )
            records[existing_index] = updated
            saved.append(updated)
        else:
            stored = replace(
                item,
                attempts=max(1, item.attempts),
                first_seen=item.first_seen or now,
                last_attempt=item.last_attempt or now,
            )
            index_by_key[key] = len(records)
            records.append(stored)
            saved.append(stored)
    return saved


def _reconcile_adjustment_records(
    records: list[DataGapRecord],
    dates: set[datetime.date],
    invalid_pairs: set[tuple[datetime.date, str]],
    repaired_pairs: set[tuple[datetime.date, str]],
    now: datetime.datetime,
) -> bool:
    changed = False
    for index, existing in enumerate(records):
        if not _matches_active_adjustment_gap(existing):
            continue
        pair = (existing.start, existing.asset)
        if pair in invalid_pairs:
            continue
        if pair in repaired_pairs:
            records[index] = replace(existing, resolved_at=now)
            changed = True
        elif existing.start in dates and not existing.is_cooling(now):
            records[index] = replace(
                existing,
                attempts=existing.attempts + 1,
                last_attempt=now,
            )
            changed = True
    return changed


@dataclass(frozen=True)
class DataGapRecord:
    """One dataset gap with its latest source-side evidence."""

    dataset: str
    start: datetime.date
    end: datetime.date
    reason_code: str
    asset: str = ""
    source: str = ""
    retryable: bool = False
    attempts: int = 1
    first_seen: datetime.datetime | None = None
    last_attempt: datetime.datetime | None = None
    resolved_at: datetime.datetime | None = None
    #: A retryable gap may carry a backoff deadline; while it is in the future the
    #: planner defers it, but it is never permanently sealed and becomes eligible
    #: again once the deadline passes (or a re-auth/fix resolves it).
    retry_after: datetime.datetime | None = None

    def overlaps(self, start: datetime.date, end: datetime.date) -> bool:
        return self.start <= end and start <= self.end

    def is_cooling(self, now: datetime.datetime | None = None) -> bool:
        """Whether a backoff deadline still defers this retryable gap."""
        return (
            self.retryable
            and self.resolved_at is None
            and self.retry_after is not None
            and self.retry_after > (now or datetime.datetime.now())
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "dataset": self.dataset,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "reason_code": self.reason_code,
            "asset": self.asset,
            "source": self.source,
            "retryable": self.retryable,
            "attempts": self.attempts,
            "first_seen": self.first_seen.isoformat() if self.first_seen else None,
            "last_attempt": self.last_attempt.isoformat() if self.last_attempt else None,
            "resolved_at": self.resolved_at.isoformat() if self.resolved_at else None,
            "retry_after": self.retry_after.isoformat() if self.retry_after else None,
        }

    @staticmethod
    def from_dict(payload: dict[str, Any]) -> DataGapRecord:
        def _date(value: Any) -> datetime.date:
            return datetime.date.fromisoformat(str(value))

        def _datetime(value: Any) -> datetime.datetime | None:
            return datetime.datetime.fromisoformat(str(value)) if value else None

        return DataGapRecord(
            dataset=str(payload["dataset"]),
            start=_date(payload["start"]),
            end=_date(payload["end"]),
            reason_code=str(payload.get("reason_code") or "unknown"),
            asset=str(payload.get("asset") or ""),
            source=str(payload.get("source") or ""),
            retryable=bool(payload.get("retryable")),
            attempts=max(1, int(payload.get("attempts") or 1)),
            first_seen=_datetime(payload.get("first_seen")),
            last_attempt=_datetime(payload.get("last_attempt")),
            resolved_at=_datetime(payload.get("resolved_at")),
            retry_after=_datetime(payload.get("retry_after")),
        )


class DataGapStore:
    """Small JSON-backed registry; it does not replace the risk event center."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else ensure_app_config_dir() / "data-gaps.json"
        self._lock = _store_lock(self.path)

    def _load(self) -> list[DataGapRecord]:
        if not self.path.exists():
            return []
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return []
        records = payload.get("gaps") if isinstance(payload, dict) else payload
        if not isinstance(records, list):
            return []
        result: list[DataGapRecord] = []
        for item in records:
            try:
                result.append(DataGapRecord.from_dict(item))
            except (KeyError, TypeError, ValueError):
                continue
        return result

    def _save(self, records: list[DataGapRecord]) -> None:
        write_json(self.path, {"gaps": [record.to_dict() for record in records]})

    def active(self) -> list[DataGapRecord]:
        with self._lock:
            return [record for record in self._load() if record.resolved_at is None]

    def cooling(
        self,
        dataset: str,
        start: datetime.date,
        end: datetime.date,
        now: datetime.datetime | None = None,
    ) -> list[DataGapRecord]:
        """Return retryable gaps still within their backoff deadline."""
        moment = now or datetime.datetime.now()
        with self._lock:
            return [
                record
                for record in self._load()
                if record.dataset == dataset
                and record.overlaps(start, end)
                and record.is_cooling(moment)
            ]

    def blocking(
        self,
        dataset: str,
        start: datetime.date,
        end: datetime.date,
    ) -> list[DataGapRecord]:
        with self._lock:
            return [
                record
                for record in self._load()
                if record.resolved_at is None
                and not record.retryable
                and record.dataset == dataset
                and record.overlaps(start, end)
            ]

    def _record_batch(
        self, incoming: list[DataGapRecord]
    ) -> tuple[list[DataGapRecord], list[DataGapRecord]]:
        if not incoming:
            return [], []
        with self._lock:
            records = self._load()
            saved = _upsert_gap_records(records, incoming, datetime.datetime.now())
            self._save(records)
            return saved, records

    def _reconcile_adjustment_batch(
        self,
        requested_dates: Iterable[datetime.date],
        invalid: list[DataGapRecord],
        repaired_targets: Iterable[tuple[datetime.date, str]],
    ) -> tuple[bool, list[DataGapRecord]]:
        dates = {_normalize_day(day) for day in requested_dates}
        invalid = [item for item in invalid if item.start in dates]
        invalid_pairs = {(item.start, item.asset) for item in invalid}
        repaired_pairs = {
            (day, asset_name)
            for raw_day, raw_asset in repaired_targets
            if raw_asset and (asset_name := str(raw_asset).strip())
            for day in (_normalize_day(raw_day),)
            if day in dates
        } - invalid_pairs
        if not dates and not invalid and not repaired_pairs:
            return False, []
        with self._lock:
            records = self._load()
            now = datetime.datetime.now()
            changed = bool(_upsert_gap_records(records, invalid, now)) if invalid else False
            if _reconcile_adjustment_records(records, dates, invalid_pairs, repaired_pairs, now):
                changed = True
            if changed:
                self._save(records)
            return changed, records

    def record(self, record: DataGapRecord) -> DataGapRecord:
        return self._record_batch([record])[0][0]

    def record_many(self, records: Iterable[DataGapRecord]) -> list[DataGapRecord]:
        return self._record_batch(list(records))[0]

    def _resolve_matching(
        self, matches: Callable[[DataGapRecord], bool]
    ) -> tuple[list[DataGapRecord], list[DataGapRecord]]:
        with self._lock:
            records = self._load()
            now = datetime.datetime.now()
            resolved: list[DataGapRecord] = []
            for index, existing in enumerate(records):
                if existing.resolved_at is None and matches(existing):
                    updated = replace(existing, resolved_at=now)
                    records[index] = updated
                    resolved.append(updated)
            if resolved:
                self._save(records)
            return resolved, records

    def _resolve_range(
        self,
        dataset: str,
        start: datetime.date,
        end: datetime.date,
        asset: str = "",
        *,
        reason_code: str | None = None,
    ) -> tuple[list[DataGapRecord], list[DataGapRecord]]:
        return self._resolve_matching(
            lambda record: (
                record.dataset == dataset
                and record.asset == asset
                and start <= record.start <= record.end <= end
                and (reason_code is None or record.reason_code == reason_code)
            )
        )

    def _resolve_batch(
        self,
        dataset: str,
        targets: Iterable[tuple[datetime.date, str]],
        *,
        reason_code: str | None = None,
    ) -> tuple[list[DataGapRecord], list[DataGapRecord]]:
        pairs = {(_normalize_day(day), str(asset)) for day, asset in targets if asset}
        if not pairs:
            return [], []
        return self._resolve_matching(
            lambda record: (
                record.dataset == dataset
                and record.start == record.end
                and (record.start, record.asset) in pairs
                and (reason_code is None or record.reason_code == reason_code)
            )
        )

    def resolve(
        self,
        dataset: str,
        start: datetime.date,
        end: datetime.date,
        asset: str = "",
        *,
        reason_code: str | None = None,
    ) -> None:
        self._resolve_range(dataset, start, end, asset, reason_code=reason_code)

    def resolve_many(
        self,
        dataset: str,
        targets: Iterable[tuple[datetime.date, str]],
        *,
        reason_code: str | None = None,
    ) -> list[DataGapRecord]:
        return self._resolve_batch(dataset, targets, reason_code=reason_code)[0]

    def release_cooldown(self) -> None:
        """Make active retryable gaps eligible for an explicit manual retry."""
        with self._lock:
            records = self._load()
            changed = False
            for index, existing in enumerate(records):
                if existing.resolved_at is None and existing.retryable and existing.retry_after:
                    records[index] = replace(existing, retry_after=None)
                    changed = True
            if changed:
                self._save(records)


def _event_target(record: DataGapRecord) -> str:
    suffix = f":{record.asset}" if record.asset else ""
    return f"data:gap:{record.dataset}:{record.start.isoformat()}:{record.end.isoformat()}{suffix}"


def _format_samples(values: list[str], limit: int = 3) -> str:
    if not values:
        return "无"
    sample = "、".join(values[:limit])
    return f"{sample} 等" if len(values) > limit else sample


def _sync_adjustment_gap_event(records: list[DataGapRecord]) -> None:
    """Publish one unified summary risk event for missing_adj_factor gaps."""
    from quantide.service.local_market_rules import listed_daily_gaps

    outstanding = [r for r in records if _is_adjustment_gap(r) and r.resolved_at is None]
    active_gaps = list(listed_daily_gaps(outstanding))
    excluded = len(outstanding) - len(active_gaps)
    note = f"另有 {excluded} 条记录在上市交易期外，保留明细并跳过重试。" if excluded else ""
    try:
        from quantide.service.strategy_runtime import strategy_runtime_manager

        if not active_gaps:
            strategy_runtime_manager.record_system_event(
                title="复权因子无待处理缺口",
                message=f"当前没有需要重试的日线复权因子缺口。{note}",
                severity="info",
                blocked=False,
                target_id=ADJUSTMENT_GAP_EVENT_TARGET,
            )
            return

        assets = sorted({record.asset for record in active_gaps if record.asset})
        dates = sorted({record.start.isoformat() for record in active_gaps})
        sources = sorted({record.source for record in active_gaps if record.source})
        source_text = "/".join(sources) if sources else "数据源"
        message = (
            f"{source_text} 有 {len(active_gaps)} 条日线复权因子缺口（{ADJUSTMENT_GAP_REASON}），"
            f"涉及 {len(assets)} 只证券（{_format_samples(assets)}），"
            f"共 {len(dates)} 个交易日（{_format_samples(dates)}）。{note}"
        )
        strategy_runtime_manager.record_system_event(
            title="历史数据缺口待处理",
            message=message,
            severity="warning",
            blocked=True,
            target_id=ADJUSTMENT_GAP_EVENT_TARGET,
            action_href=RETRY_DATA_GAP_HREF,
        )
    except Exception:
        logger.exception("复权因子缺口已持久化，风险事件更新失败")


def record_data_gap(
    *,
    dataset: str,
    start: datetime.date,
    end: datetime.date,
    reason_code: str,
    asset: str = "",
    source: str = "",
    retryable: bool = False,
    retry_after: datetime.datetime | None = None,
    store: DataGapStore | None = None,
) -> DataGapRecord:
    """Persist a gap and mirror unfillable gaps into the risk event center."""
    target_store = store or DataGapStore()
    saved, all_records = target_store._record_batch(
        [
            DataGapRecord(
                dataset=dataset,
                start=start,
                end=end,
                reason_code=reason_code,
                asset=asset,
                source=source,
                retryable=retryable,
                retry_after=retry_after,
            )
        ]
    )
    record = saved[0]
    if _is_adjustment_gap(record):
        _sync_adjustment_gap_event(all_records)
        return record
    if record.attempts > 1:
        return record
    try:
        from quantide.service.strategy_runtime import strategy_runtime_manager

        strategy_runtime_manager.record_system_event(
            title="历史数据缺口待处理",
            message=(
                f"{dataset}{f'[{asset}]' if asset else ''} {start}~{end} "
                f"无法从 {source or '数据源'} 补齐：{reason_code}"
            ),
            severity="warning",
            blocked=True,
            target_id=_event_target(record),
            action_href=RETRY_DATA_GAP_HREF,
        )
    except Exception:
        pass
    return record


def _build_adjustment_batch(rows: Any, source: str) -> list[DataGapRecord]:
    from pandas import isna

    batch: list[DataGapRecord] = []
    seen: set[tuple[datetime.date, str]] = set()
    for row in rows:
        raw_asset = getattr(row, "asset", None)
        if isna(raw_asset):
            continue
        asset = str(raw_asset).strip()
        if not asset:
            continue
        day = _normalize_day(row.date)
        key = (day, asset)
        if key in seen:
            continue
        seen.add(key)
        batch.append(
            DataGapRecord(
                dataset=ADJUSTMENT_GAP_DATASET,
                start=day,
                end=day,
                asset=asset,
                reason_code=ADJUSTMENT_GAP_REASON,
                source=source,
                retryable=True,
            )
        )
    return batch


def record_adjustment_gaps(
    rows: Any,
    *,
    source: str,
    store: DataGapStore | None = None,
) -> list[DataGapRecord]:
    """Persist asset/date gaps for invalid adjustment-factor rows in one batch."""
    batch = _build_adjustment_batch(rows, source)
    if not batch:
        return []
    target_store = store or DataGapStore()
    saved, all_records = target_store._record_batch(batch)
    _sync_adjustment_gap_event(all_records)
    return saved


def reconcile_adjustment_gaps(
    requested_dates: Iterable[datetime.date],
    *,
    invalid_rows: Any = (),
    repaired_targets: Iterable[tuple[datetime.date, str]] = (),
    source: str,
    store: DataGapStore | None = None,
) -> bool:
    """Record invalid, resolve repaired, and count unreturned gaps in one I/O batch."""
    batch = _build_adjustment_batch(invalid_rows, source)
    target_store = store or DataGapStore()
    changed, all_records = target_store._reconcile_adjustment_batch(
        requested_dates,
        batch,
        repaired_targets,
    )
    if changed:
        _sync_adjustment_gap_event(all_records)
    return changed


def resolve_adjustment_gaps(
    targets: Iterable[tuple[datetime.date, str]],
    *,
    store: DataGapStore | None = None,
) -> list[DataGapRecord]:
    """Resolve repaired adjustment-factor gaps in one batch and sync their summary alert."""
    target_store = store or DataGapStore()
    resolved, all_records = target_store._resolve_batch(
        ADJUSTMENT_GAP_DATASET,
        targets,
        reason_code=ADJUSTMENT_GAP_REASON,
    )
    if resolved:
        _sync_adjustment_gap_event(all_records)
    return resolved


def resolve_data_gap(
    *,
    dataset: str,
    start: datetime.date,
    end: datetime.date,
    asset: str = "",
    store: DataGapStore | None = None,
) -> None:
    """Mark a repaired range resolved and close its mirrored alert."""
    target_store = store or DataGapStore()
    resolved, all_records = target_store._resolve_range(dataset, start, end, asset)
    resolved_adjustment = [record for record in resolved if _is_adjustment_gap(record)]
    if resolved_adjustment:
        _sync_adjustment_gap_event(all_records)
    if resolved and len(resolved_adjustment) == len(resolved):
        return
    try:
        from quantide.service.strategy_runtime import strategy_runtime_manager

        strategy_runtime_manager.record_system_event(
            title="历史数据缺口已补齐",
            message=f"{dataset} {start}~{end} 已补齐。",
            severity="info",
            blocked=False,
            target_id=_event_target(
                DataGapRecord(dataset=dataset, start=start, end=end, reason_code="", asset=asset)
            ),
        )
    except Exception:
        pass


__all__ = [
    "ADJUSTMENT_GAP_EVENT_TARGET",
    "DataGapRecord",
    "DataGapStore",
    "reconcile_adjustment_gaps",
    "record_adjustment_gaps",
    "record_data_gap",
    "resolve_adjustment_gaps",
    "resolve_data_gap",
]
