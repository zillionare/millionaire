"""Data-only quote adapters: the model can map fields, never provide executable code."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from typing import Any

from quantide.providers import quote_wire
from quantide.providers.workshop import (
    LIMIT_FIELDS,
    OPTIONAL_QUOTE_FIELDS,
    REQUIRED_QUOTE_FIELDS,
    QuoteError,
    Row,
    read_batch,
    snapshot,
)

FIELDS = ("asset", "ts", *REQUIRED_QUOTE_FIELDS, *OPTIONAL_QUOTE_FIELDS, *LIMIT_FIELDS)
REQUIRED_FIELDS = ("asset", "ts", *REQUIRED_QUOTE_FIELDS)
UNITS = {
    "volume": {"shares": 0.01, "lots": 1.0},
    "amount": {"yuan": 0.001, "thousand": 1.0, "wan": 10.0},
}
NAMES = {
    "json": "自有 HTTPS 行情",
    "wire": "AI 实时行情方案",
    "qt_text": "腾讯财经实时行情",
    "tushare": "Tushare 实时快照",
    "tencent": "腾讯财经演示",
}
_EXAMPLE = {
    "asset": "600000.SH",
    "ts": "2026-06-01T09:25:00",
    "open": 10,
    "high": 10,
    "low": 10,
    "price": 10,
    "prev_close": 10,
    "volume": 100,
    "amount": 100,
    "up_limit": 11,
    "down_limit": 9,
}


def digest(text: str) -> str:
    return hashlib.sha256(("quote-map-v2\0" + text).encode()).hexdigest()


def _key(key: Any) -> bool:
    return isinstance(key, str) and bool(re.fullmatch(r"[\w-]{1,64}", key))


def _contract(raw: Row) -> Row:
    fields = raw.get("fields")
    if not isinstance(fields, dict) or not set(REQUIRED_FIELDS) <= set(fields) <= set(FIELDS):
        raise QuoteError("fields 至少需要映射：" + ", ".join(REQUIRED_FIELDS))
    if not all(_key(k) for k in fields.values()) or len(set(fields.values())) != len(fields):
        raise QuoteError("每个字段必须来自独立的原始列。")
    if not _key(raw.get("symbols_key")) or (
        raw.get("rows_key") != "" and not _key(raw.get("rows_key"))
    ):
        raise QuoteError("须指定证券参数名和行情列表键；顶层列表使用空字符串。")
    if any(raw.get(key) not in options for key, options in UNITS.items()):
        raise QuoteError("请确认成交量是股还是手、成交额是元、千元还是万元。")
    if raw.get("symbol_style") not in {"suffix", "prefix"}:
        raise QuoteError("请指定证券格式 suffix 或 prefix。")
    return fields


def contract(raw: Any) -> Row:
    """Validate declarations and shrink examples to the required scalar inputs."""
    if not isinstance(raw, dict) or raw.get("source") not in NAMES:
        raise QuoteError("请根据资料编写 wire 行情声明，或选择已配置的服务。")
    if raw["source"] == "wire":
        return quote_wire.validate(raw)
    if raw["source"] == "tushare" and set(raw) == {"source"}:
        return raw
    if raw["source"] != "json":
        if set(raw) != {"source"}:
            raise QuoteError("已内置字段契约，只传 source。")
        return raw
    if set(raw) != {
        "fields",
        "source",
        "rows_key",
        "symbols_key",
        "symbol_style",
        "sample",
        *UNITS,
    }:
        raise QuoteError("仅接受字段映射、单位、查询格式和脱敏样例，不接受代码、网址或密钥。")
    fields = _contract(raw)
    sample = raw["sample"]
    if not isinstance(sample, dict) or not set(fields.values()) <= sample.keys():
        raise QuoteError("样例中缺少映射指定的原始字段。")
    selected = {key: sample[key] for key in fields.values()}
    if not all(type(v) in (str, int, float) and len(str(v)) <= 64 for v in selected.values()):
        raise QuoteError("样例字段必须为短文本或数值。")
    return {**raw, "sample": selected}


def normalize(plan: Row, raw: Row, *, live: bool = False) -> Row:
    if plan["source"] not in {"json", "wire"}:
        return raw
    try:
        fields = plan["fields"]
        asset_value = raw[fields["asset"]]
        if plan["symbol_style"] == "prefix":
            asset_value = f"{asset_value[2:]}.{asset_value[:2].upper()}"
        if live and quote_wire.pending_price(raw[fields["price"]]):
            return {"asset": asset_value, "open": 0.0}
        values = {
            "asset": raw[fields["asset"]],
            "price": raw[fields["price"]],
            "volume": raw[fields["volume"]],
            "amount": raw[fields["amount"]],
        }
        if plan["symbol_style"] == "prefix":
            symbol = values["asset"]
            values["asset"] = f"{symbol[2:]}.{symbol[:2].upper()}"
        values["ts"] = raw[fields["ts"]]
        for key in (*REQUIRED_QUOTE_FIELDS, *OPTIONAL_QUOTE_FIELDS, *LIMIT_FIELDS):
            if key not in fields:
                continue
            if isinstance(raw[fields[key]], bool):
                raise ValueError(key)
            values[key] = float(raw[fields[key]])
        for key, factors in UNITS.items():
            values[key] *= factors[plan[key]]
        stamp = str(values["ts"])
        if re.fullmatch(r"[0-9]{14}", stamp):
            values["ts"] = dt.datetime.strptime(stamp, "%Y%m%d%H%M%S").isoformat()
        return values
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
        raise QuoteError("原始报价缺列或类型错误，请核对字段映射。") from exc


def verify(plan: Row) -> None:
    """Only sample schema and semantics; never treat this as live evidence."""
    if plan["source"] == "wire":
        quote_wire.verify(plan)
        return
    if plan["source"] == "qt_text":
        from quantide.providers.qt_text import example

        sample = example()
        if sample["open"] != 10 or sample["price"] != 10.1 or sample["amount"] != 100.51:
            raise QuoteError("文本行情样例的开盘价、最新价或成交额不一致。")
        return
    row = snapshot(normalize(plan, plan.get("sample", _EXAMPLE)))
    if plan["source"] == "json":
        # A reference sample of equal values must not mask reused price columns.
        raw = {**plan["sample"], plan["fields"]["price"]: row["price"] + 0.01}
        changed = normalize(plan, raw)
        if changed["price"] == row["price"] or changed["open"] != row["open"]:
            raise QuoteError("开盘价不能随最新价变化。")


def parse_plan(text: str) -> Row:
    try:
        plan = contract(json.loads(text))
        verify(plan)
        return plan
    except (TypeError, json.JSONDecodeError, RecursionError) as exc:
        raise QuoteError("无法解析行情映射。") from exc


class Feed:
    """The same first-party implementation is used during observation and after opt-in."""

    def __init__(self, plan: Row, endpoint: str) -> None:
        from quantide.providers.quote_transport import validate_endpoint

        self.plan = plan
        self.endpoint = validate_endpoint(plan, endpoint)
        self.client: Any = None
        self._wire = quote_wire.WireFeed(plan) if plan["source"] == "wire" else None
        self._text = None
        if plan["source"] == "qt_text":
            from quantide.providers.qt_text import TextFeed

            self._text = TextFeed(self.endpoint)

    def _vendor(self) -> Any:
        if self.plan["source"] == "tushare":
            from quantide.data.fetchers.tushare_realtime import TushareRealtimeFetcher

            return TushareRealtimeFetcher()
        from quantide.data.fetchers.tencent import TencentDataFetcher

        return TencentDataFetcher()

    def fetch(self, symbols: list[str]) -> list[Row]:
        if self._wire is not None:
            return self._wire.fetch(symbols)
        if self._text is not None:
            return self._text.fetch(symbols)
        if self.plan["source"] == "json":
            from quantide.providers.quote_transport import fetch_json

            return fetch_json(self.plan, self.endpoint, symbols)
        if self.client is None:
            self.client = self._vendor()
        quotes = self.client.fetch_quote_snapshot(symbols)
        return [dict(row, asset=asset) for asset, row in quotes.items()]

    def normalize(self, row: Row) -> Row:
        return normalize(self.plan, row, live=True)

    def batch(self, symbols: list[str]) -> list[Row]:
        if wire := self._wire:
            return read_batch(
                lambda keys: wire.fetch(keys, capture=True), self.normalize, symbols, live=True
            )
        return read_batch(self.fetch, self.normalize, symbols, live=True)

    def take_payload(self) -> bytes | None:
        """Drain only model-authored public wire responses, never credentialed feeds."""
        if self._wire is None:
            return None
        raw, self._wire.payload = self._wire.payload, None
        return raw


def binding(source: str, endpoint: str) -> str:
    return digest(source + "\0" + endpoint)


def selected_feed() -> Feed:
    from quantide.config.realtime_source import workshop_choice

    setting = workshop_choice()
    source, endpoint = setting.get("plan", ""), setting.get("endpoint", "")
    if not isinstance(source, str) or not isinstance(endpoint, str):
        raise QuoteError("实时行情配置损坏。")
    if setting.get("identity") != binding(source, endpoint):
        raise QuoteError("实时行情配置已改变，请重新验证。")
    return Feed(parse_plan(source), endpoint)


def selected_publisher() -> Any:
    from quantide.providers.extensions import publish_quotes
    from quantide.providers.workshop import WorkshopPublisher
    from quantide.service.market_data_hub import market_data_hub

    feed = selected_feed()
    return WorkshopPublisher(
        feed.fetch,
        feed.normalize,
        publish_quotes,
        market_data_hub.subscribed_symbols,
        retry_open=feed.plan["source"] in {"wire", "qt_text"},
    )
