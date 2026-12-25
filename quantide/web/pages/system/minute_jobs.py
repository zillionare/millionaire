"""Read persisted minute work, including automatic maintenance after a restart."""

from typing import Any

from quantide.data.models.sync_task import DataSyncTask
from quantide.data.sqlite import db


def latest_minute_task(*, one_off: bool = False) -> dict[str, Any] | None:
    """Keep one-off completion separate from individual maintenance windows."""
    table = DataSyncTask.__table_name__
    if table not in db.table_names():
        return None
    where = "json_extract(params, '$.origin') = ?"
    if not one_off:
        where += """ OR json_extract(params, '$.origin') = 'minute30_maintenance'
            OR (status = 'running' AND
                (message LIKE '分钟回补 %' OR message = '正在同步 minute_bars...'))"""
    rows = db[table].rows_where(where, ["minute30_one_off"], order_by="created_at desc", limit=1)
    return next((dict(row) for row in rows), None)


def minute_running() -> bool:
    """Prevent competing manual and scheduled downloads."""
    return (latest_minute_task() or {}).get("status") in {"pending", "running"}
