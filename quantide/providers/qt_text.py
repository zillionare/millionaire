"""Declarative, user-authorized QT-format snapshots. No script evaluation or redirects."""

from __future__ import annotations

import re
import threading
from urllib.parse import urlsplit

from quantide.core.market_time import market_now
from quantide.data.fetchers.tencent import TencentDataFetcher, to_tencent_symbol
from quantide.providers import quote_transport
from quantide.providers.workshop import SYMBOL, QuoteError, Row, request_slot, snapshot

DEFAULT_ENDPOINT = TencentDataFetcher.QUOTE_URL.format("")
_RECORD = re.compile(r'v_((?:sh|sz|bj)[0-9]{6})="([^";\r\n]+)"')


def _record(line: str) -> Row | None:
    match = _RECORD.fullmatch(line)
    if not match:
        raise QuoteError("不是完整的腾讯格式行情文本。请检查接口是否返回完整快照。")
    fields = match[2].split("~")
    if len(fields) < 49 or fields[2] != match[1][2:]:
        raise QuoteError("记录缺列或代码不一致，请使用含涨跌停价的完整行情。")
    if any(fields[i] in {"", "0", "0.0", "0.00", "0.000"} for i in (3, 5)):
        return None
    parsed = TencentDataFetcher._parse_quote_line(line)
    if not parsed:
        raise QuoteError("无法读取最新成交价。")
    symbol, row = parsed
    # The composite price/lots/yuan column avoids rounding to whole ten-thousands.
    if fields[35]:
        try:
            _, lots, yuan = fields[35].split("/")
            if float(lots) != row["volume"]:
                raise QuoteError("快照两处累计成交量不一致。")
            row["amount"] = float(yuan) / 1000
        except QuoteError:
            raise
        except ValueError as exc:
            raise QuoteError("快照的累计量额格式不正确。") from exc
    return snapshot(dict(row, asset=symbol))


def parse(raw: bytes) -> list[Row]:
    try:
        text = raw.decode("gb18030")
    except UnicodeError as exc:
        raise QuoteError("文本行情编码不正确，请使用 GBK 格式。") from exc
    rows = []
    for line in text.split(";"):
        if line.strip() and (row := _record(line.strip())):
            rows.append(row)
    return rows


def example() -> Row:
    """Run the actual decoder during offline checks, not just the canonical schema."""
    fields = [""] * 49
    fields[:7] = ["1", "样例", "600000", "10.1", "10", "10", "100"]
    fields[30] = "20260601100000"
    fields[33:36] = ["10.2", "9.9", "10.1/100/100510"]
    fields[37] = "10"
    fields[47:49] = ["11", "9"]
    return parse(('v_sh600000="' + "~".join(fields) + '";').encode("gbk"))[0]


class TextFeed:
    """Batch once per polling slot. Refusal or throttling stops this feed instance."""

    def __init__(self, endpoint: str) -> None:
        self._url = urlsplit(quote_transport.validate_endpoint({"source": "qt_text"}, endpoint))
        self._lock = threading.Lock()
        self._minute = ""
        self._blocked = False

    def fetch(self, symbols: list[str]) -> list[Row]:
        if not 1 <= len(symbols) <= 100 or not all(SYMBOL.fullmatch(s) for s in symbols):
            raise QuoteError("请一次订阅 1–100 只有市场后缀的证券。")
        with self._lock:
            minute = request_slot(market_now())
            if self._blocked or minute == self._minute:
                return []
            self._minute = minute
            query = ",".join(to_tencent_symbol(s) for s in symbols)
            try:
                raw = quote_transport._get(str(self._url.hostname), self._url.path + query)
            except QuoteError:
                self._blocked = True
                raise
            return parse(raw)
