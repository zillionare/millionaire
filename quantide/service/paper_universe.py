"""Pin the closed-session stock pool used by both daily paper decisions."""

from __future__ import annotations

import datetime as dt
import hashlib
from pathlib import Path
from typing import Any

from filelock import FileLock

from quantide.config.paths import get_app_config_dir
from quantide.core.atomic_files import read_json_dict, write_json
from quantide.service.strategy_origin import is_builtin_strategy


def _window(strategy: Any, folder: Path, day: dt.date) -> tuple[dt.date, list[str]]:
    from quantide.strategies.example import _ml_panel

    # A replay can lag several sessions. Never borrow a later window, even
    # when it is the latest file after a restart.
    for path in sorted(folder.glob("????-??-??.json"), reverse=True):
        if path.stem > day.isoformat():
            continue
        anchor = dt.date.fromisoformat(path.stem)
        if day > strategy._universe_window_end(anchor):
            break
        assets = read_json_dict(path).get("assets")
        if not isinstance(assets, list) or not all(isinstance(x, str) for x in assets):
            raise ValueError(f"无法读取 {anchor} 的仿真股票池")
        return anchor, assets

    # Model preparation may already have filled the instance cache using
    # yesterday's bars. Build the first decision pool from the actual close.
    assets = _ml_panel._select_universe_now(strategy, day) or []
    if assets:
        write_json(folder / f"{day}.json", {"assets": assets})
    return day, assets


def prepare_paper_universe(runtime: Any, strategy: Any, day: dt.date) -> None:
    """Share only input symbols. Each instance scores, sizes and submits independently."""
    if (
        getattr(runtime, "mode", None) != "paper"
        or type(strategy).__name__ != "LightGBM1DStrategy"
        or not is_builtin_strategy(type(strategy))
        or strategy.custom_assets
        or strategy.fill_timing != "next_open"
    ):
        return
    key = hashlib.sha256(f"{runtime.runtime_id}|{strategy._model_key}".encode()).hexdigest()
    folder = get_app_config_dir() / "paper-universes" / key
    folder.mkdir(parents=True, exist_ok=True)
    with FileLock(folder / "selection.lock", timeout=30):
        anchor, assets = _window(strategy, folder, day)
    strategy._paper_pool_key = (anchor, tuple(assets))
    strategy._universe_start = anchor
    strategy._universe_end = strategy._universe_window_end(anchor)
    strategy._universe_assets = assets or None
    strategy._live_universe_assets = set(assets)
    strategy._cached_norm_panel = None
