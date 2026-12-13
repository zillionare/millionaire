"""Expand BaoStock's sparse historical event rows without consulting another source."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pandas as pd


class BaoStockEvents:
    """Source-local history for incremental daily downloads, never pre-open proof."""

    def __init__(self) -> None:
        self.path: Path | None = None

    def _events(self, events: pd.DataFrame, start: str, end: str) -> pd.DataFrame:
        if self.path is None:
            return events
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS events(
                asset TEXT, date TEXT, adjust REAL NOT NULL, PRIMARY KEY(asset,date))""")
            conn.executemany(
                "INSERT OR REPLACE INTO events VALUES (?,?,?)",
                [(r.asset, str(r.date)[:10], r.adjust) for r in events.itertuples()],
            )
            # Last event before this window, plus every event inside it. Do
            # not backfill from a future event, even during out-of-order sync.
            return pd.read_sql_query(
                """SELECT asset, date, adjust FROM events WHERE date BETWEEN ? AND ?
                   UNION ALL SELECT asset, MAX(date) AS date, adjust FROM events
                   WHERE date < ? GROUP BY asset""",
                conn,
                params=(start, end, start),
            )

    def expand(self, bars: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame:
        if (
            events.duplicated(["asset", "date"]).any()
            or not events["adjust"].between(0, float("inf"), inclusive="neither").all()
        ):
            raise ValueError("BaoStock 复权事件重复或因子无效")
        dates = bars["date"].dt.date
        known = self._events(events, dates.min().isoformat(), dates.max().isoformat())
        if known.empty:
            return bars.assign(adjust=1.0)
        known["date"] = pd.to_datetime(known["date"]).astype(bars["date"].dtype)
        merged = pd.merge_asof(
            bars.sort_values("date"), known.sort_values("date"), by="asset", on="date"
        )
        merged["adjust"] = merged["adjust"].fillna(1.0)
        return merged.sort_values(["date", "asset"])


baostock_events = BaoStockEvents()
