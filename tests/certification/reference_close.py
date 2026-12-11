"""Independent terminal liquidation and report metrics for the controlled RC1 scenarios."""

import csv
import json
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path

import numpy as np


def finish_reference(scenario: str, out: Path) -> None:
    """Close available lots, never T+1-locked lots, after the final session's ledger."""
    with (out / "daily_ledger.csv").open(newline="") as stream:
        ledger = list(csv.DictReader(stream))
    last = ledger[-1]
    ml = scenario.startswith("lightgbm_")
    cash, mv = Decimal(last["cash"]), Decimal(last["market_value"])
    records = []
    for asset, position in sorted(json.loads(last["positions"]).items()):
        qty = int(position["avail"])
        if not qty:
            continue
        close = Decimal(str(position["close"]))
        price = (close * (Decimal(".999") if ml else 1)).quantize(
            Decimal(".01"), rounding=ROUND_FLOOR
        )
        amount = price * qty
        fee = max(Decimal(5), amount * Decimal(".0001" if ml else ".0005"))
        if ml:
            fee += amount * Decimal(".00051")
        cash += amount - fee
        mv -= close * qty
        records.append([last["date"] + " 16:00", asset, "sell", qty, price, amount, fee])
    with (out / "framework_liquidation.csv").open("x", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(["exec_ts", "asset", "side", "shares", "fill_price", "fill_amount", "fee"])
        writer.writerows(records)
    equity = np.array([float(row["equity"]) for row in ledger])
    equity[-1] = float(cash + mv)
    returns = equity[1:] / equity[:-1] - 1
    sd = returns.std(ddof=1)
    ratio = equity[-1] / equity[0]
    metrics = {
        "Total Return": f"{ratio - 1:.2%}",
        "CAGR": f"{ratio ** (252 / len(returns)) - 1:.2%}",
        "Volatility (ann.)": f"{sd * np.sqrt(252):.2%}",
        "Sharpe Ratio": f"{returns.mean() / sd * np.sqrt(252):.2f}",
        "Max Drawdown": f"{(equity / np.maximum.accumulate(equity) - 1).min():.2%}",
    }
    summary = {
        "final": {"cash": float(cash), "market_value": float(mv), "equity": float(cash + mv)},
        "metrics": metrics,
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
