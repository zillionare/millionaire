#!/usr/bin/env python
"""Self-contained forming_safe reference for LightGBM1DStrategy (RC1 scenario 5).

Derives the expected results solely from the controlled fixture, without
reading frozen answers or importing ``quantide``:

* every factor, label, training, decision and accounting routine is embedded;
* the three cross-sectional numerics are derived exactly from integer vote
  grids and Decimal/Fraction moments (strict ``>`` for moving-average votes,
  exact support boundaries, half-rank grid for ``rs_market_rank``);
* only the causal ``forming_safe`` variant is produced;
* no model text files, manifests or checksum lists are written.

Usage:
    python -I -B daily_oracle.py <fixture_root> <new_output_dir>

``<fixture_root>`` is the unpacked RC1 snapshot containing ``controlled/data``.
``<new_output_dir>`` must not exist yet and must live outside both the fixture
and this checkout.  It receives exactly six files: decisions.csv,
training.csv, daily_ledger.csv, framework_liquidation.csv, orders_fills.csv
and summary.json.  The five CSV files are byte-identical to the retained
reference; summary.json is byte-identical apart from one trailing newline
(the repository EOF convention for JSON).

Verified with Python 3.13.14, numpy 2.5.4, pandas 2.3.3, lightgbm 4.7.0 and
single-threaded LightGBM.
"""

from __future__ import annotations

import datetime as dt
import glob
import hashlib
import json
import math
import os
import sys
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

assert "quantide" not in sys.modules, "the independent reference must never import quantide"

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

FEATURE_COLS = [
    # 相对强弱 (4)
    "rs_board_5d",
    "rs_board_20d",
    "rs_market_rank",
    "downside_resilience",
    # 短线形态 (13)
    "upper_shadow",
    "lower_shadow",
    "upper_shadow_atr",
    "lower_shadow_atr",
    "upper_shadow_limit",
    "lower_shadow_limit",
    "overnight_gap",
    "intraday_ret",
    "vol_ratio_5_20",
    "high_open_bear",
    "low_open_bull",
    "intraday_vs_overnight_5d",
    "ma20_support_bounce",
    # 资金推动 (3)
    "clv_money_flow",
    "pv_sync_10d",
    "limit_up_gene",
    # 动量与反转 (8)
    "ma10_slope",
    "ma20_slope",
    "ma_alignment",
    "bias_5",
    "bias_20",
    "sharpe_mom_20d",
    "rev_5d_shrink_vol",
    "shadow_bias_reversal",
]
Z_COLS = [f"{c}_z" for c in FEATURE_COLS]

COMM, MINC, STAMP, TRANS, SLIP = 0.0001, 5.0, 0.0005, 0.00001, 0.001
TOP_K, TRAIN_WINDOW, HORIZON, RETRAIN_DAYS, SEED = 5, 20, 3, 5, 42
START, END, INIT_CASH = dt.date(2024, 1, 2), dt.date(2024, 12, 30), 1_000_000.0
VARIANT = "forming_safe"


def read_parquet_reset(path: str) -> pd.DataFrame:
    df = pd.read_parquet(path)
    if df.index.name is not None or any(n is not None for n in (df.index.names or [])):
        df = df.reset_index()
    return df


def read_glob(base: str, pattern: str) -> pd.DataFrame:
    files = sorted(glob.glob(os.path.join(base, pattern)))
    return pd.concat([read_parquet_reset(f) for f in files], ignore_index=True)


def ceil_tick(x: float) -> float:
    return round(math.ceil(round(x * 100.0, 6) - 1e-9) / 100.0, 2)


def floor_tick(x: float) -> float:
    return round(math.floor(round(x * 100.0, 6) + 1e-9) / 100.0, 2)


def calc_fee(amt: float, side: str) -> float:
    if amt <= 0:
        return 0.0
    f = max(amt * COMM, MINC) + amt * TRANS
    if side == "sell":
        f += amt * STAMP
    return f


