"""Translate the wizard's 30-minute choice into a minute-sync request.

`example_pool` downloads only the fixed sample pool for the last year,
`all_shsz` downloads every Shanghai/Shenzhen asset in the background, and
`none` downloads nothing.  The heavy lifting (incremental resume, the BaoStock
budget, the Beijing-exchange note) already lives in the minute backfill; this
module only decides *which* assets and window the wizard asks for
(``FR-5208``/``AC-5218``).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from quantide.data.datasets.example_pool import EXAMPLE_POOL_30M

#: The "recent 1 year" window the example-pool option promises.
EXAMPLE_POOL_YEARS = 1
#: Beijing is out of BaoStock's minute coverage; the wizard must say so.
ALL_SHSZ_NOTE = "全部沪深标的在后台下载；北交所分钟线不在 BaoStock 覆盖内。"


@dataclass(frozen=True)
class Minute30Request:
    """The assets and window one wizard run should fetch."""

    mode: str
    assets: tuple[str, ...] = ()
    exchanges: tuple[str, ...] = ()
    start: dt.date | None = None
    end: dt.date | None = None
    background: bool = False
    note: str = ""

    @property
    def downloads(self) -> bool:
        """Whether this run fetches minutes at all.

        ``all_shsz`` carries no explicit list: the backfill resolves every
        supported Shanghai/Shenzhen asset from the security list at run time,
        which is what "background, resumable" means here.
        """
        return self.mode in {"example_pool", "all_shsz"}


def _one_year_before(end: dt.date) -> dt.date:
    try:
        return end.replace(year=end.year - EXAMPLE_POOL_YEARS)
    except ValueError:
        # 29 February in a non-leap target year.
        return end.replace(year=end.year - EXAMPLE_POOL_YEARS, day=28)


def minute30_request(
    mode: str,
    *,
    end: dt.date | None = None,
) -> Minute30Request:
    """Resolve the three documented choices into one request.

    An unknown mode is a programming error, not a user choice: the wizard
    normalizes the form value before it gets here, and silently treating a
    typo as "download everything" would be the worst possible fallback.
    """
    if mode not in {"example_pool", "all_shsz", "none"}:
        raise ValueError(f"不支持的 30 分钟线档位: {mode}")
    if mode == "none":
        return Minute30Request("none", note="未下载 30 分钟线；30 分钟策略页会显示补齐入口。")
    window_end = end or dt.date.today()
    if mode == "example_pool":
        return Minute30Request(
            "example_pool",
            assets=tuple(EXAMPLE_POOL_30M),
            exchanges=("SH", "SZ"),
            start=_one_year_before(window_end),
            end=window_end,
            note="仅下载示例标的池最近 1 年的 30 分钟线。",
        )
    return Minute30Request(
        "all_shsz",
        assets=(),
        exchanges=("SH", "SZ"),
        start=_one_year_before(window_end),
        end=window_end,
        background=True,
        note=ALL_SHSZ_NOTE,
    )


@dataclass(frozen=True)
class MinuteSyncFields:
    """The minute part of a ``SyncParams`` for one wizard choice."""

    include_minute: bool
    minute_assets: tuple[str, ...] = ()
    minute_exchanges: tuple[str, ...] = ()


def sync_params_fields(request: Minute30Request) -> MinuteSyncFields:
    """Fields a ``SyncParams`` needs for this request (empty when no download)."""
    if not request.downloads:
        return MinuteSyncFields(include_minute=False)
    return MinuteSyncFields(
        include_minute=True,
        minute_assets=request.assets,
        minute_exchanges=request.exchanges,
    )


def saved_minute_sync_fields() -> MinuteSyncFields:
    """Resolve minute sync scope from persisted ``AppState.minute30_mode``."""
    from quantide.service.init_wizard import init_wizard

    try:
        raw_mode = str(getattr(init_wizard.get_state(), "minute30_mode", "example_pool") or "none")
    except Exception:
        raw_mode = "none"
    mode = raw_mode if raw_mode in {"example_pool", "all_shsz", "none"} else "none"
    return sync_params_fields(minute30_request(mode))


__all__ = [
    "ALL_SHSZ_NOTE",
    "EXAMPLE_POOL_YEARS",
    "Minute30Request",
    "MinuteSyncFields",
    "minute30_request",
    "saved_minute_sync_fields",
    "sync_params_fields",
]
