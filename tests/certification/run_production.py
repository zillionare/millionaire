"""Production subprocess for the controlled strategy certification CLI."""

import json
import sys
from pathlib import Path

if __name__ == "__main__":
    here = Path(__file__).resolve().parent
    sys.path[:0] = [str(here), str(here.parents[1])]
    scenario, home, scratch = sys.argv[1:]
    out = Path(scratch)
    if scenario == "lightgbm_1d":
        from daily_actual import run

        result = run(Path(home), out)
    else:
        from scenario_actual import run
        from training_observer import observe_training

        events = []
        with observe_training(scenario, events):
            result = run(scenario, Path(home), out)
        result["training_events"] = events
        from quantide.data.sqlite import db

        # A fresh scenario DB has one portfolio. Do not silently drop rejected or
        # duplicate orders merely because they have no corresponding trade.
        result["orders"] = (
            db.orders_all()
            .select("qtoid", "asset", "side", "status", "shares", "filled")
            .to_dicts()
        )
        result["order_fills"] = (
            db.trades_all().select("qtoid", "asset", "side", "shares").to_dicts()
        )
    (out / "actual.json").write_text(json.dumps(result, default=str), encoding="utf-8")
