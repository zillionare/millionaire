"""Point-in-time index universe helpers for the ML stock-selection example.

``index_pit`` means "the union of every selected index's constituents that were
visible on the decision date". A missing or unreadable snapshot must fail loudly
instead of returning a partial union or silently switching to another pool, and
a snapshot that is far older than the decision date is treated as missing: using
a two-year-old constituent list is a silent partial degradation of the pool the
user actually selected.
"""

from __future__ import annotations

import datetime
from typing import Any

#: How old a constituent snapshot may be before it is treated as missing.
#: Index reviews are semi-annual, so 200 calendar days leaves room for one
#: review cycle plus the publication lag.
DEFAULT_SNAPSHOT_MAX_AGE_DAYS = 200

_INDEX_POOL_CACHE: dict[tuple[tuple[str, ...], datetime.date], set[str]] = {}


class IndexPitUnavailableError(RuntimeError):
    """所选指数缺少截至交易日的成分快照（或快照读取失败/已过期）。

    ``index_pit`` 的语义是「所选每个指数截至决策日的历史成分并集」。任一指数
    缺失快照时既不能返回部分并集，也不能悄悄退回市值/成交额排序池，否则回测
    会跑在一个与用户选择不符的股票池上。因此这里显式失败，并把缺失/读取失败
    的指数代码带到用户可见的错误信息与结构化诊断中。
    """

    #: Research CLI 据此输出 INSUFFICIENT_DATA 信封，而不是直接抛出 traceback。
    cli_diagnostic_code = "INSUFFICIENT_DATA"

    def __init__(
        self,
        target_date: datetime.date,
        missing_codes: list[str],
        reasons: dict[str, str] | None = None,
    ) -> None:
        reasons = reasons or {}
        self.target_date = target_date
        self.missing_codes = list(dict.fromkeys(str(code) for code in missing_codes))
        self.reasons = dict(reasons)
        problems = []
        for code in self.missing_codes:
            reason = reasons.get(code)
            problems.append(f"{code}（{reason}）" if reason else code)
        detail = "、".join(problems)
        super().__init__(
            f"指数成分快照缺失：{target_date.isoformat()} 无法取得以下指数截至该日的历史成分："
            f"{detail}。已停止按指数成分构建股票池，请先在数据维护中同步这些指数的历史成分快照，"
            "或缩短回测区间、改选其他股票池模式（随机抽样/市值去极值）。"
        )


def _snapshot_date(frame: Any) -> datetime.date | None:
    """Return the newest snapshot date carried by a constituent frame."""
    if frame is None or getattr(frame, "is_empty", lambda: True)():
        return None
    for column in ("date", "trade_date", "dt"):
        if column not in frame.columns:
            continue
        values = frame[column].drop_nulls()
        if values.is_empty():
            continue
        raw = values.max()
        if isinstance(raw, datetime.datetime):
            return raw.date()
        if isinstance(raw, datetime.date):
            return raw
        try:
            return datetime.date.fromisoformat(str(raw)[:10])
        except ValueError:
            continue
    return None


def _snapshot_max_age_days() -> int:
    """Return the configured staleness bound, falling back to the default."""
    try:
        from quantide.config.settings import get_settings

        raw = getattr(get_settings(), "index_snapshot_max_age_days", None)
    except Exception:
        raw = None
    if raw is None:
        return DEFAULT_SNAPSHOT_MAX_AGE_DAYS
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_SNAPSHOT_MAX_AGE_DAYS
    return value if value > 0 else DEFAULT_SNAPSHOT_MAX_AGE_DAYS


def _index_codes(codes: list[str] | None) -> list[str]:
    """Return the explicit index list or the three default broad indices."""
    selected = [str(code).strip() for code in (codes or []) if str(code).strip()]
    return selected or ["000300.SH", "000905.SH", "000852.SH"]


