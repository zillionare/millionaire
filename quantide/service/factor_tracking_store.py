"""Factor tracking results and attempt state in the existing factor run ledger."""

from __future__ import annotations

import json
import sqlite3
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from quantide.service.factor_tracking_summary import compact_current

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tracking_attempts (
    factor_id TEXT PRIMARY KEY, attempt TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tracking_current (
    factor_id TEXT PRIMARY KEY, overview TEXT NOT NULL, detail BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS tracking_series (
    series_id INTEGER PRIMARY KEY,
    factor_id TEXT NOT NULL, factor_version TEXT NOT NULL, statistics_version TEXT NOT NULL,
    profile_revision INTEGER NOT NULL, profile_hash TEXT NOT NULL, holding_days INTEGER NOT NULL,
    UNIQUE(factor_id, factor_version, statistics_version,
           profile_revision, profile_hash, holding_days)
);
CREATE TABLE IF NOT EXISTS tracking_daily (
    series_id INTEGER NOT NULL, signal_date TEXT NOT NULL,
    rank_ic REAL, rank_samples INTEGER, pearson_ic REAL, pearson_samples INTEGER,
    PRIMARY KEY(series_id, signal_date)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS tracking_evaluations (
    series_id INTEGER NOT NULL, data_cutoff TEXT NOT NULL, computed_at TEXT NOT NULL,
    idempotency_key TEXT NOT NULL, summary TEXT NOT NULL,
    PRIMARY KEY(series_id, data_cutoff)
) WITHOUT ROWID;
"""


def initialize(connection: sqlite3.Connection) -> None:
    connection.executescript(_SCHEMA)


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    """Serialize admission checks and publication, including independent processes."""
    from quantide.service.factor_tracking_worker import run_store

    with run_store().connection() as db:
        db.execute("BEGIN IMMEDIATE")
        yield db


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _detail(blob: bytes) -> dict[str, Any]:
    current: dict[str, Any] = json.loads(zlib.decompress(blob))
    if horizons := current.get("horizon_metrics"):
        current["primary_metrics"] = horizons[str(current["primary_holding_days"])]
    return current


def read(db: sqlite3.Connection, factor_id: str, *, overview: bool = False) -> dict[str, Any]:
    # One SELECT gives a consistent pair without loading the detail on list/worker paths.
    column = "overview" if overview else "detail"
    data, attempt = db.execute(
        f"SELECT (SELECT {column} FROM tracking_current WHERE factor_id=?), "
        "(SELECT attempt FROM tracking_attempts WHERE factor_id=?)",
        (factor_id, factor_id),
    ).fetchone()
    decode = json.loads if overview else _detail
    return {
        "current": decode(data) if data is not None else None,
        "last_attempt": json.loads(attempt) if attempt else None,
    }


def load(factor_id: str, *, overview: bool = False) -> dict[str, Any]:
    from quantide.service.factor_tracking_worker import run_store

    with run_store().connection() as db:
        return read(db, factor_id, overview=overview)


def owns_attempt(db: sqlite3.Connection, factor_id: str, run_id: str) -> bool:
    row = db.execute(
        "SELECT attempt FROM tracking_attempts WHERE factor_id=?", (factor_id,)
    ).fetchone()
    if not row:
        return False
    attempt: dict[str, Any] = json.loads(row[0])
    return attempt.get("run_id") == run_id and attempt.get("status") == "running"


def write_attempt(db: sqlite3.Connection, factor_id: str, attempt: dict[str, Any]) -> None:
    db.execute(
        "INSERT INTO tracking_attempts VALUES (?, ?) "
        "ON CONFLICT(factor_id) DO UPDATE SET attempt=excluded.attempt",
        (factor_id, _json(attempt)),
    )


def record(factor_id: str, attempt: dict[str, Any]) -> None:
    """Late errors from an older job cannot overwrite a newer job's status."""
    with transaction() as db:
        run_id = attempt.get("run_id")
        if run_id and attempt["status"] != "running" and not owns_attempt(db, factor_id, run_id):
            return
        write_attempt(db, factor_id, attempt)


def _series(db: sqlite3.Connection, current: dict[str, Any], holding: str) -> int:
    key = (
        current["factor_id"],
        current["factor_version"],
        current["statistics_version"],
        current["profile_revision"],
        current["profile_hash"],
        int(holding),
    )
    db.execute("INSERT OR IGNORE INTO tracking_series VALUES (NULL, ?, ?, ?, ?, ?, ?)", key)
    row = db.execute(
        "SELECT series_id FROM tracking_series WHERE factor_id=? AND factor_version=? "
        "AND statistics_version=? AND profile_revision=? AND profile_hash=? AND holding_days=?",
        key,
    ).fetchone()
    return int(row[0])


def _daily(db: sqlite3.Connection, series: int, metrics: dict[str, Any]) -> None:
    ranks = {p["date"]: p for p in metrics["daily_ic"]}
    pearsons = {p["date"]: p for p in metrics["pearson_daily"]}
    rows = []
    for day in sorted(ranks.keys() | pearsons.keys()):
        rank, pearson = ranks.get(day, {}), pearsons.get(day, {})
        rows.append(
            (
                series,
                day,
                rank.get("ic"),
                rank.get("n_samples"),
                pearson.get("ic"),
                pearson.get("n_samples"),
            )
        )
    db.executemany(
        """INSERT INTO tracking_daily VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(series_id, signal_date) DO UPDATE SET
            rank_ic=excluded.rank_ic, rank_samples=excluded.rank_samples,
            pearson_ic=excluded.pearson_ic, pearson_samples=excluded.pearson_samples
        WHERE (rank_ic, rank_samples, pearson_ic, pearson_samples) IS NOT
            (excluded.rank_ic, excluded.rank_samples, excluded.pearson_ic, excluded.pearson_samples)
        """,
        rows,
    )


def _evaluation(db: sqlite3.Connection, current: dict[str, Any], holding: str) -> None:
    series = _series(db, current, holding)
    metrics = current["horizon_metrics"][holding]
    _daily(db, series, metrics)
    summary = {k: metrics[k] for k in ("rank_ic", "pearson_ic", "deciles", "diagnostics", "price")}
    cohort = current["common_cohort"]
    summary.update(
        primary=int(holding) == current["primary_holding_days"],
        common_rank_ic=cohort["per_horizon"].get(holding),
        common_pearson_ic=cohort["pearson_per_horizon"].get(holding),
        universe_filter=current["universe_filter"],
    )
    db.execute(
        "INSERT OR REPLACE INTO tracking_evaluations VALUES (?, ?, ?, ?, ?)",
        (
            series,
            current["data_cutoff"],
            current["computed_at"],
            current["idempotency_key"],
            _json(summary),
        ),
    )


def publish(db: sqlite3.Connection, factor_id: str, current: dict[str, Any]) -> None:
    """Keep one exact report for display; historical rows never repeat rolling windows."""
    detail = current.copy()
    if current.get("horizon_metrics"):
        detail.pop("primary_metrics")
        for holding in current["horizon_metrics"]:
            _evaluation(db, current, holding)
    db.execute(
        "INSERT OR REPLACE INTO tracking_current VALUES (?, ?, ?)",
        (factor_id, _json(compact_current(current)), zlib.compress(_json(detail).encode())),
    )
