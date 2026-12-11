"""Behavioral checks for the five non-daily-ML controlled RC1 scenarios."""

import json

from daily_compare import fills, near, rows, same


def _intent(intent):
    side = intent["side"]
    amount = intent.get("amount", intent.get("budget")) if side == "buy" else intent["shares"]
    return side, intent["asset"], float(amount)


def _decisions(scenario, golden, actual):
    want = {
        r["date"] + " " + r["slot"]: r for r in golden if not r["reason"].startswith("non-decision")
    }
    same(set(actual), set(want), "decision slots")
    for key, r in want.items():
        got = actual[key]
        intents = json.loads(r["intents"] or "[]")
        expected = [_intent(v) for v in intents]
        seen = [_intent(v) for v in got["intents"]]
        if scenario == "lightgbm_1m":
            # Monthly intents are persisted by asset for the next open, not FIFO.
            # Require the sell/buy phases, every asset and size, not enumeration
            # order of independent same-side records created at the same close.
            same([v[0] for v in seen], [v[0] for v in expected], key + " phases")
            expected.sort()
            seen.sort()
        same(len(seen), len(expected), key + " intention count")
        for a, e in zip(seen, expected, strict=True):
            same(a[:2], e[:2], key + " intention")
            near(a[2], e[2], key + " order size")
        if scenario.startswith("lightgbm_"):
            same(
                got["ranking"],
                [v.split(":")[1] for v in r["ranking"].split(";")],
                key + " full ranking",
            )
            same(got["targets"], r["targets"].split(","), key + " targets")
            same(got["status"], "ready", key + " model status")
            cutoff = str(got["cutoff"]).replace("T", " ")
            same(
                cutoff[:16] if scenario == "lightgbm_30m" else cutoff,
                key if scenario == "lightgbm_30m" else r["date"],
                key + " cutoff",
            )
        elif scenario == "rule_30m":
            same(got["signal"], r["signal"], key + " raw crossover")
        elif scenario == "rule_rotation":
            same(set(got["targets"]), set(r["target"].split(",")), key + " rotation targets")


def _ledger(golden, actual, summary, post_final):
    same(set(actual), {r["date"] for r in golden}, "daily ledger dates")
    for r in golden:
        date = r["date"]
        a = actual[date]
        pos = json.loads(r["positions"])
        expected = r
        if post_final and date == golden[-1]["date"]:
            expected = summary["final"]
            pos = {
                asset: {"shares": v["shares"] - v["avail"], "avail": 0}
                for asset, v in pos.items()
                if v["shares"] > v["avail"]
            }
        for field in ("cash", "equity", "market_value"):
            near(a[field], expected[field], date + " " + field)
        same(set(a["positions"]), set(pos), date + " held assets")
        for asset, v in pos.items():
            for f in ("shares", "avail"):
                same(a["positions"][asset][f], v[f], f"{date} {asset} {f}")


def _orders(actual):
    # All orders in these five controlled scenarios fill exactly once. Check
    # linkage as well as fills so an extra rejected/pending order cannot hide.
    trades = {r["qtoid"]: r for r in actual["order_fills"]}
    orders = {r["qtoid"]: r for r in actual["orders"]}
    same(len(trades), len(actual["fills"]) + len(actual["liquidation"]), "paired trade IDs")
    same(len(orders), len(actual["orders"]), "duplicate order IDs")
    same(orders.keys(), trades.keys(), "orders with matching fills")
    for key, order in orders.items():
        trade = trades[key]
        same(order["status"], 56, f"{key} filled status")
        for field in ("asset", "side", "shares"):
            same(order[field], trade[field], f"{key} {field}")
        same(order["filled"], trade["shares"], f"{key} filled quantity")


def compare_scenario(scenario, root, actual):
    _orders(actual)
    decisions = rows(root, "decisions.csv")
    _decisions(scenario, decisions, actual["decisions"])
    if scenario.startswith("lightgbm_"):
        expected_fits = rows(root, "training.csv")
        events = actual["training_events"]
        same(len(events), len(expected_fits), "training count")
        for event, ref in zip(events, expected_fits, strict=True):
            monthly = scenario == "lightgbm_1m"
            start, end = (
                ref["label_months"].split("..")
                if monthly
                else (ref["train_start"], ref["train_end"])
            )
            for k, v in [
                ("start", start),
                ("end", end),
                ("rows", int(ref["rows"])),
                ("assets", int(ref["assets"])),
                ("periods", int(ref["n_label_months" if monthly else "distinct_slots"])),
            ]:
                same(event[k], v, f"{scenario} training {k}")
            if not monthly:
                same(event["embargo"], 1, "training embargo")
    trades = rows(root, "orders_fills.csv")
    fills([r for r in trades if r["status"] == "filled"], actual["fills"], "strategy fills")
    fills(rows(root, "framework_liquidation.csv"), actual["liquidation"], "terminal fills")
    summary = json.loads((root / "summary.json").read_text())
    ledger = rows(root, "daily_ledger.csv")
    _ledger(ledger, actual["ledger"], summary, actual["ledger_post_final"])
    for k, v in summary["final"].items():
        near(actual["final"][k], v, "final " + k)
    for k, v in summary["metrics"].items():
        same(actual["metrics"]["Value." + k], v, k)
    print(
        f"{scenario}: {len(decisions)} reference decision slots/days; {len(actual['fills'])} strategy "
        f"+ {len(actual['liquidation'])} terminal fills; {len(ledger)} daily ledgers; 5 metrics."
    )
