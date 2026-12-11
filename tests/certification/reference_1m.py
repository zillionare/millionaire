#!/usr/bin/env python
"""Independent reference generator: LightGBM1MStrategy (monthly, 2024-01-02..2024-12-30).

Ported from the RC1 review reference ``ref_lgbm1m.py``.  This file is a
self-contained oracle: it imports no ``quantide`` module, reads no frozen
review artifact and loads no model from disk.  It only reads the controlled
fixture under ``<fixture_root>/controlled/data`` and writes the four comparison
tables into a fresh output directory.

Usage:  python -I -B reference_1m.py <fixture_root> <new_output_dir>

``<fixture_root>`` must contain ``controlled/data`` (calendar.parquet,
bars/daily/*/*/part-0.parquet, limit_price/*/*/part-0.parquet).
``<new_output_dir>`` must be absent or empty; the generator writes exactly
``decisions.csv``, ``training.csv``, ``orders_fills.csv`` and
``daily_ledger.csv`` (nothing else).

Declared contract (unchanged from the RC1 reference):
  * decision at the close of the last trading day of a closed month (exchange
    calendar); 2024-12-30 is not a month end, so the last decision is 2024-11-29
  * monthly bar per asset: open = first session open, close = last session close
  * features for month m (only months <= m): window = last min(n,13) monthly
    closes; momentum = w[-1]/w[0]-1; volatility = sample std (ddof=1) of the
    window's monthly returns; last_return = w[-1]/w[-2]-1; assets with < 2
    closes absent
  * label for signal month m: cross-sectional average rank in [0,1] (ties
    averaged, ascending) of open(m+2)/open(m+1)-1; usable only if month m+2's
    first session <= decision day (purge)
  * training: last train_months=12 label months; rows = (month, asset) with
    features; LightGBM LGBMRegressor(n_estimators=40,max_depth=3,num_leaves=7,
    learning_rate=0.05,min_child_samples=5,subsample_for_bin=200,verbosity=-1,
    n_jobs=1,deterministic=True,force_row_wise=True,random_state=42) on raw
    (momentum, volatility, last_return); retrain when never trained or >= 12
    months elapsed
  * rank: predict on assets sorted by code, order (-score, asset); targets = top 5
  * rebalance: sell all shares of held non-targets; buy targets not held with
    buy_amount(190000); execute next trading day 09:30 at open:
    buy ceil_tick(open*1.001), sell floor_tick(open*0.999), sizing
    floor(190000/(up_limit_exec*(1+0.0001+0.00001))/100)*100, sells before buys
  * fee = max(amt*0.0001,5)+amt*0.00001 (+amt*0.0005 sell);
    equity = cash + sum(shares*close)
"""

from __future__ import annotations

import datetime as dt
import glob
import hashlib
import json
import math
import os
import sys

import numpy as np
import pandas as pd

POOL = [
    "600000.SH",
    "600009.SH",
    "600016.SH",
    "600028.SH",
    "600030.SH",
    "600036.SH",
    "600048.SH",
    "600050.SH",
    "600104.SH",
    "600276.SH",
    "600309.SH",
    "600519.SH",
    "600585.SH",
    "600690.SH",
    "600887.SH",
    "601012.SH",
    "601088.SH",
    "601166.SH",
    "601318.SH",
    "601398.SH",
    "000001.SZ",
    "000002.SZ",
    "000063.SZ",
    "000333.SZ",
    "000338.SZ",
    "000651.SZ",
    "000725.SZ",
    "000858.SZ",
    "002415.SZ",
    "002594.SZ",
]
FEATS = ["momentum", "volatility", "last_return"]
LGB_PARAMS = dict(
    n_estimators=40,
    max_depth=3,
    num_leaves=7,
    learning_rate=0.05,
    min_child_samples=5,
    subsample_for_bin=200,
    verbosity=-1,
    n_jobs=1,
    deterministic=True,
    force_row_wise=True,
    random_state=42,
)
COMM, MINC, STAMP, TRANS, SLIP = 0.0001, 5.0, 0.0005, 0.00001, 0.001
TOP_K, TRAIN_MONTHS, RETRAIN_MONTHS, INVEST = 5, 12, 12, 190000.0
START, END, INIT = dt.date(2024, 1, 2), dt.date(2024, 12, 30), 1_000_000.0


