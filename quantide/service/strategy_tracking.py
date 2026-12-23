"""dry-run 影子与仿真/实盘对照的每日快照。"""

from __future__ import annotations

import datetime
import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from copy import copy
from pathlib import Path
from typing import Any

from quantide.config.output_paths import external_runtime_path
from quantide.config.paths import get_app_db_path
from quantide.service.sqlite_support import open_connection
from quantide.service.tracking_bars import bar_fields

SCHEMA = """
CREATE TABLE IF NOT EXISTS strategy_tracking_daily (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    runtime_id TEXT NOT NULL,
    portfolio_id TEXT NOT NULL,
    date TEXT NOT NULL,
    source TEXT NOT NULL,
    nav REAL NOT NULL DEFAULT 0,
    cash REAL NOT NULL DEFAULT 0,
    market_value REAL NOT NULL DEFAULT 0,
    positions TEXT NOT NULL DEFAULT '[]',
    trades TEXT NOT NULL DEFAULT '[]',
    model_hash TEXT NOT NULL DEFAULT '',
    bar_slot TEXT NOT NULL DEFAULT '',
    bar_interval TEXT NOT NULL DEFAULT '1d',
    created_at TEXT NOT NULL,
    UNIQUE(runtime_id, date, source)
);
CREATE TABLE IF NOT EXISTS strategy_tracking_bars (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    runtime_id TEXT NOT NULL,
    portfolio_id TEXT NOT NULL,
    bar_slot TEXT NOT NULL,
    bar_interval TEXT NOT NULL DEFAULT '30m',
    source TEXT NOT NULL,
    nav REAL NOT NULL DEFAULT 0,
    cash REAL NOT NULL DEFAULT 0,
    market_value REAL NOT NULL DEFAULT 0,
    positions TEXT NOT NULL DEFAULT '[]',
    trades TEXT NOT NULL DEFAULT '[]',
    model_hash TEXT NOT NULL DEFAULT '',
    model_ref TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(runtime_id, bar_slot, source)
);
CREATE TABLE IF NOT EXISTS strategy_shadow_state (
    runtime_id TEXT PRIMARY KEY,
    portfolio_id TEXT NOT NULL,
    cash REAL NOT NULL,
    positions TEXT NOT NULL,
    last_bar_slot TEXT NOT NULL DEFAULT '',
    market_value REAL NOT NULL DEFAULT 0,
    nav REAL NOT NULL DEFAULT 0,
    last_quote_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS strategy_tracking_runs (
    runtime_id TEXT PRIMARY KEY,
    portfolio_id TEXT NOT NULL,
    backtest_id TEXT NOT NULL DEFAULT '',
    start_date TEXT NOT NULL,
    fill_timing TEXT NOT NULL DEFAULT 'auction_close',
    dry_run_enabled INTEGER NOT NULL DEFAULT 1,
    last_tracking_date TEXT NOT NULL DEFAULT '',
    last_retrain_date TEXT NOT NULL DEFAULT '',
    gap_dates TEXT NOT NULL DEFAULT '[]',
    bar_interval TEXT NOT NULL DEFAULT '1d',
    last_tracking_slot TEXT NOT NULL DEFAULT '',
    last_signal_slot TEXT NOT NULL DEFAULT '',
    gap_slots TEXT NOT NULL DEFAULT '[]',
    shadow_start_slot TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS strategy_next_open_intents (
    intent_id TEXT PRIMARY KEY,
    intent_key TEXT NOT NULL,
    runtime_id TEXT NOT NULL,
    portfolio_id TEXT NOT NULL,
    strategy_id TEXT NOT NULL DEFAULT '',
    signal_date TEXT NOT NULL,
    target_date TEXT NOT NULL,
    signal_bar TEXT NOT NULL DEFAULT '',
    target_bar TEXT NOT NULL DEFAULT '',
    method TEXT NOT NULL,
    args TEXT NOT NULL DEFAULT '[]',
    kwargs TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    processed_at TEXT NOT NULL DEFAULT '',
    UNIQUE(runtime_id, intent_key)
);
CREATE TABLE IF NOT EXISTS strategy_close_window_claims (
    runtime_id TEXT NOT NULL,
    trade_day TEXT NOT NULL,
    slot TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'claimed',
    order_attempted INTEGER NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT '',
    claimed_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (runtime_id, trade_day)
);
"""