def classify_board(asset: str) -> str:
    if asset.startswith("688"):
        return "科创板"
    if asset.startswith(("300", "301", "302")):
        return "创业板"
    if asset.startswith("002"):
        return "深市中小"
    if asset.startswith(("60", "00")):
        return "主板"
    return "其他"


def build_feature_and_label_panel(root: str) -> tuple[pd.DataFrame, list[dt.date]]:
    base = os.path.join(root, "controlled", "data")

    cal = read_parquet_reset(os.path.join(base, "calendar.parquet"))
    days = sorted(pd.to_datetime(cal.loc[cal["is_open"] == 1, "date"]).dt.date.tolist())
    day_to_idx = {d: i for i, d in enumerate(days)}

    d = read_glob(base, "bars/daily/*/*/part-0.parquet")
    lp = read_glob(base, "limit_price/*/*/part-0.parquet")
    d["date"] = pd.to_datetime(d["date"]).dt.date
    lp["date"] = pd.to_datetime(lp["date"]).dt.date
    d = d[d["asset"].isin(POOL)].copy()
    d = d.drop(columns=[c for c in ("up_limit", "down_limit") if c in d.columns])
    d = d.merge(lp, on=["date", "asset"], how="left")
    d = d.sort_values(["asset", "date"]).reset_index(drop=True)

    adj = (
        d["adjust"].astype(float).fillna(1.0)
        if "adjust" in d.columns
        else pd.Series(1.0, index=d.index)
    )
    for col in ("open", "high", "low", "close"):
        d[col] = d[col].astype(float) * adj
    d["volume"] = d["volume"].astype(float).fillna(0.0)
    raw_amt = d["amount"].astype(float)
    d["amount"] = np.where(raw_amt.notna() & (raw_amt > 0), raw_amt, d["volume"] * d["close"])
    d["up_limit"] = d["up_limit"].astype(float).fillna(0.0) * adj
    d["down_limit"] = d["down_limit"].astype(float).fillna(0.0) * adj
    d["is_st"] = d["is_st"].fillna(False).astype(bool) if "is_st" in d.columns else False
    d["board"] = [classify_board(a) for a in d["asset"]]

    g = d.groupby("asset", sort=False)
    prev_close = g["close"].shift(1)
    d["prev_close"] = prev_close
    d["ret_1d"] = d["close"] / prev_close - 1.0
    d["ret_5d"] = d["close"] / g["close"].shift(5) - 1.0
    d["ret_10d"] = d["close"] / g["close"].shift(10) - 1.0
    d["ret_20d"] = d["close"] / g["close"].shift(20) - 1.0

    ma5 = g["close"].transform(lambda s: s.rolling(5, min_periods=2).mean())
    ma10 = g["close"].transform(lambda s: s.rolling(10, min_periods=2).mean())
    ma20 = g["close"].transform(lambda s: s.rolling(20, min_periods=2).mean())
    vol_ma5 = g["amount"].transform(lambda s: s.rolling(5, min_periods=2).mean())
    vol_ma20 = g["amount"].transform(lambda s: s.rolling(20, min_periods=2).mean())

    bar_range = (d["high"] - d["low"]).clip(lower=1e-6)
    body_top = np.maximum(d["open"], d["close"])
    body_bot = np.minimum(d["open"], d["close"])
    d["overnight_gap"] = d["open"] / prev_close - 1.0
    d["intraday_ret"] = d["close"] / d["open"].clip(lower=1e-6) - 1.0

    board_ret_5d = d.groupby(["date", "board"], sort=False)["ret_5d"].transform("mean")
    board_ret_20d = d.groupby(["date", "board"], sort=False)["ret_20d"].transform("mean")
    mkt_ret_1d = d.groupby("date", sort=False)["ret_1d"].transform("mean")

    upper_wick = d["high"] - body_top
    lower_wick = body_bot - d["low"]
    d["upper_shadow"] = upper_wick / bar_range
    d["lower_shadow"] = lower_wick / bar_range
    d["vol_ratio_5_20"] = vol_ma5 / (vol_ma20 + 1e-6)
    d["ma10_slope"] = ma10 / ma10.groupby(d["asset"], sort=False).shift(5) - 1.0
    d["ma20_slope"] = ma20 / ma20.groupby(d["asset"], sort=False).shift(5) - 1.0

    votes, support = price_signals(d)
    d["votes"] = votes
    d["ma_alignment"] = d.votes / 3
    d["bias_5"] = d["close"] / (ma5 + 1e-6) - 1.0
    d["bias_20"] = d["close"] / (ma20 + 1e-6) - 1.0

    vol20 = (
        d["ret_1d"]
        .groupby(d["asset"], sort=False)
        .transform(lambda s: s.rolling(20, min_periods=3).std(ddof=1))
        .fillna(0.02)
        .clip(lower=0.005)
    )

    tr = pd.concat(
        [
            d["high"] - d["low"],
            (d["high"] - prev_close).abs(),
            (d["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1, skipna=True)
    atr20 = tr.groupby(d["asset"], sort=False).transform(
        lambda s: s.rolling(20, min_periods=5).mean()
    )
    limit_pct = pd.Series(
        np.where(d["up_limit"] > 0, (d["up_limit"] - prev_close) / prev_close * 100.0, np.nan),
        index=d.index,
    )

    d["upper_shadow_atr"] = upper_wick / atr20
    d["lower_shadow_atr"] = lower_wick / atr20
    d["upper_shadow_limit"] = (upper_wick / prev_close * 100.0) / limit_pct
    d["lower_shadow_limit"] = (lower_wick / prev_close * 100.0) / limit_pct
    clv_atr = (2.0 * d["close"] - d["high"] - d["low"]) / atr20
    intraday_ret_atr = d["intraday_ret"] * prev_close / atr20

    d["rs_board_5d"] = d["ret_5d"] - board_ret_5d
    d["rs_board_20d"] = d["ret_20d"] - board_ret_20d
    d["rs_market_rank"] = d.groupby("date", sort=False)["ret_10d"].rank(
        method="average", ascending=True
    ) / d.groupby("date", sort=False)["asset"].transform("count").clip(lower=1)
    dr_term = (d["ret_1d"] - mkt_ret_1d) * np.where(mkt_ret_1d < 0, 1.0, 0.3)
    d["downside_resilience"] = dr_term.groupby(d["asset"], sort=False).transform(
        lambda s: s.rolling(10, min_periods=1).mean()
    )
    d["high_open_bear"] = (
        np.maximum(d["overnight_gap"], 0.0)
        * np.maximum(-d["intraday_ret"], 0.0)
        * d["vol_ratio_5_20"]
    )
    d["low_open_bull"] = (
        np.maximum(-d["overnight_gap"], 0.0)
        * np.maximum(d["intraday_ret"], 0.0)
        * d["vol_ratio_5_20"]
    )
    d["intraday_vs_overnight_5d"] = (
        (d["intraday_ret"] - d["overnight_gap"])
        .groupby(d["asset"], sort=False)
        .transform(lambda s: s.rolling(5, min_periods=1).sum())
    )
    d["ma20_support_bounce"] = np.where(
        support,
        d["lower_shadow_atr"] + np.maximum(intraday_ret_atr, 0.0) + 0.5,
        0.0,
    )
    d["clv_money_flow"] = (
        (clv_atr * d["vol_ratio_5_20"])
        .groupby(d["asset"], sort=False)
        .transform(lambda s: s.rolling(5, min_periods=1).mean())
    )
    d["pv_sync_10d"] = (
        (np.sign(d["ret_1d"]) * (d["amount"] / (vol_ma20 + 1e-6) - 1.0))
        .groupby(d["asset"], sort=False)
        .transform(lambda s: s.rolling(10, min_periods=1).mean())
    )
    lug_flag = (
        ((d["up_limit"] > 0) & (d["close"] >= d["up_limit"] * 0.992)) | (d["ret_1d"] >= 0.095)
    ).astype(float)
    d["limit_up_gene"] = lug_flag.groupby(d["asset"], sort=False).transform(
        lambda s: s.rolling(20, min_periods=1).sum()
    )
    d["sharpe_mom_20d"] = d["ret_20d"] / (vol20 * math.sqrt(20.0))
    d["rev_5d_shrink_vol"] = -d["ret_5d"] / (d["vol_ratio_5_20"] + 0.5)
    d["shadow_bias_reversal"] = -d["upper_shadow_atr"] * np.maximum(d["bias_20"], 0.0) * d[
        "vol_ratio_5_20"
    ] + d["lower_shadow_atr"] * np.maximum(-d["bias_5"], 0.0)

    # Cross-sectional winsorized Z-score per date.
    for c in FEATURE_COLS:
        if c in ("ma_alignment", "rs_market_rank"):
            continue  # Discrete series are standardized from their integer grids below.
        raw = d[c].astype(float)
        grp = raw.groupby(d["date"], sort=False)
        mu = grp.transform("mean")
        sd = grp.transform("std").fillna(0.0)
        clipped = raw.clip(mu - 3.0 * sd, mu + 3.0 * sd)
        z = ((clipped - mu) / (sd + 1e-6)).replace([np.inf, -np.inf], np.nan).fillna(0.0)
        d[f"{c}_z"] = z

    for _, group in d.groupby("date"):
        d.loc[group.index, "ma_alignment_z"] = discrete_z(group.votes, 3)
        half_ranks = group.ret_10d.rank(method="average") * 2
        d.loc[group.index, "rs_market_rank_z"] = discrete_z(half_ranks, 2 * len(group))

    # Authoritative h-session forward close return label.
    exit_map = {
        day: days[idx + HORIZON] for day, idx in day_to_idx.items() if idx + HORIZON < len(days)
    }
    d["exit_date"] = [exit_map.get(x) for x in d["date"]]
    close_lookup = d.set_index(["asset", "date"])["close"]
    exit_closes = [
        float(close_lookup.get((a, ed), np.nan)) if ed is not None else np.nan
        for a, ed in zip(d["asset"], d["exit_date"], strict=True)
    ]
    d["exit_close"] = exit_closes
    d["label"] = np.where(d["close"] != 0.0, d["exit_close"] / d["close"] - 1.0, np.nan)

    d = d.sort_values(["asset", "date"]).reset_index(drop=True)
    return d, days


def price_signals(panel: pd.DataFrame) -> tuple[list[int | None], list[bool]]:
    """Exact moving-average votes and support flags from Decimal closes."""
    votes: list[int | None] = []
    support: list[bool] = []
    for _, rows in panel.groupby("asset", sort=False):
        closes = [Decimal(str(value)) for value in rows.close]
        lows = [Decimal(str(value)) for value in rows.low]
        means: list[Fraction] = []
        for i, price in enumerate(closes):
            windows = [closes[max(0, i + 1 - w) : i + 1] for w in (1, 5, 10, 20)]
            means.append(Fraction(sum(windows[-1])) / len(windows[-1]))
            votes.append(
                None
                if not i
                else sum(
                    sum(a) * len(b) > sum(b) * len(a)
                    for a, b in zip(windows, windows[1:], strict=False)
                )
            )
            support.append(
                i >= 6
                and means[-1] > means[-6]
                and Fraction(lows[i]) <= means[-1] * Fraction(102, 100)
                and Fraction(price) >= means[-1] * Fraction(995, 1000)
            )
    return votes, support


def discrete_z(series: pd.Series, scale: int) -> list[float]:
    """Z-score an integer grid exactly, then winsorize to mean +- 3 sd."""
    values = [Fraction(int(v), scale) for v in series.dropna()]
    if len(values) < 2:
        return [0.0] * len(series)
    mean = sum(values) / len(values)
    sd = math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1))
    return [
        max(-3 * sd, min(3 * sd, float(Fraction(int(v), scale) - mean))) / (sd + 1e-6)
        if np.isfinite(v)
        else 0.0
        for v in series
    ]


def zscore_1d(arr: np.ndarray) -> np.ndarray:
    clean = np.nan_to_num(arr.astype(np.float64), nan=0.0, posinf=0.0, neginf=0.0)
    if clean.size <= 1:
        return np.clip(clean, -3.0, 3.0)
    sd = float(np.std(clean, ddof=0))
    if sd < 1e-8:
        return np.zeros_like(clean)
    return (clean - float(np.mean(clean))) / (sd + 1e-6)


def compute_metrics(equity_curve: list[float], initial: float) -> dict[str, float]:
    e = np.asarray(equity_curve, dtype=float)
    n = len(e)
    full = np.concatenate([[initial], e])
    r_full = full[1:] / full[:-1] - 1.0
    r_curve = e[1:] / e[:-1] - 1.0

    def _stats(r: np.ndarray, eq_arr: np.ndarray, days_cnt: int) -> dict[str, float]:
        tot = float(eq_arr[-1] / eq_arr[0] - 1.0)
        cagr = float((eq_arr[-1] / eq_arr[0]) ** (252.0 / days_cnt) - 1.0)
        sd1 = float(r.std(ddof=1)) if len(r) > 1 else 0.0
        vol = sd1 * math.sqrt(252.0)
        sharpe = float(r.mean() / sd1 * math.sqrt(252.0)) if sd1 > 0 else float("nan")
        peak = np.maximum.accumulate(eq_arr)
        mdd = float((eq_arr / peak - 1.0).min())
        return {
            "days": days_cnt,
            "start_equity": float(eq_arr[0]),
            "ending_equity": float(eq_arr[-1]),
            "total_return": tot,
            "cagr_252": cagr,
            "volatility_ann_ddof1": vol,
            "sharpe_ddof1": sharpe,
            "max_drawdown": mdd,
        }

    return {
        "from_initial_241d": _stats(r_full, full, n),
        "from_first_day_240d": _stats(r_curve, e, max(n - 1, 1)),
    }


def run_replay(panel: pd.DataFrame, days: list[dt.date], out_dir: str) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    replay_days = [d for d in days if START <= d <= END]
    bar_lookup = panel.set_index(["date", "asset"])

    cash = INIT_CASH
    # Insertion-ordered positions: asset -> [shares, avail]
    pos: dict[str, list[int]] = {}
    pending: list[dict] = []
    decisions: list[dict] = []
    orders: list[dict] = []
    ledger: list[dict] = []
    trains: list[dict] = []

    model = None
    days_since_train = 0
    last_train_day: dt.date | None = None
    model_no = 0
    prev_eq = INIT_CASH

    for day in replay_days:
        # 1. Start of day (09:30): T+1 unlock.
        for h in pos.values():
            h[1] = h[0]

        # 2. Execute queued next_open intents at 09:30 FIFO.
        for it in pending:
            asset = it["asset"]
            b = bar_lookup.loc[(day, asset)]
            open_px = float(b["open"])
            up = float(b["up_limit"])
            dn = float(b["down_limit"])
            vol = float(b["volume"])
            rec = {
                **it,
                "exec_date": str(day),
                "exec_ts": f"{day} 09:30:00",
                "exec_open": open_px,
                "up_limit": up,
                "down_limit": dn,
            }
            if vol <= 0:
                rec.update(status="rejected", reason="halted")
            elif it["side"] == "buy":
                sh = int(it["budget"] / (up * (1.0 + COMM + TRANS)) // 100) * 100
                rec["order_shares"] = sh
                px = ceil_tick(open_px * (1.0 + SLIP))
                if sh <= 0:
                    rec.update(status="no_order", reason="zero_lot")
                elif open_px >= up - 1e-9 or px > up + 1e-9:
                    rec.update(status="rejected", reason="limit_up")
                else:
                    amt = sh * px
                    f = calc_fee(amt, "buy")
                    if amt + f > cash + 1e-9:
                        rec.update(status="rejected", reason="insufficient_cash")
                    else:
                        cash -= amt + f
                        if asset in pos:
                            pos[asset][0] += sh
                        else:
                            pos[asset] = [sh, 0]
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
                px = floor_tick(open_px * (1.0 - SLIP))
                h = pos.get(asset)
                if h is None or sh > h[1]:
                    rec.update(status="rejected", reason="insufficient_avail")
                elif open_px <= dn + 1e-9 or px < dn - 1e-9:
                    rec.update(status="rejected", reason="limit_down")
                else:
                    amt = sh * px
                    f = calc_fee(amt, "sell")
                    cash += amt - f
                    h[0] -= sh
                    h[1] -= sh
                    if h[0] == 0:
                        del pos[asset]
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

        # 3. Decision at 15:00 close of day; only matured labels are visible.
        if last_train_day != day:
            last_train_day = day
            days_since_train += 1
        should_retrain = model is None or days_since_train >= RETRAIN_DAYS

        retrain_note = ""
        if should_retrain:
            matured = panel[
                (panel["date"] < day)
                & panel["exit_date"].notna()
                & (panel["exit_date"] < day)
                & np.isfinite(panel["label"].to_numpy(float))
            ]
            train_dates = sorted(matured["date"].unique().tolist())[-TRAIN_WINDOW:]
            train_rows = matured[matured["date"].isin(train_dates)]
            x_train = train_rows[Z_COLS].fillna(0.0).to_numpy(dtype=np.float64)
            y_train = train_rows["label"].fillna(0.0).to_numpy(dtype=np.float64)
            min_child = max(5, min(20, len(x_train) // 10))
            reg = lgb.LGBMRegressor(
                n_estimators=50,
                max_depth=4,
                num_leaves=15,
                learning_rate=0.05,
                min_child_samples=min_child,
                subsample_for_bin=5000,
                random_state=SEED,
                verbosity=-1,
                n_jobs=1,
            )
            reg.fit(x_train, y_train)
            model = reg
            days_since_train = 0
            model_no += 1
            model_str = model.booster_.model_to_string()
            model_sha = hashlib.sha256(model_str.encode("utf-8")).hexdigest()
            trains.append(
                {
                    "model_no": model_no,
                    "decision_date": str(day),
                    "train_start": str(train_dates[0]),
                    "train_end_matured": str(train_dates[-1]),
                    "exit_start": str(train_rows["exit_date"].min()),
                    "exit_end": str(train_rows["exit_date"].max()),
                    "n_train_days": len(train_dates),
                    "rows": len(train_rows),
                    "assets": int(train_rows["asset"].nunique()),
                    "min_child_samples": min_child,
                    "X_sha256": hashlib.sha256(x_train.tobytes()).hexdigest(),
                    "y_sha256": hashlib.sha256(y_train.tobytes()).hexdigest(),
                    "model_sha256": model_sha,
                }
            )
            retrain_note = (
                f"retrained model {model_no} "
                f"({train_dates[0]}..{train_dates[-1]}, {len(train_rows)} rows)"
            )

        # Score today's cross-section (date == day).
        cs = panel[
            (panel["date"] == day)
            & (~panel["is_st"])
            & (panel["volume"] > 0)
            & (panel["close"] > 0)
        ]
        x_pred = cs[Z_COLS].fillna(0.0).to_numpy(dtype=np.float64)
        raw_pred = np.asarray(model.predict(x_pred), dtype=np.float64)
        ml_scores = zscore_1d(raw_pred)
        cs_scored = pd.DataFrame(
            {
                "asset": cs["asset"].to_list(),
                "close": cs["close"].to_numpy(float),
                "up_limit": cs["up_limit"].to_numpy(float),
                "raw_pred": raw_pred,
                "ml_score": ml_scores,
            }
        ).sort_values(["ml_score", "asset"], ascending=[False, True], kind="mergesort")

        tradable = cs_scored[
            ~((cs_scored["up_limit"] > 0) & (cs_scored["close"] >= cs_scored["up_limit"] * 0.999))
        ]
        top_candidates = tradable.head(TOP_K)
        targets = top_candidates["asset"].to_list()
        target_set = set(targets)

        intents: list[dict] = []
        notes: list[str] = []
        sold_assets: set[str] = set()
        for asset, (sh, av) in list(pos.items()):
            if asset in target_set:
                notes.append(f"{asset}:hold_target({sh})")
                continue
            if av > 0:
                sold_assets.add(asset)
                intents.append({"side": "sell", "asset": asset, "shares": av})
                notes.append(f"{asset}:sell({av})")
            else:
                notes.append(f"{asset}:t1_locked({sh})")

        held_after_sells = {a for a, (sh, _) in pos.items() if sh > 0} - sold_assets
        empty_slots = TOP_K - len(held_after_sells)
        budget = None
        if empty_slots > 0 and cash > 1000.0:
            buy_cands = [a for a in targets if a not in held_after_sells][:empty_slots]
            if buy_cands:
                alloc_per_slot = (cash * 0.98) / empty_slots
                budget = min(alloc_per_slot, cash * 0.98)
                if budget > 500.0:
                    for a in buy_cands:
                        intents.append({"side": "buy", "asset": a, "budget": budget})
                        notes.append(f"{a}:buy_budget({budget:.4f})")
                else:
                    notes.append("budget<=500")
        elif empty_slots <= 0:
            notes.append("slots_full")
        else:
            notes.append("cash<=1000")

        for seq, it in enumerate(intents):
            it.update(signal_date=str(day), signal_ts=f"{day} 15:00:00", seq=seq)

        decisions.append(
            {
                "strategy": "LightGBM1DStrategy",
                "variant": VARIANT,
                "date": str(day),
                "visible_through": str(day),
                "model_no": model_no,
                "retrain": retrain_note,
                "cash_at_decision": cash,
                "positions_at_decision": json.dumps({a: pos[a] for a in sorted(pos)}),
                "ranking_30": ";".join(
                    f"{idx + 1}:{row.asset}:{row.ml_score:.10f}"
                    for idx, row in enumerate(cs_scored.itertuples(index=False))
                ),
                "targets": ",".join(targets),
                "empty_slots": empty_slots,
                "budget": budget,
                "action": "orders" if intents else "no_order",
                "reason": " | ".join(notes),
                "intents": json.dumps(
                    [
                        {k: v for k, v in it.items() if k in ("side", "asset", "shares", "budget")}
                        for it in intents
                    ]
                ),
            }
        )
        pending = intents

        # 4. EOD valuation at raw daily close of day (pre-liquidation).
        mv = sum(sh * float(bar_lookup.loc[(day, a), "close"]) for a, (sh, _) in pos.items())
        eq = cash + mv
        ledger.append(
            {
                "strategy": "LightGBM1DStrategy",
                "variant": VARIANT,
                "date": str(day),
                "cash": cash,
                "market_value": mv,
                "equity": eq,
                "daily_pnl": eq - prev_eq,
                "positions": json.dumps(
                    {
                        a: {
                            "shares": pos[a][0],
                            "avail": pos[a][1],
                            "close": float(bar_lookup.loc[(day, a), "close"]),
                            "mv": pos[a][0] * float(bar_lookup.loc[(day, a), "close"]),
                        }
                        for a in sorted(pos)
                    }
                ),
            }
        )
        prev_eq = eq

    # Intents queued on the final session would execute in the next session.
    for it in pending:
        orders.append({**it, "status": "not_executed", "reason": "after_backtest_end"})

    # Framework final-day 16:00 auto-liquidation (avail > 0 only).
    last_day = replay_days[-1]
    liq_cash = cash
    liq_pos = {a: list(v) for a, v in pos.items()}
    liq_orders: list[dict] = []
    for a in [k for k, v in liq_pos.items() if v[1] > 0]:
        sh = liq_pos[a][1]
        close_px = float(bar_lookup.loc[(last_day, a), "close"])
        px = floor_tick(close_px * (1.0 - SLIP))
        amt = sh * px
        f = calc_fee(amt, "sell")
        liq_cash += amt - f
        liq_pos[a][0] -= sh
        liq_pos[a][1] -= sh
        if liq_pos[a][0] == 0:
            del liq_pos[a]
        liq_orders.append(
            {
                "date": str(last_day),
                "exec_ts": f"{last_day} 16:00:00",
                "asset": a,
                "side": "sell",
                "shares": sh,
                "raw_close": close_px,
                "fill_price": px,
                "fill_amount": amt,
                "fee": f,
                "cash_after": liq_cash,
            }
        )
    liq_mv = sum(
        sh * float(bar_lookup.loc[(last_day, a), "close"]) for a, (sh, _) in liq_pos.items()
    )
    liq_eq = liq_cash + liq_mv

    eq_pre = [row["equity"] for row in ledger]
    eq_post = eq_pre[:-1] + [liq_eq]

    pd.DataFrame(decisions).to_csv(
        os.path.join(out_dir, "decisions.csv"), index=False, float_format="%.10f"
    )
    pd.DataFrame(orders).to_csv(
        os.path.join(out_dir, "orders_fills.csv"), index=False, float_format="%.10f"
    )
    pd.DataFrame(ledger).to_csv(
        os.path.join(out_dir, "daily_ledger.csv"), index=False, float_format="%.10f"
    )
    pd.DataFrame(trains).to_csv(
        os.path.join(out_dir, "training.csv"), index=False, float_format="%.10f"
    )
    pd.DataFrame(liq_orders).to_csv(
        os.path.join(out_dir, "framework_liquidation.csv"), index=False, float_format="%.10f"
    )

    summary = {
        "variant": VARIANT,
        "replay_days": len(replay_days),
        "retrain_count": len(trains),
        "strategy_orders_executed_or_queued": len(orders),
        "strategy_fills": sum(1 for r in orders if r.get("status") == "filled"),
        "framework_liquidation_fills": len(liq_orders),
        "pre_liquidation_final": {"cash": cash, "market_value": mv, "equity": eq},
        "post_liquidation_final": {
            "cash": liq_cash,
            "market_value": liq_mv,
            "equity": liq_eq,
            "liquidation_cost": eq - liq_eq,
            "remaining_t1_locked_positions": liq_pos,
        },
        "metrics_pre_liquidation": compute_metrics(eq_pre, INIT_CASH),
        "metrics_post_liquidation": compute_metrics(eq_post, INIT_CASH),
    }
    with open(os.path.join(out_dir, "summary.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2, ensure_ascii=False, sort_keys=True)
        fh.write("\n")
    return summary


def _check_output_location(fixture_root: Path, out_dir: Path) -> None:
    if out_dir.exists():
        raise SystemExit(f"output directory already exists: {out_dir}")
    if out_dir == fixture_root or fixture_root in out_dir.parents:
        raise SystemExit("output directory must live outside the fixture root")
    repo_root = Path(__file__).resolve().parents[2]
    if out_dir == repo_root or repo_root in out_dir.parents:
        raise SystemExit("output directory must live outside the source checkout")


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        raise SystemExit(f"usage: {Path(argv[0]).name} <fixture_root> <new_output_dir>")
    fixture_root = Path(argv[1]).resolve()
    out_dir = Path(argv[2]).resolve()
    _check_output_location(fixture_root, out_dir)

    panel, days = build_feature_and_label_panel(str(fixture_root))
    summary = run_replay(panel, days, str(out_dir))
    print(
        json.dumps(
            {
                "output": str(out_dir),
                "variant": summary["variant"],
                "replay_days": summary["replay_days"],
                "retrain_count": summary["retrain_count"],
                "strategy_fills": summary["strategy_fills"],
                "framework_liquidation_fills": summary["framework_liquidation_fills"],
                "ending_equity": summary["post_liquidation_final"]["equity"],
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    for env_key in (
        "OMP_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
    ):
        os.environ[env_key] = "1"
    raise SystemExit(main(sys.argv))
