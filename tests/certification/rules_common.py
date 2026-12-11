"""Independent reference toolkit for the rule-strategy certification scenarios.

Ported from the RC1 review reference (``ref_common.py``) without importing or
calling any ``quantide`` code: features, fills, positions, fees and metrics are
re-derived here from the raw Parquet rows of the controlled RC1 fixture.

The only functional change from the original toolkit is the Parquet reader:
the review environment used DuckDB, which is not a runtime dependency of this
project, so the same tables are concatenated with pandas/pyarrow instead.

Execution contract adopted by the reference (ambiguities listed in CONTRACT):
  * signal at the close of bar T; ``next_open`` executes at the open of the next
    tradable bar (daily: next trading day 09:30; 30m: open of the next 30m bar,
    so 11:30 -> 13:00 open of the 13:30 bar, 15:00 -> next day 09:30 open of the
    10:00 bar);
  * buy_amount sizing = floor(amount / (up_limit_exec_day * (1 + commission +
    transfer_fee)) / 100) * 100;
  * fill price = open * (1 + slippage) rounded UP to 0.01 for buys,
    open * (1 - slippage) rounded DOWN to 0.01 for sells;
  * reject buy when open >= up_limit or slipped > up_limit; reject sell when
    open <= down_limit or slipped < down_limit; reject buy when amount + fee >
    cash;
  * fee = max(amount * commission, min_commission) + amount * transfer_fee
    + (sell only) amount * stamp_duty;
  * T+1: shares bought on day D are not sellable before day D+1;
  * day-end equity = cash + sum(shares * raw daily close of that day).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

CONTRACT = {
    "signal": "bar close T; history visible = bars with label <= T",
    "next_open": "open of next bar; daily next trading day; 30m next 30m bar (11:30->13:30 bar, 15:00->next day 10:00 bar)",
    "sizing": "floor(amount/(up_limit_exec_day*(1+commission+transfer_fee))/100)*100",
    "sizing_ambiguity": "prompt does not state which day's up_limit sizes a deferred buy_amount; reference uses execution day (deferred call)",
    "fill_price": "buy ceil_tick(open*(1+slip)), sell floor_tick(open*(1-slip)), tick=0.01",
    "limits": "buy rejected if open>=up_limit or slipped>up_limit; sell rejected if open<=down_limit or slipped<down_limit",
    "cash": "buy rejected if amount+fee>cash",
    "fee": "max(amount*commission,min_commission)+amount*transfer_fee+(sell)amount*stamp_duty",
    "t_plus_1": "shares bought on D sellable from D+1",
    "queue_order": "pending intents executed FIFO in submission order",
    "equity": "cash + sum(shares*raw close of day); fills never used as day-end price",
    "dividends": "controlled: adjust=1, none",
}

TICK = 0.01
EPS = 1e-9


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class Snapshot:
    """Raw tables of one profile of the unpacked RC1 zip."""

    def __init__(self, root: str | Path, profile: str):
        self.root = Path(root) / profile / "data"

    def _read(self, pattern: str) -> pd.DataFrame:
        files = sorted(self.root.glob(pattern))
        if not files:
            raise FileNotFoundError(f"no Parquet partitions match {self.root / pattern}")
        frames = []
        for path in files:
            frame = pd.read_parquet(path)
            if frame.index.name is not None or any(n is not None for n in frame.index.names):
                frame = frame.reset_index()
            frames.append(frame)
        return pd.concat(frames, ignore_index=True)

    def calendar(self) -> list[dt.date]:
        c = self._read("calendar.parquet")
        days = pd.to_datetime(c.loc[c.is_open == 1, "date"]).dt.date
        return sorted(days.tolist())

    def daily(self) -> pd.DataFrame:
        d = self._read("bars/daily/*/*/part-0.parquet")
        d["date"] = pd.to_datetime(d["date"]).dt.date
        lp = self._read("limit_price/*/*/part-0.parquet")
        lp["date"] = pd.to_datetime(lp["date"]).dt.date
        d = d.drop(columns=[c for c in ("up_limit", "down_limit") if c in d.columns])
        d = d.merge(lp, on=["date", "asset"], how="left")
        return d.sort_values(["asset", "date"]).reset_index(drop=True)

    def minute30(self) -> pd.DataFrame:
        m = self._read("bars/minute30/*/part-0.parquet")
        m["ts"] = pd.to_datetime(m["date"])
        m["date"] = m["ts"].dt.date
        m["slot"] = m["ts"].dt.strftime("%H:%M")
        return m.sort_values(["asset", "ts"]).reset_index(drop=True)


def ceil_tick(x: float) -> float:
    return round(math.ceil(round(x / TICK, 6) - EPS) * TICK, 2)


def floor_tick(x: float) -> float:
    return round(math.floor(round(x / TICK, 6) + EPS) * TICK, 2)


@dataclass
class Fees:
    commission: float
    min_commission: float
    stamp_duty: float
    transfer_fee: float
    slippage: float

    def fee(self, amount: float, side: str) -> float:
        if amount <= 0:
            return 0.0
        f = max(amount * self.commission, self.min_commission) + amount * self.transfer_fee
        if side == "sell":
            f += amount * self.stamp_duty
        return f

    def buy_price(self, open_: float) -> float:
        return open_ if self.slippage == 0 else ceil_tick(open_ * (1 + self.slippage))

    def sell_price(self, open_: float) -> float:
        return open_ if self.slippage == 0 else floor_tick(open_ * (1 - self.slippage))


@dataclass
class Holding:
    shares: int = 0
    avail: int = 0
    bought_on: dt.date | None = None


@dataclass
class Account:
    cash: float
    fees: Fees
    positions: dict[str, Holding] = field(default_factory=dict)
    fills: list[dict] = field(default_factory=list)
    day: dt.date | None = None

    def roll_day(self, day: dt.date) -> None:
        """Release yesterday's purchases for sale on the next trading day (T+1)."""
        if self.day != day:
            for h in self.positions.values():
                h.avail = h.shares
            self.day = day

    def shares(self, asset: str) -> int:
        h = self.positions.get(asset)
        return h.shares if h else 0

    def avail(self, asset: str) -> int:
        h = self.positions.get(asset)
        return h.avail if h else 0

    def execute(self, intent: dict, bar: dict, exec_ts: str) -> dict:
        """Execute one queued intent against the execution bar.

        ``bar`` has open, up_limit, down_limit, volume.  Returns the order
        record (status filled/rejected with reason).
        """
        rec = dict(intent)
        rec.update(
            exec_ts=exec_ts,
            exec_open=bar["open"],
            up_limit=bar["up_limit"],
            down_limit=bar["down_limit"],
        )
        asset, side = intent["asset"], intent["side"]
        if bar.get("volume") is not None and not (bar["volume"] > 0):
            return {**rec, "status": "rejected", "reason": "halted"}
        if side == "buy":
            up = bar["up_limit"]
            if intent.get("amount") is not None:
                shares = (
                    int(
                        intent["amount"]
                        / (up * (1 + self.fees.commission + self.fees.transfer_fee))
                        // 100
                    )
                    * 100
                )
            else:
                shares = int(intent["shares"])
            rec["order_shares"] = shares
            if shares <= 0:
                return {**rec, "status": "no_order", "reason": "zero lot"}
            if bar["open"] >= up - EPS:
                return {**rec, "status": "rejected", "reason": "limit_up_open"}
            px = self.fees.buy_price(bar["open"])
            if px > up + EPS:
                return {**rec, "status": "rejected", "reason": "slipped_above_up_limit"}
            amt = shares * px
            fee = self.fees.fee(amt, "buy")
            if amt + fee > self.cash + 1e-9:
                return {**rec, "status": "rejected", "reason": "insufficient_cash"}
            self.cash -= amt + fee
            h = self.positions.setdefault(asset, Holding())
            h.shares += shares
            h.bought_on = self.day
        else:
            shares = int(intent["shares"])
            rec["order_shares"] = shares
            if shares > self.avail(asset):
                return {**rec, "status": "rejected", "reason": "insufficient_avail"}
            dn = bar["down_limit"]
            if bar["open"] <= dn + EPS:
                return {**rec, "status": "rejected", "reason": "limit_down_open"}
            px = self.fees.sell_price(bar["open"])
            if px < dn - EPS:
                return {**rec, "status": "rejected", "reason": "slipped_below_down_limit"}
            amt = shares * px
            fee = self.fees.fee(amt, "sell")
            self.cash += amt - fee
            h = self.positions[asset]
            h.shares -= shares
            h.avail -= shares
            if h.shares == 0:
                del self.positions[asset]
        rec.update(
            status="filled",
            fill_price=px,
            fill_shares=shares,
            fill_amount=amt,
            fee=fee,
            cash_after=self.cash,
        )
        self.fills.append(rec)
        return rec

    def snapshot(self, day: dt.date, closes: dict[str, float]) -> dict:
        mv = 0.0
        hold = {}
        for a, h in sorted(self.positions.items()):
            c = closes[a]
            mv += h.shares * c
            hold[a] = {"shares": h.shares, "avail": h.avail, "close": c, "mv": h.shares * c}
        return {
            "date": day.isoformat(),
            "cash": self.cash,
            "market_value": mv,
            "equity": self.cash + mv,
            "positions": json.dumps(hold, sort_keys=True),
        }


