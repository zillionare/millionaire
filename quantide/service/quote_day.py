"""Forward-only quote evidence and independent raw daily reconciliation."""

from __future__ import annotations

import datetime as dt
import math
from typing import Any

from quantide.data.datasets.example_pool import EXAMPLE_POOL_30M
from quantide.providers.workshop import SYMBOL, QuoteError, Row, advances, snapshot

CLOSE = dt.time(15)
AUCTION = dt.time(9, 25)
DEFAULT_SYMBOLS = [
    symbol
    for market in (".SH", ".SZ")
    for symbol in [s for s in EXAMPLE_POOL_30M if s.endswith(market)][:6]
]
SAMPLE_RULE = "沪深两市都要有，合计至少 10 只不同证券。北交所可另选，总数不超过 100 只。"
TOLERANCE = {
    "open": 0.0001,
    "high": 0.0001,
    "low": 0.0001,
    "close": 0.0001,
    "volume": 0.01,
    "amount": 0.01,
}
MATCH_FIELDS = tuple(TOLERANCE)
KEY_FIELDS = ("open", "close")
# The realtime contract compares six fields after limit prices moved to the
# independent opening-limit service.  Four of six preserves the previously
# agreed 5/8 majority bar while keeping opening and closing values mandatory.
MIN_MATCH_FIELDS = 4
MIN_SAMPLE_PASS_RATIO = 0.8
_LABELS = {
    "open": "开盘价",
    "high": "最高价",
    "low": "最低价",
    "close": "收盘价",
    "volume": "成交量（手）",
    "amount": "成交额（千元）",
    "up_limit": "涨停价",
    "down_limit": "跌停价",
}


def sample_issue(symbols: list[str]) -> str:
    if not all(isinstance(s, str) and SYMBOL.fullmatch(s) for s in symbols):
        return "请填写带 .SH、.SZ 或 .BJ 的六位证券代码，用逗号分隔。"
    required = {s for s in symbols if s.endswith((".SH", ".SZ"))}
    if len(required) < 10 or len({s[-2:] for s in required}) != 2 or len(symbols) > 100:
        return SAMPLE_RULE
    return ""


def _seconds(stamp: dt.datetime) -> int:
    """Count trading seconds only, including late prints in each closing minute."""
    minute = stamp.time().replace(second=0, microsecond=0)
    second = 0 if minute in (dt.time(11, 30), CLOSE) else stamp.second
    return (stamp.hour * 60 + stamp.minute) * 60 + second


def _elapsed(stamp: dt.datetime) -> int:
    seconds = _seconds(stamp)
    if stamp.time() >= dt.time(13):
        seconds -= 90 * 60
    return max(seconds, 570 * 60)


