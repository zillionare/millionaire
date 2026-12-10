"""Compare a real daily run with the one approved RC1 baseline (stdlib only)."""

import csv
import json
import math


def same(actual, expected, label):
    if actual != expected:
        raise ValueError(f"{label}: expected {expected!r}, got {actual!r}")


def near(actual, expected, label):
    if not math.isclose(float(actual), float(expected), rel_tol=0, abs_tol=1e-6):
        raise ValueError(f"{label}: expected {expected}, got {actual}")


def rows(root, name):
    with (root / name).open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def fills(expected, actual, label):
    def key(r, time):
        return (r[time][:16].replace("T", " "), r["asset"], r["side"])

    by_key = {key(r, "tm"): r for r in actual}
    by_ref = {key(r, "exec_ts"): r for r in expected}
    same(len(by_key), len(actual), label + " duplicate actual")
    same(len(by_ref), len(expected), label + " duplicate expected")
    same(by_key.keys(), by_ref.keys(), label + " keys")
    for k, r in by_ref.items():
        x = by_key[k]
        same(float(x["shares"]), float(r.get("fill_shares", r.get("shares"))), str(k) + " shares")
        for left, right in [("price", "fill_price"), ("fee", "fee"), ("amount", "fill_amount")]:
            near(x[left], r[right], f"{k} {left}")


def compare(root, actual):
    days, trains = rows(root, "decisions.csv"), rows(root, "training.csv")
    signals = actual["decisions"]
    same(set(signals), {r["date"] for r in days}, "decision dates")
    for r in days:
        day = r["date"]
        x = signals[day]
        p = x["provenance"]
        t = trains[int(r["model_no"]) - 1]
        same(x["cutoff"], r["visible_through"], f"{day} cutoff")
        same(
            x["ranking"], [v.split(":")[1] for v in r["ranking_30"].split(";")], f"{day} full rank"
        )
        same(x["targets"], r["targets"].split(","), f"{day} targets")
        for left, right in [
            ("train_start", "train_start"),
            ("matured_train_end", "train_end_matured"),
            ("exit_end", "exit_end"),
            ("panel_cutoff", "exit_end"),
            ("effective_from", "decision_date"),
            ("fitted_rows", "rows"),
            ("fitted_assets", "assets"),
        ]:
            same(str(p[left]), t[right], f"{day} {left}")
    fills(rows(root, "orders_fills.csv"), actual["fills"], "strategy fills")
    fills(rows(root, "framework_liquidation.csv"), actual["liquidation"], "terminal fills")
    ledger = actual["ledger"]
    reference = rows(root, "daily_ledger.csv")
    same(set(ledger), {r["date"] for r in reference}, "ledger dates")
    for r in reference:
        day = r["date"]
        x = ledger[day]
        for k in ("cash", "market_value", "equity"):
            near(x[k], r[k], f"{day} {k}")
        pos = json.loads(r["positions"])
        same(x["positions"].keys(), pos.keys(), f"{day} positions")
        for asset, expected in pos.items():
            for k in ("shares", "avail"):
                same(x["positions"][asset][k], expected[k], f"{day} {asset} {k}")
    summary = json.loads((root / "summary.json").read_text())
    end = summary["post_liquidation_final"]
    for k in ("cash", "market_value", "equity"):
        near(actual["final"][k], end[k], "final " + k)
    metrics = summary["metrics_post_liquidation"]["from_first_day_240d"]
    ui = actual["metrics"]
    for label, k in [
        ("Total Return", "total_return"),
        ("CAGR", "cagr_252"),
        ("Volatility (ann.)", "volatility_ann_ddof1"),
        ("Max Drawdown", "max_drawdown"),
        ("Sharpe Ratio", "sharpe_ddof1"),
    ]:
        fmt = ".2f" if k == "sharpe_ddof1" else ".2%"
        same(ui["Value." + label], format(metrics[k], fmt), label)
    print(
        f"{len(days)} full rankings and ledgers; {len(trains)} fits; "
        f"{len(actual['fills'])} strategy + {len(actual['liquidation'])} closing fills; 5 metrics."
    )
