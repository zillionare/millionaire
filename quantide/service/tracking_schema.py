"""SQLite schema for strategy tracking."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS strategy_tracking_daily (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    runtime_id TEXT NOT NULL,
    portfolio_id TEXT NOT NULL,
    date TEXT NOT NULL,
    source TEXT NOT NULL,
    nav REAL NOT NULL DEFAULT 0,
    cash REAL NOT NULL DEFAULT 0,
    raw_cash REAL,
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
CREATE TABLE IF NOT EXISTS strategy_shadow_open_basis (
    runtime_id TEXT PRIMARY KEY,
    trade_date TEXT NOT NULL,
    cash REAL NOT NULL,
    positions TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS strategy_shadow_open_snapshots (
    runtime_id TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    state TEXT NOT NULL,
    PRIMARY KEY (runtime_id, trade_date)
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