def _slot(stamp: dt.datetime) -> int:
    """Auction is not a continuous-session slot. Use right-closed 30-minute windows."""
    if stamp.time() < dt.time(9, 30):
        return 0
    start = 570 if stamp.hour < 12 else 780
    offset = 0 if start == 570 else 4
    return offset + 1 + max(0, (_seconds(stamp) - start * 60 - 1) // 1800)


def accumulate(state: Row, row: Row, received: dt.datetime) -> None:
    """Retain session OHLC and cumulative endpoints; never add successive totals."""
    if row == state["assets"].get(row.get("asset"), {}).get("last"):
        return
    row = snapshot(row, received)
    if row["asset"] not in state["symbols"] or state["day"] != received.date().isoformat():
        raise QuoteError("证券或交易日与观察任务不一致。")
    evidence = state["assets"].setdefault(row["asset"], {"count": 0, "slots": [], "gap": 0})
    stamp = dt.datetime.fromisoformat(row["ts"])
    if stamp.time() < AUCTION:
        evidence["preopen_frames"] = int(evidence.get("preopen_frames", 0)) + 1
        return
    previous = evidence.get("last", {})
    if not advances(previous, row):
        return
    if previous:
        elapsed = _elapsed(stamp) - _elapsed(dt.datetime.fromisoformat(previous["ts"]))
        evidence["gap"] = max(evidence["gap"], elapsed)
    else:
        evidence["first"] = row["ts"]
        evidence["first_received"] = received.isoformat()
        evidence["auction"] = AUCTION <= received.time() < dt.time(9, 26)
        price = float(row["price"])
        evidence["bar"] = {
            "open": float(row.get("open") or price),
            "high": float(row.get("high") or price),
            "low": float(row.get("low") or price),
        }
    slot = _slot(stamp)
    if slot and slot not in evidence["slots"]:
        evidence["slots"].append(slot)
    bar = evidence["bar"]
    bar.update(
        high=max(bar["high"], row.get("high") or row["price"]),
        low=min(bar["low"], row.get("low") or row["price"]),
        close=row["price"],
        volume=row["volume"],
        amount=row["amount"],
    )
    evidence["count"] += 1
    evidence["last"] = row


def coverage_issue(asset: Row) -> str:
    if not asset.get("auction") or not asset.get("first_received"):
        return "未在 09:25 这一分钟确认开盘，可能延迟、停牌或未成交"
    last = dt.datetime.fromisoformat(asset["last"]["ts"])
    if last.time().replace(second=0, microsecond=0) != CLOSE:
        return "缺少 15:00 收盘快照"
    if asset["slots"] != list(range(1, 9)) or asset["gap"] > 180:
        return "连续交易时段未覆盖八个窗口，或相邻有效快照间隔超过 180 秒"
    return ""


def history(day: dt.date, symbols: list[str]) -> dict[str, Row]:
    """Read only local, unadjusted daily rows. No request to the candidate or backfill."""
    from quantide.data.models.daily_bars import daily_bars

    frame = daily_bars.get_bars_in_range(day, day, assets=symbols, adjust=None, eager_mode=True)
    result: dict[str, Row] = {}
    for row in frame.iter_rows(named=True):
        asset = row["asset"]
        if str(row["date"])[:10] != day.isoformat() or asset not in symbols:
            continue
        result[asset] = {} if asset in result else row
    return result


def _valid(value: Any) -> bool:
    return type(value) in (float, int) and math.isfinite(value) and value > 0


def _differences(evidence: Row, reference: Row) -> Row:
    actual = {**evidence["last"], **evidence["bar"]}
    return {
        key: [actual[key], reference[key]]
        for key, tol in TOLERANCE.items()
        if abs(actual[key] - reference[key]) > tol + 1e-9
    }


def _match_details(evidence: Row, reference: Row) -> Row:
    actual = {**evidence["last"], **evidence["bar"]}
    matched = []
    mismatched = []
    for key, tolerance in TOLERANCE.items():
        if abs(actual[key] - reference[key]) <= tolerance + 1e-9:
            matched.append(key)
        else:
            mismatched.append(key)
    return {
        "matched_fields": matched,
        "mismatched_fields": mismatched,
        "match_count": len(matched),
        "match_total": len(TOLERANCE),
        "key_fields_ok": all(key in matched for key in KEY_FIELDS),
        "passes_majority": len(matched) >= MIN_MATCH_FIELDS,
    }


def _difference_pair(key: str, values: list[float], localized: bool) -> str:
    if not isinstance(values, list) or len(values) != 2 or not all(map(_valid, values)):
        raise QuoteError("对照数据损坏，请重新观察。")
    actual, expected = values
    return f"{_LABELS[key] if localized else key} {actual}/{expected}"


def difference_lines(state: Row, *, localized: bool = False) -> list[str]:
    """Render only the checked sample and numerical pairs, never the endpoint or raw payload."""
    lines = []
    for symbol in state["symbols"]:
        fields = state["differences"].get(symbol, {})
        pairs = [_difference_pair(k, fields[k], localized) for k in TOLERANCE if k in fields]
        if pairs:
            lines.append(f"{symbol}：" + "，".join(pairs))
    return lines


def feedback_text(state: Row) -> str:
    lines = difference_lines(state)
    if not lines:
        raise QuoteError("没有可发送的样本差异。")
    day = dt.date.fromisoformat(state["day"])
    return "\n".join(
        [
            f"请分析 {day} 一日观察的差异：抽取 {len(state['symbols'])} 只证券，"
            f"{len(lines)} 只与历史日线不一致，{len(state['unverified'])} 只尚无法核实。",
            f"以下各项为实时合成值/历史未复权值。价格单位元，容差 {TOLERANCE['close']}；"
            f"volume 单位手、amount 单位千元，容差均为 {TOLERANCE['volume']}。",
            *lines,
        ]
    )


def _collect_reviews(state: Row, references: dict[str, Row]) -> tuple[dict[str, str], list[str]]:
    incomplete: dict[str, str] = {}
    waiting: list[str] = []
    for symbol in state["symbols"]:
        evidence = state["assets"].get(symbol, {})
        row = references.get(symbol, {})
        issue = coverage_issue(evidence)
        if issue:
            incomplete[symbol] = issue
        elif row.get("price_status") == "suspended":
            incomplete[symbol] = "历史记录为停牌，无法核实"
        elif row.get("price_status", "ok") != "ok" or not all(
            _valid(row.get(key)) for key in TOLERANCE
        ):
            waiting.append(symbol)
        else:
            details = _match_details(evidence, row)
            state["asset_reviews"][symbol] = details
            if diff := _differences(evidence, row):
                state["differences"][symbol] = diff
    return incomplete, waiting


def _set_match_stats(state: Row) -> tuple[int, int]:
    reviews = list(state["asset_reviews"].values())
    passing = [item for item in reviews if item["passes_majority"] and item["key_fields_ok"]]
    field_rates = {
        key: sum(key in item["matched_fields"] for item in reviews) / len(reviews)
        for key in MATCH_FIELDS
    }
    state["match_stats"] = {
        "fields": list(MATCH_FIELDS),
        "minimum_fields": MIN_MATCH_FIELDS,
        "minimum_sample_ratio": MIN_SAMPLE_PASS_RATIO,
        "eligible_assets": len(reviews),
        "passing_assets": len(passing),
        "sample_ratio": len(passing) / len(reviews) if reviews else 0.0,
        "field_rates": field_rates,
    }
    return len(passing), len(reviews)


def _unit_error(differences: Row) -> bool:
    """Recognize exact lot/share and yuan/thousand/ten-thousand conversion errors."""
    for fields in differences.values():
        for key, scales in (("volume", (100,)), ("amount", (10, 1000, 10000))):
            if key in fields:
                small, large = sorted(fields[key])
                if any(math.isclose(large, small * scale) for scale in scales):
                    return True
    return False


def reconcile(state: Row, references: dict[str, Row]) -> tuple[str, str]:
    """Only complete traded samples can prove agreement or disagreement."""
    state["differences"] = {}
    state["unverified"] = {}
    state["asset_reviews"] = {}
    state["match_stats"] = {}
    if issue := sample_issue(state["symbols"]):
        return "INCONCLUSIVE", issue
    incomplete, waiting = _collect_reviews(state, references)
    state["unverified"] = {**incomplete, **dict.fromkeys(waiting, "历史数据不完整")}
    if _unit_error(state["differences"]):
        return "FAIL", f"成交量或成交额存在单位倍数差异，{len(state['unverified'])} 只尚无法核实。"
    if state["unverified"]:
        if state["differences"]:
            return (
                "REVIEW",
                f"{len(state['differences'])} 只证券有差异，"
                f"{len(state['unverified'])} 只尚无法核实。",
            )
        if incomplete:
            return "INCONCLUSIVE", f"{len(incomplete)} 只证券无法核实，请查看采样明细。"
        return "WAITING", "等待完整的未复权日线：" + "、".join(waiting)
    passing_count, review_count = _set_match_stats(state)
    sample_pass = bool(review_count) and passing_count / review_count >= MIN_SAMPLE_PASS_RATIO
    if sample_pass:
        if state["differences"]:
            return (
                "PASS",
                f"{passing_count}/{review_count} 只证券达到多数匹配，剩余差异属于非关键字段。",
            )
        return "PASS", "观察样本的关键字段和多数数值字段一致。"
    if state["differences"]:
        return (
            "REVIEW",
            f"{passing_count}/{review_count} 只证券达到多数匹配，请人工判断差异是否合理。",
        )
    return "REVIEW", "数据结构有效，但匹配比例不足，请人工判断是否继续使用。"