def rp(path):
    """Read parquet; a pandas index stored in the file (e.g. calendar 'date') becomes a column."""
    try:
        df = pd.read_parquet(path)
    except Exception:  # sandbox without pyarrow
        import duckdb

        df = (
            duckdb.connect()
            .execute(f"select * from read_parquet('{path}', hive_partitioning=false)")
            .df()
        )
    if df.index.name is not None or any(n is not None for n in (df.index.names or [])):
        df = df.reset_index()
    return df


def ceil_tick(x):
    return math.ceil(round(x * 100, 6) - 1e-9) / 100


def floor_tick(x):
    return math.floor(round(x * 100, 6) + 1e-9) / 100


def fee(amt, side):
    f = max(amt * COMM, MINC) + amt * TRANS
    return f + amt * STAMP if side == "sell" else f


def load(root):
    base = os.path.join(root, "controlled", "data")
    cal = rp(os.path.join(base, "calendar.parquet"))
    days = sorted(pd.to_datetime(cal.loc[cal.is_open == 1, "date"]).dt.date)
    parts = []
    for pat in ("bars/daily/*/*/part-0.parquet", "limit_price/*/*/part-0.parquet"):
        files = sorted(glob.glob(os.path.join(base, pat)))
        parts.append(pd.concat([rp(f) for f in files], ignore_index=True))
    d, lp = parts
    for x in (d, lp):
        x["date"] = pd.to_datetime(x["date"]).dt.date
    d = (
        d[d.asset.isin(POOL)]
        .drop(columns=["up_limit", "down_limit"])
        .merge(lp, on=["date", "asset"], how="left")
    )
    return d.sort_values(["asset", "date"]).reset_index(drop=True), days


def month_key(x):
    return dt.date(x.year, x.month, 1)


def monthly_bars(d, as_of):
    """Return closed monthly bars up to (and including) the month of ``as_of`` (as_of is a month end)."""
    x = d[d.date <= as_of].copy()
    x["month"] = [month_key(v) for v in x.date]
    g = x.groupby(["asset", "month"], sort=True)
    return g.agg(
        open=("open", "first"),
        close=("close", "last"),
        first_day=("date", "first"),
        last_day=("date", "last"),
    ).reset_index()


def features_at(mb, month):
    out = {}
    for a, grp in mb[mb.month <= month].groupby("asset", sort=True):
        closes = grp.sort_values("month").close.astype(float).tolist()
        if len(closes) < 2:
            continue
        w = closes[-min(len(closes), 13) :]
        rets = [w[i] / w[i - 1] - 1 for i in range(1, len(w)) if w[i - 1]]
        mean = sum(rets) / len(rets) if rets else 0.0
        var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1) if len(rets) > 1 else 0.0
        out[a] = {
            "momentum": w[-1] / w[0] - 1,
            "volatility": var**0.5,
            "last_return": w[-1] / w[-2] - 1 if w[-2] else 0.0,
        }
    return out


def avg_rank(rets):
    order = sorted(rets.items(), key=lambda t: (t[1], t[0]))
    n, i, out = len(order), 0, {}
    while i < n:
        j = i
        while j + 1 < n and order[j + 1][1] == order[i][1]:
            j += 1
        avg = (i + 1 + j + 1) / 2
        for k in range(i, j + 1):
            out[order[k][0]] = (avg - 1) / (n - 1) if n > 1 else 0.5
        i = j + 1
    return out


def labels_at(mb, day):
    months = sorted(mb.month.unique())
    first_day = mb.groupby("month").first_day.min().to_dict()
    lab = {}
    for i, m in enumerate(months):
        if i + 2 >= len(months):
            break
        m1, m2 = months[i + 1], months[i + 2]
        if first_day[m2] > day:  # exit (first open of m+2) must be known by the decision
            break
        o1 = mb[mb.month == m1].set_index("asset").open
        o2 = mb[mb.month == m2].set_index("asset").open
        rets = {a: float(o2[a]) / float(o1[a]) - 1 for a in o1.index if a in o2.index and o1[a] > 0}
        if len(rets) >= 2:
            lab[m] = avg_rank(rets)
    return lab


