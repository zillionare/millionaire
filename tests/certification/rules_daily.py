"""Independent daily-bar references: MonthlyMA and RuleRotation.

Ported from the RC1 review ``ref_daily.py`` (DualMA omitted: the public golden
for that scenario is not part of this certification entry point).

Usage: see ``reference_rules.py``.
"""

from __future__ import annotations

import datetime as dt
import json

from rules_common import Account, Fees, Snapshot, metrics, write_csv  # noqa: F401

D = dt.date
RULE_FEES = Fees(
    commission=0.0005, min_commission=5.0, stamp_duty=0.0, transfer_fee=0.0, slippage=0.0
)


def mean(xs):
    return sum(xs) / len(xs)


def run_daily(name, snap_days, bars, start, end, initial, decide, fees=RULE_FEES):
    """Replay each session with the supplied independent decision rule."""
    days = [d for d in snap_days if start <= d <= end]
    acct = Account(cash=initial, fees=fees)
    by_key = {(r.asset, r.date): r for r in bars.itertuples()}
    pending: list[dict] = []
    decisions, orders, ledger = [], [], []
    prev_eq = initial
    for day in days:
        acct.roll_day(day)
        for it in pending:
            r = by_key.get((it["asset"], day))
            bar = (
                None
                if r is None
                else {
                    "open": r.open,
                    "up_limit": r.up_limit,
                    "down_limit": r.down_limit,
                    "volume": r.volume,
                }
            )
            if bar is None:
                orders.append(
                    {**it, "exec_ts": f"{day} 09:30", "status": "rejected", "reason": "no_bar"}
                )
            else:
                orders.append(acct.execute(it, bar, f"{day} 09:30"))
        pending = []
        dec, intents = decide(day, acct)
        for i, it in enumerate(intents):
            it.update(strategy=name, signal_ts=f"{day} 15:00", seq=i)
        decisions.append(
            {
                "strategy": name,
                "date": day.isoformat(),
                "slot": "15:00",
                **dec,
                "intents": json.dumps(
                    [
                        {k: it[k] for k in ("side", "asset", "amount", "shares") if k in it}
                        for it in intents
                    ]
                ),
            }
        )
        pending = intents
        closes = {a: by_key[(a, day)].close for a in acct.positions}
        snap = acct.snapshot(day, closes)
        snap["pnl"] = snap["equity"] - prev_eq
        prev_eq = snap["equity"]
        snap["strategy"] = name
        ledger.append(snap)
    for it in pending:
        orders.append(
            {
                **it,
                "exec_ts": "",
                "status": "not_executed",
                "reason": "signal on last replay day; execution day outside range",
            }
        )
    met = metrics([r["equity"] for r in ledger], initial)
    return decisions, orders, ledger, met


# ----------------------------------------------------------------- MonthlyMA
def monthly_ma(root):
    snap = Snapshot(root, "controlled")
    bars = snap.daily()
    cal = snap.calendar()
    a = "000001.SZ"
    b = bars[bars.asset == a]
    closes = {r.date: r.close for r in b.itertuples()}
    month_end = {}
    for d in cal:
        month_end[(d.year, d.month)] = d  # last trading day of each month (calendar sorted)
    me_days = sorted(d for d in month_end.values() if d in closes)  # months with daily data
    nxt = {d: cal[i + 1] for i, d in enumerate(cal[:-1])}

    def decide(day, acct):
        sh = acct.shares(a)
        base = {"visible_through": f"{day} close", "position_shares": sh}
        if day != month_end[(day.year, day.month)]:
            return {
                **base,
                "signal": "none",
                "action": "no_order",
                "reason": "non-decision day (not last trading day of month)",
            }, []
        mcl = [closes[d] for d in me_days if d <= day]
        base["monthly_closes_used"] = len(mcl)
        if len(mcl) < 13:
            return {**base, "signal": "none", "action": "no_order", "reason": "warmup"}, []
        c3, c12 = mean(mcl[-3:]), mean(mcl[-12:])
        p3, p12 = mean(mcl[-4:-1]), mean(mcl[-13:-1])
        base.update(
            prev_ma3=p3,
            prev_ma12=p12,
            curr_ma3=c3,
            curr_ma12=c12,
            execute_date=nxt[day].isoformat(),
            month_close=closes[day],
        )
        if p3 <= p12 and c3 > c12:
            return {
                **base,
                "signal": "golden",
                "action": "buy",
                "reason": "monthly golden cross; buy next month first session open",
            }, [{"side": "buy", "asset": a, "amount": 100000.0}]
        if p3 >= p12 and c3 < c12:
            if sh > 0:
                return {
                    **base,
                    "signal": "death",
                    "action": "sell",
                    "reason": "monthly death cross; sell all",
                }, [{"side": "sell", "asset": a, "shares": sh}]
            return {
                **base,
                "signal": "death",
                "action": "no_order",
                "reason": "death cross but flat",
            }, []
        return {
            **base,
            "signal": "none",
            "action": "no_order",
            "reason": "month closed, no cross",
        }, []

    return run_daily(
        "MonthlyMAStrategy",
        cal,
        bars[bars.asset == a],
        D(2024, 4, 29),
        D(2024, 12, 30),
        1_000_000.0,
        decide,
    )


# ----------------------------------------------------------------- RuleRotation
def rule_rotation(root):
    snap = Snapshot(root, "controlled")
    bars = snap.daily()
    cal = snap.calendar()
    pool = ["600519.SH", "000001.SZ", "600036.SH"]
    bars = bars[bars.asset.isin(pool)].reset_index(drop=True)
    series = {a: bars[bars.asset == a].set_index("date")["close"] for a in pool}
    lookback, top_k, invest = 20, 2, 100000.0

    def decide(day, acct):
        scores = []
        for a in pool:
            s = series[a].loc[:day]
            if len(s) < lookback + 1:
                continue
            first = s.iloc[-lookback - 1]
            scores.append((s.iloc[-1] / first - 1.0, a))
        scores.sort(key=lambda x: (-x[0], x[1]))
        targets = [a for _, a in scores[:top_k]]
        intents, notes = [], []
        for a in pool:
            sh, av = acct.shares(a), acct.avail(a)
            if a not in targets and av > 0:
                intents.append({"side": "sell", "asset": a, "shares": av})
                notes.append(f"{a}:sell {av} (dropped out)")
            elif a not in targets and sh > 0:
                notes.append(f"{a}:no_order (dropped out but T+1, avail 0)")
            elif a in targets and sh <= 0:
                intents.append({"side": "buy", "asset": a, "amount": invest})
                notes.append(f"{a}:buy (entered top{top_k})")
            elif a in targets:
                notes.append(f"{a}:hold (target already held)")
            else:
                notes.append(f"{a}:flat")
        rank = ";".join(f"{i + 1}:{a}:{sc:.10f}" for i, (sc, a) in enumerate(scores))
        return {
            "visible_through": f"{day} close",
            "ranking": rank,
            "target": ",".join(sorted(targets)),
            "positions": json.dumps({a: [acct.shares(a), acct.avail(a)] for a in pool}),
            "signal": "rank",
            "action": ("orders" if intents else "no_order"),
            "reason": " | ".join(notes),
        }, intents

    return run_daily(
        "RuleRotationStrategy", cal, bars, D(2024, 11, 11), D(2024, 12, 30), 1_000_000.0, decide
    )
