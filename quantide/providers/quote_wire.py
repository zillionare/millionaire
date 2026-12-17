"""Interpret a bounded, model-authored wire description. No expressions or SDKs."""

from __future__ import annotations

import json
import re
import threading
from urllib.parse import urlsplit

from quantide.core.market_time import market_now
from quantide.providers import quote_transport
from quantide.providers.workshop import SYMBOL, QuoteError, Row, request_slot, snapshot

# Egress policy only. No URL templates, request parameters, field maps or samples.
ORIGINS = {
    "qt.gtimg.cn": "腾讯财经",
    "hq.sinajs.cn": "新浪财经",
    "push2.eastmoney.com": "东方财富",
}
_COUNT = 256
_PATH = re.compile(r"/[a-zA-Z0-9_./-]{0,80}(?:\?[a-zA-Z_][a-zA-Z0-9_]{0,24})?=")
_INDEX = re.compile(r"(0|[1-9][0-9]{0,2})(?:([/:])(0|[1-9][0-9]?))?")
_KEY = re.compile(r"[A-Za-z0-9_]{1,64}")


def origin(endpoint: str) -> str:
    """Only permit one subscription list; no arbitrary query parameters or redirects."""
    parsed = urlsplit(endpoint)
    if parsed.netloc not in ORIGINS or not endpoint.startswith("https://" + parsed.netloc + "/"):
        raise QuoteError("当前不允许向此服务发送证券代码。请换用支持的行情服务。")
    target = endpoint[len("https://" + parsed.netloc) :]
    if not _PATH.fullmatch(target) or ".." in target or "//" in target:
        raise QuoteError("只允许固定路径和一个以等号结尾的证券参数，不含其他参数。")
    return parsed.netloc


def _value(columns: list[str], selector: str) -> str:
    match = _INDEX.fullmatch(selector)
    if not match:
        raise QuoteError("文本列须使用从 0 开始的序号，可附 / 或 : 和子列序号。")
    cell = columns[int(match[1])]
    return cell.split(match[2])[int(match[3])] if match[2] else cell


def _text_row(plan: Row, record: str, *, live: bool) -> Row:
    label = ""
    if plan["prefix"]:
        header, eq, body = record.partition("=")
        if (
            not eq
            or not header.startswith(plan["prefix"])
            or not re.fullmatch(r'"[^"\r\n]*"', body)
        ):
            raise QuoteError("记录外层与方案声明不符。")
        label = header[len(plan["prefix"]) :]
        record = body[1:-1]
    columns = record.split(plan["separator"], _COUNT)
    if len(columns) > _COUNT:
        raise QuoteError("文本列过多。")
    try:
        fields = plan["fields"]
        if live and pending_price(_value(columns, fields["open"])):
            # The composite trade column can be empty before the first print.
            fields = {key: fields[key] for key in ("asset", "open")}
        return {s: label if s == "@" else _value(columns, s) for s in fields.values()}
    except IndexError as exc:
        raise QuoteError("文本记录缺少指定列或子列。") from exc


def pending_price(value: object) -> bool:
    return bool(re.fullmatch(r"(?:0+(?:\.0+)?)?", str(value).strip()))


def decode(plan: Row, text: str, *, live: bool = False) -> list[Row]:
    """Decode the declared format, allowing opening placeholders only for live data."""
    if plan["separator"]:
        records = text.split(";" if plan["prefix"] else "\n", 101)
        if len(records) > 101:
            raise QuoteError("单次返回记录过多。")
        return [_text_row(plan, line.strip(), live=live) for line in records if line.strip()]
    try:
        rows = json.loads(text)
        for key in filter(None, plan["rows_key"].split(".")):
            rows = rows[key]
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        raise QuoteError("无法读取约定的 JSON 记录列表。") from exc
    if not isinstance(rows, list) or len(rows) > 100 or not all(isinstance(r, dict) for r in rows):
        raise QuoteError("响应须为至多 100 条记录的列表。")
    return rows


