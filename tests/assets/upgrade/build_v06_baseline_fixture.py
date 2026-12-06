#!/usr/bin/env python3
"""Build the frozen v0.6 storage-v1 baseline fixture deterministically.

The committed fixture under ``tests/assets/upgrade/v06_v1_baseline/`` is a real
paired v1 profile with sanitized business facts. This script rebuilds exactly
that tree into an explicit directory **outside the source checkout** so the
frozen bytes can be re-derived and audited. It never writes into the checkout;
the committed copy is produced by copying the script's output in.

The fixture contains no real account, broker, token or user data: the
administrator password is a documented test-only value, every identifier is
invented, and the manifests carry a fixed non-sensitive ``profile_id``.

Layout (one same-directory paired v1 profile)::

    quantide.db                 # v1 business schema + sanitized facts
    config_manifest.json        # v1 config manifest
    data_manifest.json          # v1 data-layout manifest
    data/calendar.parquet       # minimal declared market data
    data/bars/daily/...         # minimal declared daily bars
    factors/                    # one external factor plugin
    models/<key>/versions/      # one model artifact + metadata
    strategies/strategy_reports.json
    expected.json               # independent expected facts (hashes, rows)

Parquet is written uncompressed without row-group statistics and the SQLite
file uses a fixed page size and journal mode, so rebuilding the fixture twice
produces identical bytes. The model pickle holds a plain fixture dict, never
executable user content.

Usage::

    python build_v06_baseline_fixture.py --output /tmp/v06-fixture
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import pickle
import sqlite3
from pathlib import Path

import polars as pl

from quantide.migrations.baseline import (
    BASELINE_CHECKSUM,
    BASELINE_NAME,
    BASELINE_STATEMENTS,
    BASELINE_VERSION,
)
from quantide.migrations.manifests import build_config_manifest, build_data_manifest

FIXTURE_VERSION = 1
APP_VERSION = "0.6.0"
PROFILE_ID = "profile-00000000000000000000000000000001"
UPDATED_AT = "2026-12-03T00:00:00+09:00"
ADMIN_USERNAME = "review-admin"
ADMIN_PASSWORD = "review-pass"  # test-only, documented in expected.json
# bcrypt(cost=12) of ``review-pass``; fixed so the fixture bytes are stable.
ADMIN_HASH = "$2b$12$mx18uWL6clJx/nlcBFEbYeiBL/XMBZjAWLwbRIWZ8XK0wwDsk5a/i"
MODEL_KEY = "review_key"
MODEL_HASH = "deadbeefcafe0001"
MODEL_REF = f"{MODEL_KEY}/{MODEL_HASH}"
MODEL_WEIGHTS = {"weights": [0.25, 0.5, 0.75], "bias": 0.1}
STRATEGY_ID = "review_strategy"
STRATEGY_FINGERPRINT = "fp-review-0001"

FACTOR_SOURCE = '''"""Fixture-only external factor used by the upgrade acceptance test."""

from quantide.factors.plugins import FactorPlugin

FACTOR_PLUGIN = FactorPlugin(
    factor_id="review_close_open",
    display_name="Review close/open",
    compute=lambda panel: panel["close"] / panel["open"],
    required_columns=("open", "close"),
    formula="close / open",
    principle="fixture-only factor",
    example="close/open",
)
'''

PORTFOLIO = ("review-acct", "sim", "2024-01-02", STRATEGY_ID, "", None, 1)
ORDER = (
    "review-acct",
    "000001.SZ",
    1,
    50.0,
    0,
    "2024-01-02T09:30:00",
    11.25,
    50.0,
    None,
    None,
    56,
    "",
    "o1",
    "",
    "",
)
TRADE = (
    "review-acct",
    "t1",
    "o1",
    None,
    "000001.SZ",
    50.0,
    11.25,
    562.5,
    "2024-01-02T09:31:00",
    1,
    None,
    1.5,
)
POSITION = ("review-acct", "2024-01-02", "000001.SZ", 50.0, 40.0, 11.25, 0.0, 562.5)
ASSET = ("review-acct", "2024-01-02", 1000.0, 440.75, 0.0, 562.5, 1003.25)
STRATEGY_INFO = (
    "strat-1",
    "ReviewStrategy",
    "review_strategy",
    "/fixture/review_strategy.py",
    "fixture strategy",
    "1.0.0",
    "{}",
    "/fixture",
    "2024-01-02T00:00:00",
    "independent",
)
BACKTEST_LOG = (
    "evt-1",
    "review-acct",
    "2024-01-02T15:00:00",
    "info",
    "fixture",
    "backtest finished",
    "",
)

#: Fixture-only non-additive ledger. It is deliberately outside the frozen v1
#: business schema so the v1 shape check keeps passing, while still exercising a
#: real rename + backfill + type normalization inside the migration kernel.
LEDGER_V1 = (
    ("acc-1", "Alice", 100, 1050, "new"),
    ("acc-2", "Bob", 200, 880, "filled"),
    ("acc-3", "Carol", 50, 1500, "filled"),
)
LEDGER_V2 = (
    # id, label, quantity, unit_price_cents, status, status_code, gross_cents
    ("acc-1", "Alice", 100, 1050, "new", 0, 105000),
    ("acc-2", "Bob", 200, 880, "filled", 1, 176000),
    ("acc-3", "Carol", 50, 1500, "filled", 1, 75000),
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _write_market_data(root: Path) -> None:
    """Write the minimal data-layout parquet the v1 manifest declares.

    Uncompressed Parquet without row-group statistics is byte-stable for the
    same frame, so the committed fixture can be re-derived exactly.
    """
    data = root / "data"
    calendar = data / "calendar.parquet"
    calendar.parent.mkdir(parents=True)
    pl.DataFrame(
        {
            "is_open": [0, 1, 1, 1],
            "prev": [
                dt.date(2023, 12, 29),
                dt.date(2024, 1, 1),
                dt.date(2024, 1, 2),
                dt.date(2024, 1, 3),
            ],
            "date": [
                dt.date(2024, 1, 1),
                dt.date(2024, 1, 2),
                dt.date(2024, 1, 3),
                dt.date(2024, 1, 4),
            ],
        },
        schema={"is_open": pl.Int64, "prev": pl.Date, "date": pl.Date},
    ).write_parquet(calendar, compression="uncompressed", statistics=False)
    bars = data / "bars" / "daily" / "partition_key_year=2024"
    bars.mkdir(parents=True)
    pl.DataFrame(
        {
            "date": [dt.datetime(2024, 1, 2)],
            "asset": ["000001.SZ"],
            "open": [11.0],
            "high": [11.5],
            "low": [10.9],
            "close": [11.25],
            "volume": [100_000.0],
            "amount": [1_125_000.0],
            "adjust": [1.0],
            "st": [False],
            "up_limit": [12.1],
            "down_limit": [9.9],
        },
        schema={
            "date": pl.Datetime("ms"),
            "asset": pl.String,
            "open": pl.Float64,
            "high": pl.Float64,
            "low": pl.Float64,
            "close": pl.Float64,
            "volume": pl.Float64,
            "amount": pl.Float64,
            "adjust": pl.Float64,
            "st": pl.Boolean,
            "up_limit": pl.Float64,
            "down_limit": pl.Float64,
        },
    ).write_parquet(bars / "part-0.parquet", compression="uncompressed", statistics=False)


def _build_database(path: Path) -> None:
    connection = sqlite3.connect(str(path), isolation_level=None)
    try:
        connection.execute("PRAGMA journal_mode = DELETE")
        connection.execute("PRAGMA page_size = 4096")
        connection.execute("BEGIN IMMEDIATE")
        for statement in BASELINE_STATEMENTS:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO schema_migrations "
            "(version, name, checksum, applied_at, app_version) "
            "VALUES (?, ?, ?, ?, ?)",
            (BASELINE_VERSION, BASELINE_NAME, BASELINE_CHECKSUM, UPDATED_AT, APP_VERSION),
        )
        connection.execute(
            "INSERT INTO app_state "
            "(id, init_completed, init_step, app_home, runtime_mode, created_at, updated_at) "
            "VALUES (1, 1, 7, '', 'paper', ?, ?)",
            (UPDATED_AT, UPDATED_AT),
        )
        connection.execute(
            "INSERT INTO portfolios "
            "(portfolio_id, kind, start, name, info, end, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            PORTFOLIO,
        )
        connection.execute(
            "INSERT INTO orders "
            "(portfolio_id, asset, side, shares, bid_type, tm, price, filled, "
            "foid, cid, status, status_msg, qtoid, error, extra) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ORDER,
        )
        connection.execute(
            "INSERT INTO trades "
            "(portfolio_id, tid, qtoid, foid, asset, shares, price, amount, tm, "
            "side, cid, fee) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            TRADE,
        )
        connection.execute(
            "INSERT INTO positions "
            "(portfolio_id, dt, asset, shares, avail, price, profit, mv) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            POSITION,
        )
        connection.execute(
            "INSERT INTO assets "
            "(portfolio_id, dt, principal, cash, frozen_cash, market_value, total) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ASSET,
        )
        connection.execute(
            "INSERT INTO strategy_info "
            "(id, name, module_path, file_path, description, version, params, "
            "scan_dir, scanned_at, strategy_type) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            STRATEGY_INFO,
        )
        connection.execute(
            "INSERT INTO backtest_logs "
            "(event_id, portfolio_id, dt, level, source, message, extra) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            BACKTEST_LOG,
        )
        connection.execute(
            "CREATE TABLE [user] ("
            "id INTEGER PRIMARY KEY, username TEXT, email TEXT, password TEXT, "
            "role TEXT, created_at TEXT, last_login TEXT, active INTEGER)"
        )
        connection.execute(
            "INSERT INTO [user] "
            "(id, username, email, password, role, created_at, last_login, active) "
            "VALUES (1, ?, ?, ?, 'admin', ?, NULL, 1)",
            (ADMIN_USERNAME, "review@example.invalid", ADMIN_HASH, UPDATED_AT),
        )
        connection.execute(
            "CREATE TABLE review_ledger ("
            "id TEXT PRIMARY KEY, display_name TEXT NOT NULL, "
            "quantity INTEGER NOT NULL, unit_price_cents INTEGER NOT NULL, "
            "status TEXT NOT NULL)"
        )
        connection.executemany(
            "INSERT INTO review_ledger "
            "(id, display_name, quantity, unit_price_cents, status) "
            "VALUES (?, ?, ?, ?, ?)",
            LEDGER_V1,
        )
        connection.execute(f"PRAGMA user_version = {BASELINE_VERSION}")
        connection.execute("COMMIT")
    finally:
        connection.close()


def _write_model(root: Path) -> None:
    version = root / MODEL_KEY / "versions"
    version.mkdir(parents=True)
    (version / f"{MODEL_HASH}.pkl").write_bytes(pickle.dumps(MODEL_WEIGHTS, protocol=4))
    _write_json(
        version / f"{MODEL_HASH}.json",
        {
            "model_key": MODEL_KEY,
            "strategy_name": STRATEGY_ID,
            "config_hash": "cfg-review-0001",
            "train_end": "2024-01-01",
            "effective_from": "2024-01-02",
            "engine": "fixture",
            "feature_version": "1",
            "pipeline_version": "1",
            "model_hash": MODEL_HASH,
            "data_fingerprint": "data-review-0001",
            "metrics": {"accuracy": 0.5},
            "created_at": UPDATED_AT,
            "extra": {"artifact_hash": MODEL_HASH, "model_ref": MODEL_REF},
        },
    )


def _report_entry() -> dict[str, object]:
    return {
        "run_id": "run-review-0001",
        "strategy_id": STRATEGY_ID,
        "preset_id": None,
        "start": "2024-01-01",
        "end": "2024-01-31",
        "fingerprint": STRATEGY_FINGERPRINT,
        "status": "PASS",
        "checks": [
            {
                "check_id": "S1.contract",
                "required": True,
                "status": "PASS",
                "message": "",
                "first_difference": None,
                "details": {},
            }
        ],
        "first_difference": None,
        "generated_at": UPDATED_AT,
        "data_hash": "sample:review-0001",
    }


def build(output: Path) -> dict[str, object]:
    """Write the complete fixture tree and return its expected-fact payload."""
    output.mkdir(parents=True, exist_ok=False)
    database = output / "quantide.db"
    _build_database(database)
    _write_market_data(output)
    _write_json(
        output / "config_manifest.json",
        build_config_manifest(
            app_version=APP_VERSION, updated_at=UPDATED_AT, profile_id=PROFILE_ID
        ),
    )
    _write_json(
        output / "data_manifest.json",
        build_data_manifest(app_version=APP_VERSION, updated_at=UPDATED_AT, profile_id=PROFILE_ID),
    )
    (output / "factors").mkdir()
    (output / "factors" / "review_close_open.py").write_text(FACTOR_SOURCE, encoding="utf-8")
    _write_model(output / "models")
    (output / "strategies").mkdir()
    entry = _report_entry()
    _write_json(
        output / "strategies" / "strategy_reports.json",
        {
            "schema_version": "1.0",
            "reports": {f"{STRATEGY_ID}|-|2024-01-01|2024-01-31": entry},
            "by_fingerprint": {STRATEGY_FINGERPRINT: entry},
        },
    )
    return {
        "fixture_version": FIXTURE_VERSION,
        "app_version": APP_VERSION,
        "profile_id": PROFILE_ID,
        "database_sha256": _sha256(database),
        "config_manifest_sha256": _sha256(output / "config_manifest.json"),
        "data_manifest_sha256": _sha256(output / "data_manifest.json"),
        "factor_sha256": _sha256(output / "factors" / "review_close_open.py"),
        "calendar_sha256": _sha256(output / "data" / "calendar.parquet"),
        "daily_bars_sha256": _sha256(
            output / "data" / "bars" / "daily" / "partition_key_year=2024" / "part-0.parquet"
        ),
        "model_ref": MODEL_REF,
        "model_weights": MODEL_WEIGHTS,
        "strategy_id": STRATEGY_ID,
        "strategy_fingerprint": STRATEGY_FINGERPRINT,
        "admin": {
            "username": ADMIN_USERNAME,
            "password": ADMIN_PASSWORD,
            "role": "admin",
        },
        "migration_history_v1": [
            [BASELINE_VERSION, BASELINE_NAME, BASELINE_CHECKSUM, UPDATED_AT, APP_VERSION]
        ],
        "portfolio": list(PORTFOLIO),
        "order": list(ORDER),
        "trade": list(TRADE),
        "position": list(POSITION),
        "asset": list(ASSET),
        "strategy_info": list(STRATEGY_INFO),
        "backtest_log": list(BACKTEST_LOG),
        "ledger_v1": [list(row) for row in LEDGER_V1],
        "ledger_v2": [list(row) for row in LEDGER_V2],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    expected = build(args.output.resolve())
    _write_json(args.output / "expected.json", expected)
    print(json.dumps(expected, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
