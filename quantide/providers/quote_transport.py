"""User-supplied public HTTPS endpoints; no model-selected host or authentication."""

from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import ssl
from urllib.parse import urlencode, urlsplit

from quantide.providers.workshop import QuoteError, Row

_MAX_BYTES = 2 * 1024**2


def validate_endpoint(plan: Row, url: str) -> str:
    if plan["source"] == "wire":
        from quantide.providers.quote_wire import origin

        if url != plan["endpoint"]:
            raise QuoteError("观察目标与已校验的方案不同。")
        origin(url)
        return url
    if plan["source"] not in {"json", "qt_text"}:
        if url:
            raise QuoteError("内置接口不需要填写地址。")
        return ""
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.hostname != parsed.netloc.lower()
        or parsed.query
        or parsed.fragment
        or not url.isascii()
        or len(url) > 500
        or "\\" in url
        or any(ord(c) < 33 for c in url)
    ):
        raise QuoteError("请填写供应商提供的 HTTPS 地址，不含账号、密钥、端口或查询参数。")
    if plan["source"] == "qt_text" and not parsed.path.endswith("/q="):
        raise QuoteError("请填写以 /q= 结尾的文本行情地址，不要附证券代码。")
    return url


def _public_ip(host: str) -> str:
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    for candidate in addresses:
        address = ipaddress.ip_address(candidate[4][0])
        if not address.is_global or address.is_multicast:
            raise QuoteError("仅支持公网 HTTPS 行情服务。")
    if not addresses:
        raise QuoteError("无法解析行情服务地址。")
    return str(addresses[0][4][0])


def _get(host: str, path: str) -> bytes:
    ip = _public_ip(host)
    context = ssl.create_default_context()
    client = http.client.HTTPSConnection(host, timeout=6, context=context)
    try:
        with socket.create_connection((ip, 443), timeout=6) as sock:
            client.sock = context.wrap_socket(sock, server_hostname=host)
            client.request(
                "GET",
                path,
                headers={
                    "Accept": "application/json, text/plain, */*",
                    "User-Agent": "millionaire/0.6",
                },
            )
            response = client.getresponse()
            if response.status in {401, 403, 429}:
                raise QuoteError("行情服务拒绝访问或已限流，请检查授权和请求频率。")
            if response.status != 200:
                raise OSError("行情接口请求失败")
            data = response.read(_MAX_BYTES + 1)
            if len(data) > _MAX_BYTES:
                raise QuoteError("行情响应过大，请缩小订阅范围。")
            return data
    finally:
        client.close()


def fetch_json(plan: Row, endpoint: str, symbols: list[str]) -> list[Row]:
    parsed = urlsplit(validate_endpoint(plan, endpoint))
    if plan["symbol_style"] == "prefix":
        symbols = [s[-2:].lower() + s[:6] for s in symbols]
    query = urlencode({plan["symbols_key"]: ",".join(symbols)}, safe=",")
    raw = _get(str(parsed.hostname), (parsed.path or "/") + "?" + query)
    payload = json.loads(raw)
    if plan["rows_key"]:
        payload = payload.get(plan["rows_key"]) if isinstance(payload, dict) else None
    if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
        raise QuoteError("行情响应中没有约定的记录列表。")
    return payload
