"""Independent 30-minute rule reference: Rule30mStrategy.

Ported from the RC1 review ``ref_rule30m.py``; the original relied on globals
injected by its exec loader, this module imports them explicitly.

Usage: see ``reference_rules.py``.
"""

from __future__ import annotations

import datetime as dt
import json

from rules_common import Account, Fees, Snapshot, metrics, write_csv  # noqa: F401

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


def _mean(x):
    return sum(x) / len(x)


def rule_30m(root, start=dt.date(2024, 11, 11), end=dt.date(2024, 12, 30)):
    snap = Snapshot(root, "controlled")
    fees = Fees(
        commission=0.0005, min_commission=5.0, stamp_duty=0.0, transfer_fee=0.0, slippage=0.0
    )
    asset, fast, slow, ratio, invest = "000001.SZ", 4, 12, 1.2, 100000.0
    m = snap.minute30()
    m = m[m.asset == asset].reset_index(drop=True)
    daily = snap.daily()
    daily = daily[daily.asset == asset].set_index("date")
    cal = [d for d in snap.calendar() if start <= d <= end]
    acct = Account(cash=1_000_000.0, fees=fees)
    pending, decisions, orders, ledger = [], [], [], []
    prev_eq = acct.cash
    closes_hist = m["close"].tolist()
    vols_hist = m["volume"].tolist()
    idx_of = {(r.date, r.slot): i for i, r in enumerate(m.itertuples())}
    for day in cal:
        acct.roll_day(day)
        lim = daily.loc[day]
        for slot in SLOTS:
            i = idx_of[(day, slot)]
            bar = m.iloc[i]
            # 1) queued intents execute at this bar's open
            for it in pending:
                orders.append(
                    acct.execute(
                        it,
                        {
                            "open": bar.open,
                            "up_limit": lim.up_limit,
                            "down_limit": lim.down_limit,
                            "volume": bar.volume,
                        },
                        f"{day} {BAR_OPEN[slot]} (open of {slot} bar)",
                    )
                )
            pending = []
            # 2) decision at this bar's close
            c = closes_hist[max(0, i - (slow + 1)) : i + 1]
            v = vols_hist[max(0, i - (slow + 1)) : i + 1]
            sh, av = acct.shares(asset), acct.avail(asset)
            row = {
                "strategy": "Rule30mStrategy",
                "date": day.isoformat(),
                "slot": slot,
                "visible_through": f"{day} {slot} bar close",
                "bars_visible": i + 1,
                "position_shares": sh,
                "position_avail": av,
            }
            intents = []
            if len(c) < slow + 1:
                row.update(signal="none", action="no_order", reason="warmup")
            else:
                fn, fp = _mean(c[-fast:]), _mean(c[-fast - 1 : -1])
                sn, sp = _mean(c[-slow:]), _mean(c[-slow - 1 : -1])
                prior = v[-(fast + 1) : -1]
                base = _mean(prior)
                vol_ok = True if base <= 0 else v[-1] >= base * ratio
                row.update(
                    fast_prev=fp,
                    slow_prev=sp,
                    fast_now=fn,
                    slow_now=sn,
                    volume=v[-1],
                    volume_baseline=base,
                    volume_ok=vol_ok,
                )
                if fp <= sp and fn > sn:
                    row["signal"] = "golden"
                    if sh > 0:
                        row.update(action="no_order", reason="golden cross; position already held")
                    elif not vol_ok:
                        row.update(
                            action="no_order", reason="golden cross; volume below 1.2x baseline"
                        )
                    else:
                        row.update(
                            action="buy", reason="golden cross with volume confirmation, flat"
                        )
                        intents.append({"side": "buy", "asset": asset, "amount": invest})
                elif fp >= sp and fn < sn:
                    row["signal"] = "death"
                    if av > 0:
                        row.update(action="sell", reason=f"death cross; sell sellable {av}")
                        intents.append({"side": "sell", "asset": asset, "shares": av})
                    elif sh > 0:
                        row.update(
                            action="no_order",
                            reason="death cross; holding bought today, T+1 avail 0",
                        )
                    else:
                        row.update(action="no_order", reason="death cross; flat")
                else:
                    row.update(signal="none", action="no_order", reason="no cross")
            for k, it in enumerate(intents):
                it.update(strategy="Rule30mStrategy", signal_ts=f"{day} {slot}", seq=k)
            row["intents"] = json.dumps(
                [
                    {k: it[k] for k in ("side", "asset", "amount", "shares") if k in it}
                    for it in intents
                ]
            )
            decisions.append(row)
            pending = intents
        snapd = acct.snapshot(day, {a: float(daily.loc[day].close) for a in acct.positions})
        snapd["pnl"] = snapd["equity"] - prev_eq
        prev_eq = snapd["equity"]
        snapd["strategy"] = "Rule30mStrategy"
        ledger.append(snapd)
    for it in pending:
        orders.append(
            {
                **it,
                "exec_ts": "",
                "status": "not_executed",
                "reason": "signal on last replay slot; execution bar outside range",
            }
        )
    met = metrics([r["equity"] for r in ledger], 1_000_000.0)
    return decisions, orders, ledger, met