def _format(plan: Row) -> None:
    if plan["encoding"] not in {"utf-8", "gb18030"} or plan["symbol_style"] not in {
        "suffix",
        "prefix",
    }:
        raise QuoteError("不支持该字符编码或证券格式。")
    if plan["separator"] not in {"", "~", ",", "|", "\t"}:
        raise QuoteError("不支持该分隔符。")
    if plan["separator"]:
        if plan["rows_key"] or not re.fullmatch(r"[a-zA-Z0-9_ ]{0,20}", plan["prefix"]):
            raise QuoteError("文本方案无需列表键，前缀只允许字母、数字、空格和下划线。")
        if "@" in plan["fields"].values() and not plan["prefix"]:
            raise QuoteError("只有带前缀的记录可从标签读取证券代码。")
    elif plan["prefix"] or not all(_KEY.fullmatch(k) for k in plan["fields"].values()):
        raise QuoteError("JSON 方案只使用原始字段名，不使用文本前缀。")
    if plan["rows_key"] and not re.fullmatch(
        r"[A-Za-z0-9_]{1,40}(?:\.[A-Za-z0-9_]{1,40})?", plan["rows_key"]
    ):
        raise QuoteError("JSON 列表键最多两层。")


def validate(plan: Row) -> Row:
    from quantide.providers.quote_plan import FIELDS, UNITS

    keys = {
        "source",
        "endpoint",
        "encoding",
        "separator",
        "prefix",
        "rows_key",
        "symbol_style",
        "fields",
        "sample",
        "evidence",
        *UNITS,
    }
    if set(plan) != keys or not all(
        isinstance(plan[k], str) for k in keys - {"fields", "evidence"}
    ):
        raise QuoteError("行情声明字段不完整或类型不正确。")
    origin(plan["endpoint"])
    if not isinstance(plan["evidence"], dict) or not plan["evidence"].get("digest"):
        raise QuoteError("方案缺少查阅记录。")
    fields = plan["fields"]
    if not isinstance(fields, dict) or set(fields) != set(FIELDS):
        raise QuoteError("每个标准行情字段都需要映射。")
    if not all(isinstance(v, str) for v in fields.values()) or len(set(fields.values())) != len(
        FIELDS
    ):
        raise QuoteError("不同字段不能重复使用同一列。")
    if any(plan[k] not in units for k, units in UNITS.items()) or len(plan["sample"]) > 3000:
        raise QuoteError("单位无效或离线样例过长。")
    _format(plan)
    return plan


def verify(plan: Row) -> None:
    from quantide.providers.quote_plan import normalize

    rows = decode(plan, plan["sample"])
    if len(rows) != 1:
        raise QuoteError("请构造一条可区分开盘价与最新价的离线记录。")
    row = snapshot(normalize(plan, rows[0]))
    if row["open"] == row["price"]:
        raise QuoteError("请构造开盘价与最新价不同的样例，再检查对应列。")


def decode_bytes(plan: Row, raw: bytes) -> list[Row]:
    """Use the same decoding and record bounds for live requests and local replay."""
    try:
        return decode(plan, raw.decode(plan["encoding"]), live=True)
    except UnicodeError as exc:
        raise QuoteError("实际响应与方案声明的编码不符。") from exc


class WireFeed:
    """Fetch only after the user has approved this version and its destination."""

    def __init__(self, plan: Row) -> None:
        self.plan = plan
        self.host = origin(plan["endpoint"])
        self._lock = threading.Lock()
        self._last = ""
        self._blocked = False
        self.payload: bytes | None = None

    def fetch(self, symbols: list[str], *, capture: bool = False) -> list[Row]:
        if not 1 <= len(symbols) <= 100 or not all(SYMBOL.fullmatch(s) for s in symbols):
            raise QuoteError("每批只能查询 1–100 只有市场后缀的证券。")
        with self._lock:
            self.payload = None
            minute = request_slot(market_now())
            if self._blocked or self._last == minute:
                return []
            self._last = minute
            if self.plan["symbol_style"] == "prefix":
                symbols = [s[-2:].lower() + s[:6] for s in symbols]
            target = self.plan["endpoint"][len("https://" + self.host) :] + ",".join(symbols)
            try:
                raw = quote_transport._get(self.host, target)
            except QuoteError:
                self._blocked = True
                raise
            if capture:
                self.payload = raw
            return decode_bytes(self.plan, raw)
