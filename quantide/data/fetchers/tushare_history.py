"""Reconcile documented A-share renumberings in Tushare's historical feeds only."""

import datetime as dt

import pandas as pd

from quantide.core.ports.data_fetcher import ErrorRecord

# Tushare stock_basic listing dates; first use of new codes per issuer filings:
# https://static.cninfo.com.cn/finalpage/2018-12-26/1205690369.PDF
# https://static.cninfo.com.cn/finalpage/2019-12-06/1207141416.PDF
# These are changes of code, not mergers or a heuristic based on company names.
RENUMBERINGS = (
    ("000022.SZ", "001872.SZ", dt.date(1993, 5, 5), dt.date(2018, 12, 26)),
    ("000043.SZ", "001914.SZ", dt.date(1994, 9, 28), dt.date(2019, 12, 16)),
)


def canonical_history(frame: pd.DataFrame, endpoint: str, errors: ErrorRecord) -> pd.DataFrame:
    """Use the security master's identity; never merge two conflicting observations.

    daily and daily_basic can contain both codes, adj_factor only the new one,
    and stk_limit only the old one. Normalize each feed before joining. Failed
    dates must not reach daily_basic's partial-success writer.
    """
    if frame.empty:
        return frame
    for old, new, listed, effective in RENUMBERINGS:
        legacy = frame["asset"].eq(old)
        if not legacy.any():
            continue
        days = pd.to_datetime(frame.loc[legacy, "date"]).dt.date
        days = days[days.between(listed, effective, inclusive="left")]
        if days.empty:
            continue
        pair = frame["asset"].isin([old, new]) & frame["date"].isin(frame.loc[days.index, "date"])
        unique = frame.loc[pair].copy()
        unique["asset"] = new
        # Compare all supplied values, including volume and turnover, not just close.
        unique = unique.drop_duplicates()
        conflicts = unique.duplicated("date", keep=False)
        if endpoint == "daily":
            conflicts |= unique.isna().any(axis=1)
        bad = unique.loc[conflicts, "date"].unique()
        for stamp in bad:
            errors.append([endpoint, pd.Timestamp(stamp).date(), f"历史代码数据冲突：{old}/{new}"])
        keep = ~pair | frame.index.isin(unique.index)
        frame = frame.loc[keep & ~frame["date"].isin(bad)].copy()
        frame.loc[frame.index.isin(unique.index), "asset"] = new
    return frame


def check_adjustments(bars: pd.DataFrame, errors: ErrorRecord) -> None:
    """Reject missing, nonfinite and nonpositive values, including nullable pandas columns."""
    bars["adjust"] = pd.to_numeric(bars["adjust"], errors="coerce")
    valid = bars["adjust"].between(0, float("inf"), inclusive="neither").fillna(False)
    if valid.all():
        return
    missing = bars.loc[~valid, ["asset", "date"]]
    examples = "、".join(
        f"{asset}@{pd.Timestamp(day).date()}"
        for asset, day in missing.head(5).itertuples(index=False)
    )
    message = f"日线缺少有效复权因子，拒绝使用 1.0 代替：共 {len(missing)} 条，{examples}"
    errors.append(["adj_factor", "daily", message])
