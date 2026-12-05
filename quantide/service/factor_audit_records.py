"""Pure record-loading, serialization, and Markdown rendering helpers for factor audits."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

_RECORD_LIST_FIELDS = ("check_items", "modes", "seeds", "cutoffs")


def load_records_from_path(path: Path) -> dict[str, dict[str, Any]]:
    """Read and validate the persisted wind-tunnel records JSON file."""
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"因子风洞记录损坏或无法读取：{path}（{exc}）") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"因子风洞记录格式无效（非 JSON 对象）：{path}")
    records = payload.get("factors")
    if records is not None and not isinstance(records, dict):
        raise ValueError(f"因子风洞记录格式无效（factors 非对象）：{path}")
    if records is None:
        return {}
    for record in records.values():
        if not isinstance(record, dict):
            raise ValueError(f"因子风洞记录格式无效（条目非对象）：{path}")
        for field_name in _RECORD_LIST_FIELDS:
            value = record.get(field_name)
            if value is not None and not isinstance(value, list):
                raise ValueError(f"因子风洞记录格式无效（{field_name} 非数组）：{path}")
    return records


def _json_value(value: Any) -> Any:
    """Normalize arbitrary Python values into finite JSON-serializable structures."""
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    if isinstance(value, float) and not (value == value and abs(value) != float("inf")):
        return None
    return value


def _first_difference_summary(payload: dict[str, Any]) -> str | None:
    """Format the first mismatch entry of an audit payload as a single-line summary."""
    difference = payload.get("first_difference")
    if not isinstance(difference, dict):
        return None
    return (
        f"{difference.get('time') or '—'} · {difference.get('asset') or '—'} · "
        f"{difference.get('column') or '—'}：期望 {difference.get('expected')}，"
        f"实际 {difference.get('actual')}"
    )


def _check_items(payload: dict[str, Any]) -> tuple[dict[str, object], ...]:
    """Extract normalized check item dictionaries from an audit report payload."""
    items = []
    for check in payload.get("checks") or []:
        if not isinstance(check, dict):
            continue
        items.append(
            {
                "id": str(check.get("check_id") or ""),
                "required": bool(check.get("required", False)),
                "status": str(check.get("status") or ""),
                "message": str(check.get("message") or ""),
            }
        )
    return tuple(items)


def report_markdown(payload: dict[str, Any]) -> str:
    """Render one audit report as a stable Markdown evidence artifact."""
    lines = [
        "# 风洞体检报告",
        "",
        f"- run_id: `{payload.get('run_id') or '—'}`",
        f"- status: **{payload.get('status') or '—'}**",
        f"- generated_at: {payload.get('generated_at') or '—'}",
        f"- source_hash: `{payload.get('source_hash') or '—'}`",
        f"- config_hash: `{payload.get('config_hash') or '—'}`",
        f"- data_hash: `{payload.get('data_hash') or '—'}`",
        "",
        "## 检查项",
        "",
    ]
    for check in payload.get("checks") or []:
        if not isinstance(check, dict):
            continue
        lines.append(
            f"- **{check.get('check_id')}**: {check.get('status')} "
            f"{check.get('message') or ''}".rstrip()
        )
    difference = payload.get("first_difference")
    if isinstance(difference, dict):
        lines.extend(
            [
                "",
                "## 首次差异",
                "",
                f"- 时间: {difference.get('time')}",
                f"- 证券: {difference.get('asset')}",
                f"- 字段: {difference.get('column')}",
                f"- 期望: {difference.get('expected')}",
                f"- 实际: {difference.get('actual')}",
            ]
        )
    return "\n".join(lines) + "\n"
