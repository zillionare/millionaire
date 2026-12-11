#!/usr/bin/env python
"""Independent reference generator: LightGBM30mStrategy (2024-11-11..2024-11-22).

Ported from the RC1 review reference ``ref_lgbm30m.py`` with the two
corrections established by the 30m diagnostic:

  1. minute VWAP deviation uses the stored amount/volume unit ratio:
     ``vwap = ca * 10.0 / cv`` (raw stored units, not a plain amount/volume ratio)
  2. the training embargo is strict: a row is usable only when
     ``exit_ts < T`` (the exit bar must close before the decision slot)

Only the declared budget branch is generated: ``budget =
min(invest_amount=100000, cash*0.98/empty)``.  The exploratory ``code``
variant, the model dumps, the replay panel and the manifest are not produced.

This file is a self-contained oracle: it imports no ``quantide`` module, reads
no frozen review artifact and loads no model from disk.  It only reads the
controlled fixture under ``<fixture_root>/controlled/data`` and writes four
tables into a fresh output directory.

Usage:  python -I -B reference_30m.py <fixture_root> <new_output_dir>

``<fixture_root>`` must contain ``controlled/data`` (calendar.parquet,
bars/minute30/*/part-0.parquet, bars/daily/*/*/part-0.parquet,
limit_price/*/*/part-0.parquet).  ``<new_output_dir>`` must be absent or empty;
the generator writes exactly ``decisions.csv``, ``training.csv``,
``orders_fills.csv`` and ``daily_ledger.csv`` (nothing else).

Declared contract (unchanged from the RC1 reference):
  * minute factors: open_return = close/first open of session - 1;
    vwap_dev = close/(cum amount*10/cum volume) - 1; volume_ratio =
    volume/mean(previous 8 volumes), 8 required; realized_vol = sample std of
    the session's log returns excluding the session's first bar, >=2 returns;
    limit_distance = (up_limit - close)/close, up_limit = that day's daily limit
  * daily factors: ret_5d = close/close[5] - 1; MA20 with 20 obs;
    vol_ratio_5_20 = mean amount 5 / mean amount 20; value of trading day d-1
    feeds every slot of d
  * standardisation: per-slot cross-section, mean/std(ddof=1) over non-null,
    clip mean+-3std, z=(clip-mean)/(std+1e-6), null->0
  * label: entry = next bar open; exit = first-bar open of the trading day
    after the entry day; purge: exit bar close-label < decision slot; drop rows
    with any *_d1 null/non-finite; then the last 480 distinct matured slots,
    every eligible asset kept
  * model: LGBMRegressor(n_estimators=60,max_depth=4,num_leaves=15,
    learning_rate=0.05,subsample_for_bin=5000,verbosity=-1,n_jobs=1,
    deterministic=True,force_row_wise=True,random_state=42); X = 10 *_z
    columns, minute factors first then daily, null->0; retrain when model
    missing or >=40 decision bars (trading-session slot ordinals) since last
    training
  * ranking: score desc, asset asc; targets = top 3; sell sellable (avail)
    non-targets; buy best-ranked non-held names into empty slots
  * budget (declared): min(invest_amount=100000, cash*0.98/empty); skip when
    budget <= 500
  * execution next_open: order executes at the open of the next 30m bar of the
    same asset (11:30 -> 13:30 bar opening 13:00; 15:00 -> next day's 10:00 bar
    opening 09:30); sizing
    floor(budget/(up_limit_exec_day*(1+commission+transfer))/100)*100;
    buy fill ceil_tick(open*1.001), sell fill floor_tick(open*0.999);
    reject buy if open>=up_limit or fill>up_limit; reject sell if
    open<=down_limit; fee = max(amt*0.0001,5)+amt*0.00001 (+amt*0.0005 sell);
    T+1 by trading day
  * day-end equity = cash + sum(shares * raw daily close)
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
SLOTS = ["10:00", "10:30", "11:00", "11:30", "13:30", "14:00", "14:30", "15:00"]
BAR_OPEN = {
    "10:00": "09:30",
    "10:30": "10:00",
    "11:00": "10:30",
    "11:30": "11:00",
    "13:30": "13:00",
    "14:00": "13:30",
    "14:30": "14:00",
    "15:00": "14:30",
}
MIN_F = [
    "m30_open_return",
    "m30_vwap_dev",
    "m30_volume_ratio",
    "m30_realized_vol",
    "m30_limit_distance",
]
D_F = ["rev_5d_shrink_vol", "ma20_slope", "intraday_ret", "overnight_gap", "vol_ratio_5_20"]
D1 = [f"{f}_d1" for f in D_F]
RAW = MIN_F + D1
ZC = [f"{c}_z" for c in RAW]
LGB_PARAMS = dict(
    n_estimators=60,
    max_depth=4,
    num_leaves=15,
    learning_rate=0.05,
    subsample_for_bin=5000,
    verbosity=-1,
    n_jobs=1,
    deterministic=True,
    force_row_wise=True,
    random_state=42,
)
COMM, MINC, STAMP, TRANS, SLIP = 0.0001, 5.0, 0.0005, 0.00001, 0.001
TOP_K, TRAIN_BARS, RETRAIN_BARS, INVEST = 3, 480, 40, 100000.0
START, END, INIT = dt.date(2024, 11, 11), dt.date(2024, 11, 22), 1_000_000.0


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


def rglob(base, pattern):
    files = sorted(glob.glob(os.path.join(base, pattern)))
    return pd.concat([rp(f) for f in files], ignore_index=True)


def ceil_tick(x):
    return math.ceil(round(x * 100, 6) - 1e-9) / 100


def floor_tick(x):
    return math.floor(round(x * 100, 6) + 1e-9) / 100


def fee(amt, side):
    f = max(amt * COMM, MINC) + amt * TRANS
    return f + amt * STAMP if side == "sell" else f


# ------------------------------------------------------------------ panel
def build_panel(root):
    base = os.path.join(root, "controlled", "data")
    cal = rp(os.path.join(base, "calendar.parquet"))
    days = sorted(pd.to_datetime(cal.loc[cal.is_open == 1, "date"]).dt.date)
    didx = {d: i for i, d in enumerate(days)}
    m = rglob(base, "bars/minute30/*/part-0.parquet")
    d = rglob(base, "bars/daily/*/*/part-0.parquet")
    lp = rglob(base, "limit_price/*/*/part-0.parquet")
    lp["date"] = pd.to_datetime(lp["date"]).dt.date
    m = m[m.asset.isin(POOL)].copy()
    m["ts"] = pd.to_datetime(m["date"])
    m["day"] = m.ts.dt.date
    m["slot"] = m.ts.dt.strftime("%H:%M")
    m = m.drop(columns=["date"]).merge(
        lp.rename(columns={"date": "day"}), on=["day", "asset"], how="left"
    )
    m = m.sort_values(["asset", "ts"]).reset_index(drop=True)
    ses = ["asset", "day"]
    gs = m.groupby(ses, sort=False)
    ga = m.groupby("asset", sort=False)
    m["m30_open_return"] = m.close / gs.open.transform("first") - 1
    cv, ca = gs.volume.cumsum(), gs.amount.cumsum()
    # Correction 1: VWAP deviation in raw stored amount/volume units.
    vwap = (ca * 10.0 / cv).where(cv > 0)
    m["m30_vwap_dev"] = (m.close / vwap - 1).where(vwap.notna() & (vwap != 0))
    vbase = ga.volume.transform(lambda s: s.shift(1).rolling(8, min_periods=8).mean())
    m["m30_volume_ratio"] = (m.volume / vbase).where(vbase > 0)
    r = np.log(m.close / ga.close.shift(1))
    r[gs.cumcount() == 0] = np.nan
    m["_r"] = r
    m["m30_realized_vol"] = m.groupby(ses, sort=False)["_r"].transform(
        lambda s: s.expanding(min_periods=2).std(ddof=1)
    )
    m["m30_limit_distance"] = ((m.up_limit - m.close) / m.close).where(m.up_limit > 0)

    d["date"] = pd.to_datetime(d["date"]).dt.date
    d = d[d.asset.isin(POOL)].sort_values(["asset", "date"]).reset_index(drop=True)
    g = d.groupby("asset", sort=False)
    d["intraday_ret"] = d.close / d.open - 1
    d["overnight_gap"] = d.open / g.close.shift(1) - 1
    ma20 = g.close.transform(lambda s: s.rolling(20, min_periods=20).mean())
    d["ma20_slope"] = ma20 / ma20.groupby(d.asset).shift(5) - 1
    a5 = g.amount.transform(lambda s: s.rolling(5, min_periods=5).mean())
    a20 = g.amount.transform(lambda s: s.rolling(20, min_periods=20).mean())
    d["vol_ratio_5_20"] = a5 / a20
    d["rev_5d_shrink_vol"] = -(d.close / g.close.shift(5) - 1) / (d.vol_ratio_5_20 + 0.5)
    m["source_day"] = [days[didx[x] - 1] for x in m.day]
    dd = d[["date", "asset", *D_F]].rename(
        columns={"date": "source_day", **{f: f"{f}_d1" for f in D_F}}
    )
    m = m.merge(dd, on=["source_day", "asset"], how="left")

    # labels (per asset, own bar sequence)
    m = m.sort_values(["asset", "ts"]).reset_index(drop=True)
    ga = m.groupby("asset", sort=False)
    m["entry_ts"] = ga.ts.shift(-1)
    m["entry_open"] = ga.open.shift(-1)
    first = (
        m.groupby(["asset", "day"], sort=False)
        .agg(f_ts=("ts", "first"), f_open=("open", "first"))
        .reset_index()
    )
    nxt = {x: days[i + 1] for i, x in enumerate(days[:-1])}
    m["exit_day"] = [nxt.get(e.date()) if pd.notna(e) else None for e in m.entry_ts]
    m = m.merge(
        first.rename(columns={"day": "exit_day", "f_ts": "exit_ts", "f_open": "exit_open"}),
        on=["asset", "exit_day"],
        how="left",
    )
    m["label"] = m.exit_open / m.entry_open - 1

    # per-slot cross-sectional standardisation
    for c in RAW:
        x = m[c].astype(float)
        grp = x.groupby(m.ts)
        mu, sd = grp.transform("mean"), grp.transform("std").fillna(0.0)
        z = ((x.clip(mu - 3 * sd, mu + 3 * sd) - mu) / (sd + 1e-6)).fillna(0.0)
        m[f"{c}_z"] = z
    m = m.sort_values(["ts", "asset"]).reset_index(drop=True)
    daily = d.set_index(["date", "asset"])
    lim = lp.set_index(["date", "asset"])
    return m, daily, lim, days


# ------------------------------------------------------------------ model
def training_rows(m, T):
    # Correction 2: strict embargo, the exit bar must close before the decision.
    mat = m[m.exit_ts.notna() & (m.exit_ts < T)]
    ok = np.ones(len(mat), bool)
    for c in D1:
        ok &= np.isfinite(mat[c].astype(float).to_numpy())
    mat = mat[ok]
    keep = np.sort(mat.ts.unique())[-TRAIN_BARS:]
    rows = mat[mat.ts.isin(keep)].sort_values(["ts", "asset"])
    rows = rows[np.isfinite(rows.label.astype(float))]
    return rows


def fit(rows):
    X = rows[ZC].fillna(0.0).to_numpy(np.float64)
    y = rows.label.to_numpy(np.float64)
    import lightgbm as lgb

    model = lgb.LGBMRegressor(**LGB_PARAMS)
    model.fit(X, y, feature_name=list(ZC))
    return model


def predict(model, X):
    b = getattr(model, "booster_", None)
    return (b.predict(X) if b is not None else model.predict(X)).astype(float)


def digest(model):
    b = getattr(model, "booster_", None)
    if b is None:
        return "DRY"
    return hashlib.sha256(b.model_to_string().encode()).hexdigest()


# ------------------------------------------------------------------ replay
def replay(m, daily, lim, days):
    didx = {d: i for i, d in enumerate(days)}
    rdays = [x for x in days if START <= x <= END]
    bars = m.set_index(["ts", "asset"])
    cash, pos = INIT, {}  # pos[asset] = [shares, avail]
    pending, decisions, orders, ledger, trains = [], [], [], [], []
    model, last_T, prev_eq, model_no = None, None, INIT, 0
    for day in rdays:
        for p in pos.values():
            p[1] = p[0]
        for slot in SLOTS:
            T = pd.Timestamp(dt.datetime.combine(day, dt.time(int(slot[:2]), int(slot[3:]))))
            for it in pending:
                b = bars.loc[(T, it["asset"])]
                up = float(lim.loc[(day, it["asset"]), "up_limit"])
                dn = float(lim.loc[(day, it["asset"]), "down_limit"])
                rec = {
                    **it,
                    "exec_ts": f"{day} {BAR_OPEN[slot]}",
                    "exec_bar": f"{day} {slot}",
                    "exec_open": float(b.open),
                    "up_limit": up,
                    "down_limit": dn,
                    "bar_volume_shares": float(b.volume) * 100,
                }
                if it["side"] == "buy":
                    sh = int(it["budget"] / (up * (1 + COMM + TRANS)) // 100) * 100
                    rec["order_shares"] = sh
                    px = ceil_tick(b.open * (1 + SLIP))
                    if sh <= 0:
                        rec.update(status="no_order", reason="zero lot")
                    elif b.open >= up - 1e-9 or px > up + 1e-9:
                        rec.update(status="rejected", reason="limit up")
                    elif sh > float(b.volume) * 100:
                        rec.update(status="partial_volume_check_needed", reason="volume")
                    elif sh * px + fee(sh * px, "buy") > cash + 1e-9:
                        rec.update(status="rejected", reason="insufficient cash")
                    else:
                        amt = sh * px
                        f = fee(amt, "buy")
                        cash -= amt + f
                        p = pos.setdefault(it["asset"], [0, 0])
                        p[0] += sh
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
                    rec["order_shares"] = sh
                    px = floor_tick(b.open * (1 - SLIP))
                    p = pos.get(it["asset"])
                    if p is None or sh > p[1]:
                        rec.update(status="rejected", reason="insufficient avail")
                    elif b.open <= dn + 1e-9 or px < dn - 1e-9:
                        rec.update(status="rejected", reason="limit down")
                    else:
                        amt = sh * px
                        f = fee(amt, "sell")
                        cash += amt - f
                        p[0] -= sh
                        p[1] -= sh
                        if p[0] == 0:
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
            # ---- decision at slot close
            bars_since = (
                (1 << 30)
                if last_T is None
                else (
                    (didx[day] - didx[last_T.date()]) * 8
                    + SLOTS.index(slot)
                    - SLOTS.index(last_T.strftime("%H:%M"))
                )
            )
            retrained = ""
            if model is None or bars_since >= RETRAIN_BARS:
                rows = training_rows(m, T)
                model = fit(rows)
                last_T, model_no = T, model_no + 1
                trains.append(
                    {
                        "model_no": model_no,
                        "decision_ts": str(T),
                        "rows": len(rows),
                        "distinct_slots": rows.ts.nunique(),
                        "assets": rows.asset.nunique(),
                        "train_start": str(rows.ts.min()),
                        "train_end": str(rows.ts.max()),
                        "latest_exit_ts": str(rows.exit_ts.max()),
                        "earliest_input_bar": str(m.ts.min()),
                        "label_sum": float(rows.label.sum()),
                        "X_sha256": hashlib.sha256(
                            rows[ZC].fillna(0.0).to_numpy(np.float64).tobytes()
                        ).hexdigest(),
                        "y_sha256": hashlib.sha256(
                            rows.label.to_numpy(np.float64).tobytes()
                        ).hexdigest(),
                        "model_digest": digest(model),
                    }
                )
                retrained = (
                    f"retrained model {model_no} ({len(rows)} rows, {rows.ts.nunique()} slots)"
                )
            cs = m[m.ts == T].sort_values("asset")
            sc = predict(model, cs[ZC].fillna(0.0).to_numpy(np.float64))
            ranked = sorted(zip(cs.asset, sc, strict=True), key=lambda t: (-t[1], t[0]))
            targets = [a for a, _ in ranked[:TOP_K]]
            intents, notes, exiting = [], [], set()
            for a in list(pos):
                if a in targets:
                    notes.append(f"{a}:hold target")
                    continue
                if pos[a][1] > 0:
                    exiting.add(a)
                    intents.append({"side": "sell", "asset": a, "shares": pos[a][1]})
                    notes.append(f"{a}:sell {pos[a][1]} (left top{TOP_K})")
                else:
                    notes.append(f"{a}:no_order (left top{TOP_K}, T+1 avail 0)")
            held = {a for a, p in pos.items() if p[0] > 0} - exiting
            empty = TOP_K - len(held)
            budget = None
            if empty > 0:
                budget = min(INVEST, cash * 0.98 / empty)
                if budget <= 500:
                    notes.append("budget<=500, no buy")
                else:
                    bought = 0
                    for a, _ in ranked:
                        if bought >= empty:
                            break
                        if a in held:
                            continue
                        intents.append({"side": "buy", "asset": a, "budget": budget})
                        notes.append(f"{a}:buy budget {budget:.6f}")
                        bought += 1
            else:
                notes.append("slots full")
            for k, it in enumerate(intents):
                it.update(signal_ts=f"{day} {slot}", seq=k)
            decisions.append(
                {
                    "strategy": "LightGBM30mStrategy",
                    "variant": "declared",
                    "date": str(day),
                    "slot": slot,
                    "visible_through": (
                        f"{day} {slot} bar close; daily factors from {cs.source_day.iloc[0]}"
                    ),
                    "model_no": model_no,
                    "retrain": retrained,
                    "cash_at_decision": cash,
                    "positions": json.dumps({a: p for a, p in sorted(pos.items())}),
                    "ranking": ";".join(f"{i + 1}:{a}:{s:.12g}" for i, (a, s) in enumerate(ranked)),
                    "targets": ",".join(targets),
                    "budget": budget,
                    "action": "orders" if intents else "no_order",
                    "reason": " | ".join(notes),
                    "intents": json.dumps(
                        [
                            {
                                k: v
                                for k, v in it.items()
                                if k in ("side", "asset", "shares", "budget")
                            }
                            for it in intents
                        ]
                    ),
                }
            )
            pending = intents
        mv = sum(p[0] * float(daily.loc[(day, a), "close"]) for a, p in pos.items())
        eq = cash + mv
        ledger.append(
            {
                "strategy": "LightGBM30mStrategy",
                "variant": "declared",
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
                            "close": float(daily.loc[(day, a), "close"]),
                        }
                        for a, p in sorted(pos.items())
                    }
                ),
            }
        )
        prev_eq = eq
    for it in pending:
        orders.append(
            {
                **it,
                "status": "not_executed",
                "reason": "signal at last replay slot; next bar outside range",
            }
        )
    return decisions, orders, ledger, trains


def main(root, out):
    os.makedirs(out, exist_ok=True)
    m, daily, lim, days = build_panel(root)
    dec, ords, led, trains = replay(m, daily, lim, days)
    for name, rows in (
        ("decisions.csv", dec),
        ("orders_fills.csv", ords),
        ("daily_ledger.csv", led),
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
    for k in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ.setdefault(k, "1")
    if len(sys.argv) != 3:
        raise SystemExit("usage: reference_30m.py <fixture_root> <new_output_dir>")
    _prepare_out(sys.argv[2])
    main(sys.argv[1], sys.argv[2])
