"""Independent 30m model checkpoints, not shared with backtests or the daily model store."""

import datetime as dt
import hashlib
import json
import sqlite3
from types import SimpleNamespace
from typing import Any

from quantide.service.strategy_tracking import TrackingStore

_SCHEMA = """CREATE TABLE IF NOT EXISTS minute_rank_checkpoint (
    runtime_id TEXT NOT NULL, source TEXT NOT NULL, trained TEXT NOT NULL,
    signature TEXT NOT NULL, metadata TEXT NOT NULL, booster TEXT NOT NULL,
    PRIMARY KEY (runtime_id, source))"""


def _signature(strategy: Any) -> str:
    spec = [
        strategy.VERSION,
        strategy.pool,
        strategy.feature_ids,
        strategy.train_window_bars,
        strategy.min_history_bars,
        strategy.embargo_bars,
        strategy.retrain_bars,
    ]
    return hashlib.sha256(json.dumps(spec).encode()).hexdigest()


def checkpoint(strategy: Any) -> dict[str, str] | None:
    """Capture native tree text and the last successful training boundary, never pickle."""
    model = getattr(strategy, "_model", None)
    trained = getattr(strategy, "_last_retrain_slot", None)
    if trained is None or model is None:
        return None
    from quantide.strategies.example._ml_intraday import MinuteRankModel

    if not isinstance(model, MinuteRankModel) or not model.ready:
        return None
    return {
        "trained": trained.isoformat(),
        "signature": _signature(strategy),
        "metadata": json.dumps(model.provenance()),
        "booster": model._model.booster_.model_to_string(),
    }


def model_digest(state: dict[str, str] | None, fallback: str = "") -> str:
    """Use the fitted tree digest, not the daily model metadata or a synthetic ID."""
    return str(json.loads(state["metadata"])["model_digest"]) if state else fallback


def save_checkpoint(store: TrackingStore, rid: str, source: str, state: dict[str, str]) -> None:
    with store._connect() as conn:
        write_checkpoint(conn, rid, source, state)


def write_checkpoint(
    conn: sqlite3.Connection, rid: str, source: str, state: dict[str, str]
) -> None:
    """Stage model and ledger progress on the same SQLite connection."""
    conn.execute(_SCHEMA)
    conn.execute(
        """INSERT INTO minute_rank_checkpoint VALUES
                 (:rid,:source,:trained,:signature,:metadata,:booster)
                 ON CONFLICT(runtime_id,source) DO UPDATE SET trained=excluded.trained,
                 signature=excluded.signature,metadata=excluded.metadata,booster=excluded.booster
                 WHERE excluded.trained >= minute_rank_checkpoint.trained""",
        dict(state, rid=rid, source=source),
    )


def restore_checkpoint(
    store: TrackingStore, rid: str, source: str, strategy: Any, boundary: dt.datetime
) -> None:
    """Only restore a compatible model trained no later than the requested decision."""
    if not hasattr(strategy, "_last_retrain_slot") or getattr(strategy, "_model", None) is not None:
        return
    from quantide.service.backtest_options import accepts_trusted_paper_plan

    # Discovery can reload the module while a running session retains the
    # original class. Use the same built-in provenance as paper admission.
    if not accepts_trusted_paper_plan(type(strategy)):
        return
    with store._connect() as conn:
        conn.execute(_SCHEMA)
        row = conn.execute(
            "SELECT * FROM minute_rank_checkpoint WHERE runtime_id=? AND source=?", (rid, source)
        ).fetchone()
    if not row or row["signature"] != _signature(strategy):
        return
    trained = dt.datetime.fromisoformat(row["trained"])
    if trained > boundary:
        return
    from lightgbm import Booster

    from quantide.strategies.example._ml_intraday import MinuteRankModel

    meta = json.loads(row["metadata"])
    if hashlib.sha256(row["booster"].encode()).hexdigest() != meta["model_digest"]:
        raise ValueError("30m 模型检查点校验失败")
    booster = Booster(model_str=row["booster"])
    if booster.feature_name() != [b.model_column for b in strategy._bindings]:
        raise ValueError("30m 检查点特征不一致")
    strategy._model = MinuteRankModel(
        feature_ids=tuple(booster.feature_name()),
        bindings=strategy._bindings,
        fitted_rows=meta["fitted_rows"],
        train_start=meta["train_start"],
        train_end=meta["train_end"],
        embargo_bars=meta["embargo_bars"],
        _model=SimpleNamespace(booster_=booster),
    )
    strategy._last_retrain_slot = trained