CST = datetime.timezone(datetime.timedelta(hours=8), name="Asia/Shanghai")


def bar_slot_text(value: datetime.datetime | str) -> str:
    """Normalize an intraday bar boundary to the exchange +08:00 slot text."""
    if isinstance(value, str):
        return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=CST)
    else:
        value = value.astimezone(CST)
    return value.isoformat(timespec="seconds")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _load_json(value: Any, default: Any) -> Any:
    if value is None or value == "":
        return default
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(str(value))
    except Exception:
        return default


class TrackingStore:
    """SQLite 跟踪存储；与主库共用应用数据库文件。"""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = external_runtime_path(path) if path else get_app_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.ensure_schema()

    _transaction: sqlite3.Connection | None = None

    @contextmanager
    def transaction(self) -> Iterator[TrackingStore]:
        """Bind a private store view to one write transaction for multi-row commits."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            view = copy(self)
            view._transaction = connection
            yield view

    def rebind(self, path: str | Path) -> None:
        """Move the process-wide store after the app config override is set."""
        self.path = external_runtime_path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.ensure_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Own both the transaction and connection; SQLite's context alone stays open."""
        if self._transaction is not None:
            yield self._transaction
            return
        with open_connection(self.path) as connection:
            yield connection

    def ensure_schema(self) -> None:
        with self._connect() as connection:
            connection.executescript(SCHEMA)
            columns = {
                str(row[1])
                for row in connection.execute(
                    "PRAGMA table_info(strategy_next_open_intents)"
                ).fetchall()
            }
            # The tracking database predates intraday next-open intents.  Keep
            # existing 1d rows valid while adding the bar identity in place.
            for column in ("signal_bar", "target_bar"):
                if column not in columns:
                    connection.execute(
                        f"ALTER TABLE strategy_next_open_intents "
                        f"ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                    )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_next_open_target_bar "
                "ON strategy_next_open_intents(status, target_bar)"
            )
            self._ensure_columns(
                connection,
                "strategy_tracking_daily",
                {
                    "bar_slot": "TEXT NOT NULL DEFAULT ''",
                    "bar_interval": "TEXT NOT NULL DEFAULT '1d'",
                },
            )
            self._ensure_columns(
                connection,
                "strategy_tracking_bars",
                {"model_ref": "TEXT NOT NULL DEFAULT ''"},
            )
            self._ensure_columns(
                connection,
                "strategy_tracking_runs",
                {"shadow_start_slot": "TEXT NOT NULL DEFAULT ''"},
            )
            connection.execute("UPDATE strategy_tracking_daily SET bar_slot=date WHERE bar_slot=''")
            self._ensure_columns(
                connection,
                "strategy_shadow_state",
                {
                    "last_bar_slot": "TEXT NOT NULL DEFAULT ''",
                    "market_value": "REAL NOT NULL DEFAULT 0",
                    "nav": "REAL NOT NULL DEFAULT 0",
                    "last_quote_at": "TEXT NOT NULL DEFAULT ''",
                },
            )
            self._ensure_columns(
                connection,
                "strategy_tracking_runs",
                {
                    "bar_interval": "TEXT NOT NULL DEFAULT '1d'",
                    "last_tracking_slot": "TEXT NOT NULL DEFAULT ''",
                    "last_signal_slot": "TEXT NOT NULL DEFAULT ''",
                    "gap_slots": "TEXT NOT NULL DEFAULT '[]'",
                },
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_tracking_bars_portfolio "
                "ON strategy_tracking_bars(portfolio_id, bar_slot)"
            )

    @staticmethod
    def _ensure_columns(
        connection: sqlite3.Connection, table: str, columns: dict[str, str]
    ) -> None:
        existing = {
            str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
        for name, declaration in columns.items():
            if name not in existing:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")

    def ensure_run(
        self,
        runtime_id: str,
        portfolio_id: str,
        *,
        backtest_id: str = "",
        start_date: datetime.date | None = None,
        fill_timing: str = "auction_close",
        dry_run_enabled: bool = True,
        bar_interval: str = "1d",
        start_slot: str = "",
    ) -> None:
        now = datetime.datetime.now().isoformat(timespec="seconds")
        start = (start_date or datetime.date.today()).isoformat()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO strategy_tracking_runs
                (runtime_id, portfolio_id, backtest_id, start_date, fill_timing,
                 dry_run_enabled, last_tracking_date, last_retrain_date, gap_dates,
                 bar_interval, shadow_start_slot, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, '', '', '[]', ?, ?, ?)
                ON CONFLICT(runtime_id) DO UPDATE SET
                    portfolio_id=excluded.portfolio_id,
                    fill_timing=excluded.fill_timing,
                    bar_interval=excluded.bar_interval,
                    shadow_start_slot=CASE
                        WHEN strategy_tracking_runs.shadow_start_slot=''
                        THEN excluded.shadow_start_slot
                        ELSE strategy_tracking_runs.shadow_start_slot
                    END,
                    updated_at=excluded.updated_at
                """,
                (
                    runtime_id,
                    portfolio_id,
                    backtest_id,
                    start,
                    fill_timing,
                    1 if dry_run_enabled else 0,
                    bar_interval,
                    str(start_slot or ""),
                    now,
                ),
            )

    def set_shadow_anchor(self, runtime_id: str, start_slot: str) -> str:
        """Persist the first replay slot once; restart must not replace it."""
        with self._connect() as connection:
            connection.execute(
                "UPDATE strategy_tracking_runs SET shadow_start_slot=?, updated_at=? "
                "WHERE runtime_id=? AND shadow_start_slot=''",
                (
                    start_slot,
                    datetime.datetime.now().isoformat(timespec="seconds"),
                    runtime_id,
                ),
            )
            row = connection.execute(
                "SELECT shadow_start_slot FROM strategy_tracking_runs WHERE runtime_id=?",
                (runtime_id,),
            ).fetchone()
        return str(row["shadow_start_slot"] if row is not None else start_slot)

    def get_bar(self, runtime_id: str, bar_slot: str, *, source: str) -> dict[str, Any] | None:
        """Read one persisted factual bar without falling back to current broker state."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM strategy_tracking_bars "
                "WHERE runtime_id=? AND bar_slot=? AND source=?",
                (runtime_id, bar_slot, source),
            ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["positions"] = _load_json(data.get("positions"), [])
        data["trades"] = _load_json(data.get("trades"), [])
        return data

    def update_run(self, runtime_id: str, **updates: Any) -> None:
        fields: list[str] = []
        params: list[Any] = []
        for key in (
            "backtest_id",
            "start_date",
            "fill_timing",
            "dry_run_enabled",
            "last_tracking_date",
            "last_retrain_date",
            "gap_dates",
            "bar_interval",
            "last_tracking_slot",
            "last_signal_slot",
            "gap_slots",
            "shadow_start_slot",
        ):
            if key in updates:
                value = updates[key]
                if key in {"gap_dates", "gap_slots"}:
                    value = _json(value)
                if key == "dry_run_enabled":
                    value = 1 if value else 0
                fields.append(f"{key}=?")
                params.append(value)
        if not fields:
            return
        fields.append("updated_at=?")
        params.append(datetime.datetime.now().isoformat(timespec="seconds"))
        params.append(runtime_id)
        with self._connect() as connection:
            connection.execute(
                f"UPDATE strategy_tracking_runs SET {', '.join(fields)} WHERE runtime_id=?",
                params,
            )

    def get_run(self, runtime_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM strategy_tracking_runs WHERE runtime_id=?",
                (runtime_id,),
            ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["gap_dates"] = _load_json(data.get("gap_dates"), [])
        data["gap_slots"] = _load_json(data.get("gap_slots"), [])
        data["dry_run_enabled"] = bool(data.get("dry_run_enabled"))
        return data

    def list_runs(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM strategy_tracking_runs ORDER BY updated_at DESC"
            ).fetchall()
        result = []
        for row in rows:
            data = dict(row)
            data["gap_dates"] = _load_json(data.get("gap_dates"), [])
            data["gap_slots"] = _load_json(data.get("gap_slots"), [])
            data["dry_run_enabled"] = bool(data.get("dry_run_enabled"))
            result.append(data)
        return result

    def save_shadow_state(
        self,
        runtime_id: str,
        portfolio_id: str,
        *,
        cash: float,
        positions: list[dict[str, Any]],
        last_bar_slot: str = "",
        market_value: float | None = None,
        nav: float | None = None,
        last_quote_at: str = "",
    ) -> None:
        with self._connect() as connection:
            self._write_shadow_state(
                connection,
                runtime_id=runtime_id,
                portfolio_id=portfolio_id,
                cash=cash,
                positions=positions,
                last_bar_slot=last_bar_slot,
                market_value=market_value,
                nav=nav,
                last_quote_at=last_quote_at,
            )

    @staticmethod
    def _write_shadow_state(
        connection: sqlite3.Connection,
        *,
        runtime_id: str,
        portfolio_id: str,
        cash: float,
        positions: list[dict[str, Any]],
        last_bar_slot: str,
        market_value: float | None = None,
        nav: float | None = None,
        last_quote_at: str = "",
    ) -> None:
        total_market_value = float(
            market_value
            if market_value is not None
            else sum(float(item.get("mv") or 0) for item in positions)
        )
        total_nav = float(nav if nav is not None else float(cash) + total_market_value)
        connection.execute(
            """
            INSERT INTO strategy_shadow_state
            (runtime_id, portfolio_id, cash, positions, last_bar_slot,
             market_value, nav, last_quote_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(runtime_id) DO UPDATE SET
                portfolio_id=excluded.portfolio_id,
                cash=excluded.cash,
                positions=excluded.positions,
                last_bar_slot=excluded.last_bar_slot,
                market_value=excluded.market_value,
                nav=excluded.nav,
                last_quote_at=excluded.last_quote_at,
                updated_at=excluded.updated_at
            """,
            (
                runtime_id,
                portfolio_id,
                float(cash),
                _json(positions),
                last_bar_slot,
                total_market_value,
                total_nav,
                last_quote_at,
                datetime.datetime.now().isoformat(timespec="seconds"),
            ),
        )

    def get_shadow_state(self, runtime_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM strategy_shadow_state WHERE runtime_id=?",
                (runtime_id,),
            ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["positions"] = _load_json(data.get("positions"), [])
        return data

    def update_shadow_quotes(
        self,
        runtime_id: str,
        quotes: dict[str, Any],
        *,
        quote_at: datetime.datetime | str | None = None,
    ) -> dict[str, Any] | None:
        """Mark the current shadow holdings to the latest trusted quote batch."""
        state = self.get_shadow_state(runtime_id)
        if state is None:
            return None
        positions = list(state.get("positions") or [])
        changed = False
        for position in positions:
            asset = str(position.get("asset") or "")
            raw = quotes.get(asset)
            if not isinstance(raw, dict):
                continue
            value = raw.get("price", raw.get("lastPrice"))
            try:
                price = float(value or 0)
            except (TypeError, ValueError):
                continue
            if price <= 0:
                continue
            position["mv"] = float(position.get("shares") or 0) * price
            changed = True
        if not changed:
            return state
        market_value = sum(float(item.get("mv") or 0) for item in positions)
        nav = float(state.get("cash") or 0) + market_value
        stamp = (
            quote_at.isoformat(timespec="seconds")
            if isinstance(quote_at, datetime.datetime)
            else str(quote_at or "")
        )
        self.save_shadow_state(
            runtime_id,
            str(state.get("portfolio_id") or ""),
            cash=float(state.get("cash") or 0),
            positions=positions,
            last_bar_slot=str(state.get("last_bar_slot") or ""),
            market_value=market_value,
            nav=nav,
            last_quote_at=stamp,
        )
        state.update(market_value=market_value, nav=nav, last_quote_at=stamp, positions=positions)
        return state

    def save_daily(
        self,
        *,
        runtime_id: str,
        portfolio_id: str,
        day: datetime.date | str,
        source: str,
        nav: float,
        cash: float,
        market_value: float,
        positions: list[dict[str, Any]],
        trades: list[dict[str, Any]] | None = None,
        model_hash: str = "",
        bar_interval: str = "1d",
    ) -> None:
        date_text = day.isoformat() if isinstance(day, datetime.date) else str(day)
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO strategy_tracking_daily
                (runtime_id, portfolio_id, date, source, nav, cash, market_value,
                 positions, trades, model_hash, bar_slot, bar_interval, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(runtime_id, date, source) DO UPDATE SET
                    nav=excluded.nav,
                    cash=excluded.cash,
                    market_value=excluded.market_value,
                    positions=excluded.positions,
                    trades=excluded.trades,
                    model_hash=excluded.model_hash,
                    bar_slot=excluded.bar_slot,
                    bar_interval=excluded.bar_interval,
                    created_at=excluded.created_at
                """,
                (
                    runtime_id,
                    portfolio_id,
                    date_text,
                    source,
                    float(nav),
                    float(cash),
                    float(market_value),
                    _json(positions),
                    _json(trades or []),
                    model_hash,
                    date_text,
                    bar_interval,
                    datetime.datetime.now().isoformat(timespec="seconds"),
                ),
            )

    def list_daily(
        self,
        runtime_id: str | None = None,
        portfolio_id: str | None = None,
        *,
        source: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if runtime_id:
            clauses.append("runtime_id=?")
            params.append(runtime_id)
        if portfolio_id:
            clauses.append("portfolio_id=?")
            params.append(portfolio_id)
        if source:
            clauses.append("source=?")
            params.append(source)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM (SELECT * FROM strategy_tracking_daily {where} "
                "ORDER BY date DESC, source DESC LIMIT ?) ORDER BY date, source",
                params,
            ).fetchall()
        result = []
        for row in rows:
            data = dict(row)
            data["positions"] = _load_json(data.get("positions"), [])
            data["trades"] = _load_json(data.get("trades"), [])
            result.append(data)
        return result

    def latest_daily(self, runtime_id: str, source: str) -> dict[str, Any] | None:
        rows = self.list_daily(runtime_id=runtime_id, source=source, limit=1)
        return rows[-1] if rows else None

    def save_bar(
        self,
        *,
        runtime_id: str,
        portfolio_id: str,
        bar_slot: str,
        bar_interval: str,
        source: str,
        nav: float,
        cash: float,
        market_value: float,
        positions: list[dict[str, Any]],
        trades: list[dict[str, Any]] | None = None,
        model_hash: str = "",
        model_ref: str = "",
        write_once: bool | None = None,
    ) -> None:
        """Persist one closed-bar snapshot without disturbing daily rows."""
        with self._connect() as connection:
            self._write_tracking_bar(
                connection,
                runtime_id=runtime_id,
                portfolio_id=portfolio_id,
                bar_slot=bar_slot,
                bar_interval=bar_interval,
                source=source,
                nav=nav,
                cash=cash,
                market_value=market_value,
                positions=positions,
                trades=trades,
                model_hash=model_hash,
                model_ref=model_ref,
                write_once=source == "actual" if write_once is None else write_once,
            )

    @staticmethod
    def _write_tracking_bar(
        connection: sqlite3.Connection,
        *,
        runtime_id: str,
        portfolio_id: str,
        bar_slot: str,
        bar_interval: str,
        source: str,
        nav: float,
        cash: float,
        market_value: float,
        positions: list[dict[str, Any]],
        trades: list[dict[str, Any]] | None,
        model_hash: str,
        model_ref: str = "",
        write_once: bool = False,
    ) -> None:
        conflict = (
            "DO NOTHING"
            if write_once
            else """DO UPDATE SET
                portfolio_id=excluded.portfolio_id,
                bar_interval=excluded.bar_interval,
                nav=excluded.nav,
                cash=excluded.cash,
                market_value=excluded.market_value,
                positions=excluded.positions,
                trades=excluded.trades,
                model_hash=excluded.model_hash,
                model_ref=excluded.model_ref,
                created_at=excluded.created_at"""
        )
        connection.execute(
            f"""
            INSERT INTO strategy_tracking_bars
            (runtime_id, portfolio_id, bar_slot, bar_interval, source, nav, cash,
             market_value, positions, trades, model_hash, model_ref, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(runtime_id, bar_slot, source) {conflict}
            """,
            (
                runtime_id,
                portfolio_id,
                bar_slot,
                bar_interval,
                source,
                float(nav),
                float(cash),
                float(market_value),
                _json(positions),
                _json(trades or []),
                model_hash,
                model_ref,
                datetime.datetime.now().isoformat(timespec="seconds"),
            ),
        )

    def list_bars(
        self,
        runtime_id: str | None = None,
        portfolio_id: str | None = None,
        *,
        source: str | None = None,
        bar_interval: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """List persisted intraday snapshots in ascending bar order."""
        where, params = self._bar_filter(
            runtime_id,
            portfolio_id,
            source=source,
            bar_interval=bar_interval,
        )
        params.append(limit)
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM ("
                f"SELECT * FROM strategy_tracking_bars {where} "
                "ORDER BY bar_slot DESC LIMIT ?"
                ") ORDER BY bar_slot ASC",
                params,
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            data = dict(row)
            data["positions"] = _load_json(data.get("positions"), [])
            data["trades"] = _load_json(data.get("trades"), [])
            result.append(data)
        return result

    @staticmethod
    def _bar_filter(
        runtime_id: str | None,
        portfolio_id: str | None,
        *,
        source: str | None,
        bar_interval: str | None,
    ) -> tuple[str, list[Any]]:
        values = {
            "runtime_id": runtime_id,
            "portfolio_id": portfolio_id,
            "source": source,
            "bar_interval": bar_interval,
        }
        clauses = [f"{column}=?" for column, value in values.items() if value]
        params = [value for value in values.values() if value]
        return (f"WHERE {' AND '.join(clauses)}" if clauses else "", params)

    def advance_intraday_slot(
        self,
        *,
        runtime_id: str,
        portfolio_id: str,
        bar_slot: str,
        bar_interval: str,
        gap_slots: list[str],
        bars: list[dict[str, Any]],
        shadow_state: dict[str, Any] | None = None,
        processed_intent_ids: list[str] | None = None,
        checkpoint_state: dict[str, str] | None = None,
    ) -> None:
        """Commit bar rows, shadow state, intents and progress atomically."""
        now = datetime.datetime.now().isoformat(timespec="seconds")
        with self._connect() as connection:
            if checkpoint_state:
                from quantide.service.minute_checkpoint import write_checkpoint

                write_checkpoint(connection, runtime_id, "dry_run", checkpoint_state)
            for bar in bars:
                self._write_tracking_bar(
                    connection,
                    runtime_id=runtime_id,
                    portfolio_id=portfolio_id,
                    bar_slot=bar_slot,
                    bar_interval=bar_interval,
                    **bar_fields(bar),
                    write_once=bar["source"] == "actual",
                )
            if shadow_state is not None:
                self._write_shadow_state(
                    connection,
                    runtime_id=runtime_id,
                    portfolio_id=portfolio_id,
                    cash=float(shadow_state.get("cash") or 0),
                    positions=list(shadow_state.get("positions") or []),
                    last_bar_slot=bar_slot,
                )
            for intent_id in processed_intent_ids or []:
                connection.execute(
                    "UPDATE strategy_next_open_intents SET status='processed', processed_at=? "
                    "WHERE intent_id=? AND status IN ('pending', 'processing')",
                    (now, intent_id),
                )
            connection.execute(
                """
                UPDATE strategy_tracking_runs SET
                    bar_interval=?, last_tracking_slot=?, last_tracking_date=?,
                    gap_slots=?, updated_at=?
                WHERE runtime_id=?
                """,
                (
                    bar_interval,
                    bar_slot,
                    bar_slot[:10],
                    _json(gap_slots),
                    now,
                    runtime_id,
                ),
            )

    def enqueue_next_open_intent(
        self,
        *,
        runtime_id: str,
        portfolio_id: str,
        strategy_id: str,
        signal_date: datetime.date,
        target_date: datetime.date,
        method: str,
        args: list[Any] | tuple[Any, ...],
        kwargs: dict[str, Any],
        intent_key: str,
        signal_bar: datetime.datetime | None = None,
        target_bar: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        """Insert an intent once and return the durable row on every retry."""
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO strategy_next_open_intents
                (intent_id, intent_key, runtime_id, portfolio_id, strategy_id,
                 signal_date, target_date, signal_bar, target_bar, method, args, kwargs,
                 status, error, created_at, processed_at)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', ?, '')
                 ON CONFLICT(runtime_id, intent_key) DO NOTHING
                """,
                (
                    uuid.uuid5(uuid.NAMESPACE_URL, f"{runtime_id}:next_open:{intent_key}").hex,
                    intent_key,
                    runtime_id,
                    portfolio_id,
                    strategy_id,
                    signal_date.isoformat(),
                    target_date.isoformat(),
                    self._bar_text(signal_bar),
                    self._bar_text(target_bar),
                    method,
                    _json(list(args)),
                    _json(kwargs),
                    datetime.datetime.now().isoformat(timespec="seconds"),
                ),
            )
            row = connection.execute(
                "SELECT * FROM strategy_next_open_intents WHERE runtime_id=? AND intent_key=?",
                (runtime_id, intent_key),
            ).fetchone()
        if row is None:  # pragma: no cover - protected by the transaction
            raise RuntimeError("无法持久化 next_open intent")
        return self._intent_row(row)

    def list_next_open_intents(
        self,
        *,
        runtime_id: str | None = None,
        target_date: datetime.date | None = None,
        target_bar: datetime.datetime | None = None,
        status: str = "pending",
    ) -> list[dict[str, Any]]:
        clauses = ["status=?"]
        params: list[Any] = [status]
        if runtime_id:
            clauses.append("runtime_id=?")
            params.append(runtime_id)
        if target_date is not None:
            clauses.append("target_date<=?")
            params.append(target_date.isoformat())
        if target_bar is not None:
            clauses.append("target_bar != '' AND target_bar<=?")
            params.append(self._bar_text(target_bar))
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM strategy_next_open_intents WHERE "
                + " AND ".join(clauses)
                + " ORDER BY target_date, created_at, intent_id",
                params,
            ).fetchall()
        return [self._intent_row(row) for row in rows]

    def mark_next_open_intent(self, intent_id: str, *, status: str, error: str = "") -> None:
        processed_at = datetime.datetime.now().isoformat(timespec="seconds")
        with self._connect() as connection:
            connection.execute(
                "UPDATE strategy_next_open_intents SET status=?, error=?, processed_at=? "
                "WHERE intent_id=?",
                (status, error, processed_at, intent_id),
            )

    def claim_next_open_intent(self, intent_id: str) -> dict[str, Any] | None:
        """Atomically reserve a pending intent for one submitter.

        A row left in ``processing`` after a crash is intentionally not
        reclaimed automatically: the external broker may already have
        accepted it, so resubmitting would violate the no-duplicate contract.
        """
        with self._connect() as connection:
            updated = connection.execute(
                "UPDATE strategy_next_open_intents SET status='processing' "
                "WHERE intent_id=? AND status='pending'",
                (intent_id,),
            )
            if updated.rowcount != 1:
                return None
            row = connection.execute(
                "SELECT * FROM strategy_next_open_intents WHERE intent_id=?",
                (intent_id,),
            ).fetchone()
        return self._intent_row(row) if row is not None else None

    @staticmethod
    def _intent_row(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["args"] = _load_json(result.get("args"), [])
        result["kwargs"] = _load_json(result.get("kwargs"), {})
        return result

    # ----------------------------------------------------- close-window claim
    def claim_close_window(
        self, runtime_id: str, trade_day: str, *, slot: str
    ) -> dict[str, Any] | None:
        """Atomically take the close-window claim for one runtime/day.

        The claim is written *before* the strategy can submit, so a restart can
        see that an attempt may have happened.  A row released as ``no_order``
        (a clean return that never touched an order method) may be re-taken for
        an in-window retry.  A row still ``claimed`` after a process restart is
        deliberately not reclaimed: the previous process may already have
        submitted, so the caller must reconcile instead of resubmitting.
        """
        stamp = datetime.datetime.now().isoformat(timespec="seconds")
        with self._connect() as connection:
            inserted = connection.execute(
                "INSERT INTO strategy_close_window_claims "
                "(runtime_id, trade_day, slot, status, order_attempted, detail, "
                " claimed_at, updated_at) "
                "VALUES (?, ?, ?, 'claimed', 0, '', ?, ?) "
                "ON CONFLICT(runtime_id, trade_day) DO NOTHING",
                (runtime_id, trade_day, slot, stamp, stamp),
            ).rowcount
            if not inserted:
                taken = connection.execute(
                    "UPDATE strategy_close_window_claims "
                    "SET status='claimed', slot=?, detail='', claimed_at=?, updated_at=? "
                    "WHERE runtime_id=? AND trade_day=? "
                    "AND status='no_order' AND order_attempted=0",
                    (slot, stamp, stamp, runtime_id, trade_day),
                ).rowcount
                if not taken:
                    return None
            row = connection.execute(
                "SELECT * FROM strategy_close_window_claims WHERE runtime_id=? AND trade_day=?",
                (runtime_id, trade_day),
            ).fetchone()
        return None if row is None else self._close_claim_row(row)

    def get_close_window_claim(self, runtime_id: str, trade_day: str) -> dict[str, Any] | None:
        """Read the durable close-window claim without claiming it."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM strategy_close_window_claims WHERE runtime_id=? AND trade_day=?",
                (runtime_id, trade_day),
            ).fetchone()
        return None if row is None else self._close_claim_row(row)

    def mark_close_window_order_attempt(self, runtime_id: str, trade_day: str) -> bool:
        """Durably record that an order call is about to reach the broker.

        The write happens *before* delegation.  If it cannot be committed the
        caller must not submit: an unrecorded attempt could not be reconciled
        after a crash.
        """
        stamp = datetime.datetime.now().isoformat(timespec="seconds")
        with self._connect() as connection:
            changed = connection.execute(
                "UPDATE strategy_close_window_claims "
                "SET order_attempted=1, updated_at=? "
                "WHERE runtime_id=? AND trade_day=? AND status='claimed'",
                (stamp, runtime_id, trade_day),
            ).rowcount
        return changed > 0

    def finish_close_window(
        self, runtime_id: str, trade_day: str, *, status: str, detail: str = ""
    ) -> bool:
        """Conclude a claimed close window (completed / no_order / reconcile).

        ``no_order`` is the only release that can be re-claimed for an in-window
        retry, so it is accepted *only* from a fresh ``claimed`` row: a
        reconciled or attempted row must never be turned back into a retry.
        """
        if status not in {"completed", "no_order", "needs_reconciliation"}:
            raise ValueError(f"unknown close-window status: {status}")
        if status == "no_order":
            condition = "status='claimed' AND order_attempted=0"
        else:
            condition = "status IN ('claimed', 'no_order', 'needs_reconciliation')"
        stamp = datetime.datetime.now().isoformat(timespec="seconds")
        with self._connect() as connection:
            changed = connection.execute(
                "UPDATE strategy_close_window_claims "
                "SET status=?, detail=?, updated_at=? "
                "WHERE runtime_id=? AND trade_day=? "
                f"AND {condition}",
                (status, detail, stamp, runtime_id, trade_day),
            ).rowcount
        return changed > 0

    @staticmethod
    def _close_claim_row(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["order_attempted"] = bool(result.get("order_attempted"))
        return result

    @staticmethod
    def _bar_text(value: datetime.datetime | None) -> str:
        if value is None:
            return ""
        if not isinstance(value, datetime.datetime):
            raise TypeError("bar identity must be a datetime")
        # Runtime bar boundaries are local, timezone-naive datetimes.  Strip
        # tzinfo so ordering remains lexical and consistent after restart.
        return value.replace(tzinfo=None).isoformat(timespec="seconds")


_tracking_store: TrackingStore | None = None
_tracking_lock = threading.Lock()


def default_tracking_store() -> TrackingStore:
    """Return the app-wide tracking store, opening it on first use (not import)."""
    global _tracking_store
    with _tracking_lock:
        if _tracking_store is None:
            _tracking_store = TrackingStore()
        return _tracking_store


class _DefaultStoreProxy:
    """Import-safe handle for the app-wide tracking store."""

    def __getattr__(self, name: str) -> Any:
        return getattr(default_tracking_store(), name)

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return f"<lazy TrackingStore {default_tracking_store().path}>"


tracking_store: Any = _DefaultStoreProxy()

__all__ = ["TrackingStore", "default_tracking_store", "tracking_store"]