def metrics(equity: list[float], initial: float, periods: int = 252) -> dict:
    """Compute the rule-account diagnostics from consecutive daily equity.

    E0 is initial cash and N is the number of trading days; CAGR=(E_N/E0)^(252/N)-1; volatility
    = std(ddof=1)*sqrt(252); Sharpe = mean/std(ddof=1)*sqrt(252), rf=0;
    max drawdown on [E0]+curve.  Alternative calibers reported alongside.
    """
    e = np.array(equity, dtype=float)
    n = len(e)
    full = np.concatenate([[initial], e])
    r = full[1:] / full[:-1] - 1
    r_alt = e[1:] / e[:-1] - 1
    out = {"trading_days": n, "ending_equity": e[-1], "total_return": e[-1] / initial - 1}
    out["cagr"] = (e[-1] / initial) ** (periods / n) - 1
    out["cagr_alt_n_minus_1"] = (e[-1] / initial) ** (periods / max(n - 1, 1)) - 1
    for tag, rr in (("", r), ("_alt_curve_only", r_alt)):
        for ddof in (1, 0):
            s = rr.std(ddof=ddof) if len(rr) > ddof else float("nan")
            k = f"{tag}_ddof{ddof}"
            out["volatility_ann" + k] = s * math.sqrt(periods)
            out["sharpe" + k] = (
                (rr.mean() / s * math.sqrt(periods)) if s and s > 0 else float("nan")
            )
    peak = np.maximum.accumulate(full)
    out["max_drawdown"] = float((full / peak - 1).min())
    peak2 = np.maximum.accumulate(e)
    out["max_drawdown_alt_curve_only"] = float((e / peak2 - 1).min())
    return out


def write_csv(df: pd.DataFrame, path: str | Path) -> str:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(path, index=False, float_format="%.10f")
    return sha256_file(path)