def main(root, out):
    os.makedirs(out, exist_ok=True)
    d, days = load(root)
    didx = {x: i for i, x in enumerate(days)}
    month_end = {}
    for x in days:
        month_end[month_key(x)] = x
    bar = d.set_index(["date", "asset"])
    cash, pos = INIT, {}
    pending, decisions, orders, ledger, trains = [], [], [], [], []
    model, last_train, prev_eq = None, None, INIT
    for day in [x for x in days if START <= x <= END]:
        for p in pos.values():
            p[1] = p[0]
        for it in sorted(pending, key=lambda t: t["side"] != "sell"):
            b = bar.loc[(day, it["asset"])]
            up, dn, op = float(b.up_limit), float(b.down_limit), float(b.open)
            rec = {
                **it,
                "exec_ts": f"{day} 09:30",
                "exec_open": op,
                "up_limit": up,
                "down_limit": dn,
            }
            if it["side"] == "buy":
                sh = int(it["amount"] / (up * (1 + COMM + TRANS)) // 100) * 100
                px = ceil_tick(op * (1 + SLIP))
                rec["order_shares"] = sh
                if sh <= 0:
                    rec.update(status="no_order", reason="zero lot")
                elif op >= up - 1e-9 or px > up + 1e-9:
                    rec.update(status="rejected", reason="limit up")
                elif sh * px + fee(sh * px, "buy") > cash + 1e-9:
                    rec.update(status="rejected", reason="insufficient cash")
                else:
                    amt = sh * px
                    f = fee(amt, "buy")
                    cash -= amt + f
                    q = pos.setdefault(it["asset"], [0, 0])
                    q[0] += sh
                    rec.update(
                        status="filled",
                        fill_price=px,
                        fill_shares=sh,
                        fill_amount=amt,
                        fee=f,
                        cash_after=cash,
                    )
            else:
                sh = int(it["shares"])
                px = floor_tick(op * (1 - SLIP))
                rec["order_shares"] = sh
                q = pos.get(it["asset"])
                if q is None or sh > q[1]:
                    rec.update(status="rejected", reason="insufficient avail")
                elif op <= dn + 1e-9 or px < dn - 1e-9:
                    rec.update(status="rejected", reason="limit down")
                else:
                    amt = sh * px
                    f = fee(amt, "sell")
                    cash += amt - f
                    q[0] -= sh
                    q[1] -= sh
                    if q[0] == 0:
                        del pos[it["asset"]]
                    rec.update(
                        status="filled",
                        fill_price=px,
                        fill_shares=sh,
                        fill_amount=amt,
                        fee=f,
                        cash_after=cash,
                    )
            orders.append(rec)
        pending = []
        row = {
            "strategy": "LightGBM1MStrategy",
            "date": str(day),
            "slot": "15:00",
            "positions": json.dumps({a: p for a, p in sorted(pos.items())}),
        }
        if month_end.get(month_key(day)) != day:
            row.update(action="no_order", reason="non-decision day (not last trading day of month)")
        else:
            mb = monthly_bars(d, day)
            m = month_key(day)
            elapsed = (
                None
                if last_train is None
                else ((day.year - last_train.year) * 12 + day.month - last_train.month)
            )
            lab = labels_at(mb, day)
            retrain = ""
            if (last_train is None or elapsed >= RETRAIN_MONTHS) and len(lab) >= 2:
                months = sorted(lab)[-TRAIN_MONTHS:]
                rows = []
                for lm in months:
                    fm = features_at(mb, lm)
                    for a, r in lab[lm].items():
                        if a in fm:
                            rows.append({"month": lm, "asset": a, "label": r, **fm[a]})
                X = [[float(r[f]) for f in FEATS] for r in rows]
                y = [float(r["label"]) for r in rows]
                if len(rows) < 20:
                    model = None
                    retrain = f"rows {len(rows)} < 20: production would fall back to RankMean (F12)"
                else:
                    import lightgbm as lgb

                    model = lgb.LGBMRegressor(**LGB_PARAMS)
                    model.fit(X, y, feature_name=list(FEATS))
                last_train = day
                trains.append(
                    {
                        "decision_date": str(day),
                        "label_months": f"{months[0]}..{months[-1]}",
                        "n_label_months": len(months),
                        "rows": len(rows),
                        "assets": len({r["asset"] for r in rows}),
                        "latest_label_exit_month": str(months[-1]),
                        "earliest_input": str(d.date.min()),
                        "latest_input": str(day),
                        "X_sha256": hashlib.sha256(
                            np.array(X, dtype=np.float64).tobytes()
                        ).hexdigest(),
                        "y_sha256": hashlib.sha256(
                            np.array(y, dtype=np.float64).tobytes()
                        ).hexdigest(),
                    }
                )
                retrain = retrain or f"trained on {len(rows)} rows"
            feats = features_at(mb, m)
            assets = sorted(feats)
            if model is None:
                ranked = []
            else:
                Xp = [[feats[a][f] for f in FEATS] for a in assets]
                b = getattr(model, "booster_", None)
                sc = (b.predict(Xp) if b is not None else model.predict(Xp)).astype(float)
                ranked = sorted(zip(assets, sc, strict=True), key=lambda t: (-t[1], t[0]))
            targets = [a for a, _ in ranked[:TOP_K]]
            intents, notes = [], []
            for a in sorted(pos):
                if a not in targets:
                    intents.append({"side": "sell", "asset": a, "shares": pos[a][0]})
                    notes.append(f"{a}:sell {pos[a][0]}")
            for a in targets:
                if a in pos:
                    notes.append(f"{a}:hold")
                else:
                    intents.append({"side": "buy", "asset": a, "amount": INVEST})
                    notes.append(f"{a}:buy 190000")
            for it in intents:
                it.update(signal_ts=f"{day} 15:00", execute_date=str(days[didx[day] + 1]))
            row.update(
                retrain=retrain,
                ranking=";".join(f"{i + 1}:{a}:{s:.12g}" for i, (a, s) in enumerate(ranked)),
                targets=",".join(targets),
                action="orders" if intents else "no_order",
                reason=" | ".join(notes) or "no change",
                features=json.dumps({a: feats[a] for a in assets}),
                intents=json.dumps(
                    [
                        {k: v for k, v in it.items() if k in ("side", "asset", "shares", "amount")}
                        for it in intents
                    ]
                ),
            )
            pending = intents
        decisions.append(row)
        mv = sum(p[0] * float(bar.loc[(day, a), "close"]) for a, p in pos.items())
        eq = cash + mv
        ledger.append(
            {
                "strategy": "LightGBM1MStrategy",
                "date": str(day),
                "cash": cash,
                "market_value": mv,
                "equity": eq,
                "pnl": eq - prev_eq,
                "positions": json.dumps(
                    {
                        a: {
                            "shares": p[0],
                            "avail": p[1],
                            "close": float(bar.loc[(day, a), "close"]),
                        }
                        for a, p in sorted(pos.items())
                    }
                ),
            }
        )
        prev_eq = eq
    for it in pending:
        orders.append({**it, "status": "not_executed", "reason": "execution day outside range"})
    for name, rows in (
        ("decisions.csv", decisions),
        ("orders_fills.csv", orders),
        ("daily_ledger.csv", ledger),
        ("training.csv", trains),
    ):
        pd.DataFrame(rows).to_csv(os.path.join(out, name), index=False, float_format="%.10f")


def _prepare_out(out):
    if os.path.exists(out):
        if not os.path.isdir(out):
            raise SystemExit(f"output path is not a directory: {out}")
        if os.listdir(out):
            raise SystemExit(f"output directory is not empty: {out}")
    else:
        os.makedirs(out)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: reference_1m.py <fixture_root> <new_output_dir>")
    _prepare_out(sys.argv[2])
    main(sys.argv[1], sys.argv[2])
