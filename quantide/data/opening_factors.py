"""Dated, dense Tushare factors, separate from the not-yet-closed daily bars."""

import datetime as dt
import threading
from contextvars import ContextVar
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import polars as pl
from loguru import logger

offline_replay = ContextVar("offline_replay", default=False)


def normalize_factors(frame: Any, day: dt.date) -> dict[str, float]:
    """Accept only unambiguous, positive finite factors for the requested session."""
    if frame is None or not len(frame):
        return {}
    rows = frame if isinstance(frame, pl.DataFrame) else pl.from_pandas(frame)
    rows = rows.select(
        pl.col("asset").cast(pl.String).str.strip_chars(),
        pl.col("date").cast(pl.Date),
        pl.col("adjust").cast(pl.Float64, strict=False),
    ).filter(pl.col("date") == day)
    rows = rows.filter(
        pl.col("asset").is_unique(),
        pl.col("asset") != "",
        pl.col("adjust").is_finite(),
        pl.col("adjust") > 0,
    )
    return dict(rows.select("asset", "adjust").iter_rows())


class OpeningFactors:
    """Keep the last few session maps in memory; swap complete files atomically."""

    def __init__(self) -> None:
        self._root: Path | None = None
        self._cache: dict[dt.date, dict[str, float]] = {}
        self._lock = threading.RLock()

    def connect(self, root: Path) -> None:
        with self._lock:
            self._root = root
            self._cache.clear()

    def read(self, day: dt.date) -> dict[str, float]:
        """Return a session map, never a neighbouring session's values."""
        with self._lock:
            if self._root is None or offline_replay.get():
                return {}
            if day not in self._cache:
                path = self._root / f"{day}.parquet"
                values = {}
                if path.is_file():
                    try:
                        values = normalize_factors(pl.read_parquet(path), day)
                    except Exception:
                        logger.warning("{} 盘前复权缓存损坏，等待重拉", day)
                self._remember(day, values)
            return self._cache[day]

    def _remember(self, day: dt.date, values: dict[str, float]) -> None:
        self._cache[day] = values
        if len(self._cache) > 8:
            del self._cache[next(iter(self._cache))]

    def publish(self, day: dt.date, frame: Any) -> int:
        """Merge partial retries without replacing already consumed factors."""
        values = normalize_factors(frame, day)
        if not values:
            return 0
        with self._lock:
            if self._root is None:
                raise RuntimeError("盘前复权缓存未初始化")
            existing = self.read(day)
            if any(existing[key] != values[key] for key in existing.keys() & values.keys()):
                raise ValueError("盘前复权因子与已发布值不一致")
            updated = existing | values
            if updated == existing:
                return len(updated)
            self._root.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=self._root, delete=False) as temp:
                path = Path(temp.name)
            try:
                pl.DataFrame(
                    {"asset": list(updated), "adjust": list(updated.values())}
                ).with_columns(pl.lit(day).alias("date")).write_parquet(path)
                path.replace(self._root / f"{day}.parquet")
            finally:
                path.unlink(missing_ok=True)
            self._remember(day, updated)
            return len(updated)


opening_factors = OpeningFactors()
