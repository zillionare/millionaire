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
            OR (status = 'failed' AND message = 'minute_bars 失败')
            OR (status = 'running' AND
                (message LIKE '分钟回补 %' OR message = '正在同步 minute_bars...'))"""
    rows = db[table].rows_where(where, ["minute30_one_off"], order_by="created_at desc", limit=1)
    return next((dict(row) for row in rows), None)


def minute_running() -> bool:
    """Prevent competing manual and scheduled downloads."""
    return (latest_minute_task() or {}).get("status") in {"pending", "running"}


def minute_result(task: dict[str, Any]) -> str:
    """Show a safe cause for a download failure without rendering vendor text."""
    error = str(task.get("error") or "")
    if "10001011" in error or "黑名单保护" in error or "黑名单用户" in error:
        return "BaoStock 已暂停访问。请联系官方解封，再到数据源页验证连接。"
    if "BaoStock 黑名单" in error:
        return "BaoStock 已限制访问，冷却期间暂停请求。请联系数据源管理员。"
    if "BaoStock 登录失败" in error and "网络" in error:
        return "BaoStock 网络连接失败，已保存的数据会保留，下次行情维护时自动重试。"
    if task.get("status") == "cancelled":
        return "下载已暂停，下一次行情维护会从本地缺口继续。"
    if task.get("status") == "failed":
        return "分钟数据下载失败，请检查数据源权限、额度和网络。"
    return str(task.get("message") or "任务中断，等待下次维护")
