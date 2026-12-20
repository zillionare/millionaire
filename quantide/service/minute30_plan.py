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
from dataclasses import dataclass, replace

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


def history_floor(epoch: dt.date, history_start: dt.date | None) -> dt.date:
    """Return the earliest date any entry point may ask a source to fetch."""
    return max(epoch, history_start) if history_start is not None else epoch


def clamp_minute_window(
    requested_start: dt.date,
    requested_end: dt.date,
    *,
    epoch: dt.date,
    history_start: dt.date | None = None,
) -> tuple[dt.date, dt.date]:
    """Clip a minute request to the effective history floor shared by every entry.

    The wizard, System Settings and the scheduler all derive their minute window
    from the same request object, so the floor must be applied here instead of
    being recomputed (or forgotten) at each call site.  A history start earlier
    than ``epoch`` cannot download data the system itself refuses to own.
    """
    floor = history_floor(epoch, history_start)
    start = max(requested_start, floor)
    end = max(requested_end, start)
    return start, end


def _scoped_window(
    window_end: dt.date,
    *,
    epoch: dt.date | None,
    history_start: dt.date | None,
) -> tuple[dt.date, dt.date]:
    start = _one_year_before(window_end)
    if epoch is None:
        return start, window_end
    return clamp_minute_window(start, window_end, epoch=epoch, history_start=history_start)


def minute30_request(
    mode: str,
    *,
    end: dt.date | None = None,
    epoch: dt.date | None = None,
    history_start: dt.date | None = None,
) -> Minute30Request:
    """Resolve the three documented choices into one request.

    An unknown mode is a programming error, not a user choice: the wizard
    normalizes the form value before it gets here, and silently treating a
    typo as "download everything" would be the worst possible fallback.
    ``epoch``/``history_start`` clamp the recent-one-year window to the same
    floor the rest of the system uses; omitting them keeps the bare window for
    callers that only need the mode's asset scope.
    """
    if mode not in {"example_pool", "all_shsz", "none"}:
        raise ValueError(f"不支持的 30 分钟线档位: {mode}")
    if mode == "none":
        return Minute30Request("none", note="未下载 30 分钟线；30 分钟策略页会显示补齐入口。")
    window_end = end or dt.date.today()
    start, window_end = _scoped_window(window_end, epoch=epoch, history_start=history_start)
    if mode == "example_pool":
        return Minute30Request(
            "example_pool",
            assets=tuple(EXAMPLE_POOL_30M),
            exchanges=("SH", "SZ"),
            start=start,
            end=window_end,
            note="先下载示例标的池最近 1 年的 30 分钟线，完成后后台继续补齐全部沪深。",
        )
    return Minute30Request(
        "all_shsz",
        assets=(),
        exchanges=("SH", "SZ"),
        start=start,
        end=window_end,
        background=True,
        note=ALL_SHSZ_NOTE,
    )


def clamp_request(
    request: Minute30Request,
    *,
    epoch: dt.date,
    history_start: dt.date | None = None,
) -> Minute30Request:
    """Return ``request`` with its window clipped to the shared history floor.

    A request without an explicit window (``downloads`` false, or an object that
    only carries asset scope) is returned unchanged rather than rejected.
    """
    request_start = getattr(request, "start", None)
    request_end = getattr(request, "end", None)
    if request_start is None or request_end is None:
        return request
    start, end = clamp_minute_window(
        request_start, request_end, epoch=epoch, history_start=history_start
    )
    if start == request_start and end == request_end:
        return request
    return replace(request, start=start, end=end)


@dataclass(frozen=True)
class MinuteSyncFields:
    """The minute part of a ``SyncParams`` for one wizard choice."""

    include_minute: bool
    minute_assets: tuple[str, ...] = ()
    minute_exchanges: tuple[str, ...] = ()
    #: Resolved window for this mode (recent one year clipped to the floor); the
    #: planner and executor must both honour it so they cover the same range.
    start: dt.date | None = None
    end: dt.date | None = None


def sync_params_fields(request: Minute30Request) -> MinuteSyncFields:
    """Fields a ``SyncParams`` needs for this request (empty when no download)."""
    if not request.downloads:
        return MinuteSyncFields(include_minute=False)
    return MinuteSyncFields(
        include_minute=True,
        minute_assets=request.assets,
        minute_exchanges=request.exchanges,
        start=request.start,
        end=request.end,
    )


def saved_minute_sync_fields() -> MinuteSyncFields:
    """Resolve minute sync scope from persisted ``AppState.minute30_mode``."""
    from quantide.service.init_wizard import init_wizard

    try:
        state = init_wizard.get_state()
    except Exception:
        return sync_params_fields(minute30_request("none"))
    raw_mode = str(getattr(state, "minute30_mode", "example_pool") or "none")
    mode = raw_mode if raw_mode in {"example_pool", "all_shsz", "none"} else "none"
    return sync_params_fields(
        _clamped_mode_request(
            mode,
            epoch=getattr(state, "epoch", None),
            history_start=getattr(state, "history_start_date", None),
        )
    )


def _clamped_mode_request(
    mode: str,
    *,
    epoch: dt.date | None,
    history_start: dt.date | None,
) -> Minute30Request:
    """Build a saved-mode request with the window clamped to the shared floor."""
    request = minute30_request(mode, epoch=epoch, history_start=history_start)
    if epoch is None or request.start is None or request.end is None:
        return request
    return clamp_request(request, epoch=epoch, history_start=history_start)


__all__ = [
    "ALL_SHSZ_NOTE",
    "EXAMPLE_POOL_YEARS",
    "Minute30Request",
    "MinuteSyncFields",
    "clamp_minute_window",
    "clamp_request",
    "history_floor",
    "minute30_request",
    "saved_minute_sync_fields",
    "sync_params_fields",
]