def _index_weight_store(
    diagnostics: dict[str, Any] | None,
    target_date: datetime.date,
    codes: list[str],
) -> Any:
    """Return the index-weight store or fail with an auditable reason per code."""
    try:
        from quantide.data import get_index_weight_store

        return get_index_weight_store()
    except Exception as exc:
        reasons = {code: f"指数成分存储不可用: {exc}" for code in codes}
        _record_pit_diagnostics(
            diagnostics,
            target_date,
            snapshot_dates={},
            missing=codes,
            reasons=reasons,
        )
        raise IndexPitUnavailableError(target_date, codes, reasons) from exc


def _snapshot_members(
    store: Any, code: str, target_date: datetime.date, max_age: int
) -> tuple[list[str], str, str | None]:
    """Resolve one index's snapshot into members, reason and snapshot date."""
    try:
        frame = store.constituents(code, target_date, include_weight=False)
    except Exception as exc:
        return [], f"读取失败: {exc}", None
    if frame is None or frame.is_empty() or "con_code" not in frame.columns:
        return [], "截至该日无快照", None
    snapshot = _snapshot_date(frame)
    snapshot_iso = snapshot.isoformat() if snapshot is not None else None
    if snapshot is not None and (target_date - snapshot).days > max_age:
        return [], f"最近快照 {snapshot_iso} 已过期（超过 {max_age} 天）", snapshot_iso
    members = [
        str(asset).strip() for asset in frame["con_code"].to_list() if str(asset).strip()
    ]
    if not members:
        return [], "快照成分为空", snapshot_iso
    return members, "", snapshot_iso


def _record_pit_diagnostics(
    diagnostics: dict[str, Any] | None,
    target_date: datetime.date,
    *,
    snapshot_dates: dict[str, str],
    missing: list[str] | None = None,
    reasons: dict[str, str] | None = None,
) -> None:
    """Write this date's snapshot evidence and, when failing, the reasons."""
    if diagnostics is None:
        return
    bucket = diagnostics.setdefault(target_date.isoformat(), {})
    bucket["index_snapshot_dates"] = dict(snapshot_dates)
    if missing:
        bucket["index_pit_unavailable"] = list(dict.fromkeys(missing))
        bucket["index_pit_reasons"] = dict(reasons or {})


def _index_pit_universe(
    target_date: datetime.date,
    codes: list[str] | None,
    diagnostics: dict[str, Any] | None = None,
) -> set[str]:
    """读取所选指数截至 ``target_date`` 的 PIT 成分并集。

    Only a complete success is cached: partial or failed reads must fail loudly so
    a later retry can pick up snapshots that were synced in the meantime.  Each
    index's snapshot date is written into ``diagnostics`` so an expired snapshot
    is visible instead of silently accepted.
    """
    selected = _index_codes(codes)
    key = (tuple(selected), target_date)
    cached = _INDEX_POOL_CACHE.get(key)
    if cached is not None:
        return cached
    store = _index_weight_store(diagnostics, target_date, selected)
    max_age = _snapshot_max_age_days()
    reasons: dict[str, str] = {}
    snapshot_dates: dict[str, str] = {}
    pool: set[str] = set()
    for code in selected:
        members, reason, snapshot_iso = _snapshot_members(store, code, target_date, max_age)
        if snapshot_iso is not None:
            snapshot_dates[code] = snapshot_iso
        if not members:
            reasons[code] = reason
            continue
        pool.update(members)
    _record_pit_diagnostics(
        diagnostics,
        target_date,
        snapshot_dates=snapshot_dates,
        missing=list(reasons),
        reasons=reasons,
    )
    if reasons:
        raise IndexPitUnavailableError(target_date, list(reasons), reasons)
    if len(_INDEX_POOL_CACHE) >= 256:
        _INDEX_POOL_CACHE.clear()
    _INDEX_POOL_CACHE[key] = pool
    return pool


def _require_index_pit_universe(
    target_date: datetime.date,
    codes: list[str] | None,
    diagnostics: dict[str, Any] | None,
) -> set[str]:
    """Return the full index union or raise, recording the failing codes."""
    return _index_pit_universe(target_date, codes, diagnostics)


__all__ = [
    "DEFAULT_SNAPSHOT_MAX_AGE_DAYS",
    "IndexPitUnavailableError",
    "_INDEX_POOL_CACHE",
    "_index_pit_universe",
    "_require_index_pit_universe",
]
