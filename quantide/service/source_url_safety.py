"""User-supplied documentation URLs: SSRF guard, confirmation copy and safety diagnostics."""

from __future__ import annotations

import ipaddress
import re
import socket
import ssl
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit, urlunsplit

MAX_URL_LENGTH = 512
URL_PATTERN = re.compile(r"https?://[^\s<>\"'\u3000-\u303f\uff00-\uffef]+", re.IGNORECASE)
_TRAILING = ".,;:!?)]}"

#: Plain-language notice shown before the user approves reading a URL.
SAFETY_WARNINGS = (
    "请先确认：这个网址是你主动信任的来源，并确认要按它的说明接入这个数据源。",
    "网页可能由任何人编写：它可能不是官方文档，也可能是别人伪造的“教程”页面。",
    "网页可能诱导 AI 编造字段，或安装来源不明的额外扩展组件；这些组件可能包含恶意代码或偷取数据。",
    "系统会自动读取网页文字作参考资料，不会直接执行网页里的代码，"
    "但 AI 仍可能按网页建议写出插件并请求安装额外扩展组件。",
    "如果页面要求你粘贴密钥、关闭杀毒软件、执行命令或下载安装未知程序，请立即中止。",
    "请只使用你信任的官方文档或你确认过的公开仓库页面；确认前可先生成“网址安全检查诊断”并复制给其他工具或懂技术的朋友核对。",
)


def extract_urls(text: str) -> tuple[str, ...]:
    """Find http(s) URLs in a user message, preserving their original text."""
    found: list[str] = []
    for match in URL_PATTERN.findall(str(text or "")):
        cleaned = match.rstrip(_TRAILING)
        if cleaned and cleaned not in found:
            found.append(cleaned)
    return tuple(found)


def redact_url(url: str) -> str:
    """Hide query, fragment and userinfo so diagnostics do not copy secrets around."""
    parsed = urlsplit(url.strip())
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    # ``urlsplit`` defers port parsing; malformed or out-of-range ports raise
    # here. Diagnostics must still render a redacted URL and report the syntax
    # problem instead of turning the page into a 500.
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = host + (f":{port}" if port and port != 443 else "")
    query = "[已隐藏查询参数]" if parsed.query else ""
    fragment = "[已隐藏片段]" if parsed.fragment else ""
    return urlunsplit((parsed.scheme, netloc, parsed.path, query, fragment))


def url_syntax_error(url: str) -> str | None:
    """Reject anything that is not a plain public HTTPS URL before any network call."""
    text = str(url or "").strip()
    if not text:
        return "网址为空。"
    if len(text) > MAX_URL_LENGTH:
        return f"网址过长（超过 {MAX_URL_LENGTH} 个字符）。"
    if not text.isascii() or any(ord(c) < 33 or ord(c) == 127 for c in text):
        return "网址必须是不含空格和控制字符的 ASCII 地址。"
    parsed = urlsplit(text)
    if parsed.scheme.lower() != "https":
        return "只支持公开 HTTPS 网址。"
    if parsed.username or parsed.password:
        return "网址不能包含账号、密码或密钥。"
    if not parsed.hostname:
        return "网址缺少主机名。"
    try:
        port = parsed.port
    except ValueError:
        return "网址端口无效。"
    if port not in (None, 443):
        return "只支持标准 HTTPS 端口 443。"
    return None


def _resolve_host(host: str, port: int = 443) -> tuple[str, ...]:
    """Resolve a hostname to every address the system would try."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return tuple(dict.fromkeys(str(item[4][0]) for item in infos if item[4]))


def _address_is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    return bool(ip.is_global and not ip.is_multicast)


def _public_host(host: str) -> str:
    """Return the literal public IP or raise when it is not a global address."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        lowered = host.lower()
        if lowered == "localhost" or lowered.endswith((".localhost", ".local", ".internal")):
            raise ValueError("不能读取内网、回环或链路本地地址。") from None
        raise
    if not _address_is_public(str(address)):
        raise ValueError("不能读取内网、回环或链路本地地址。")
    return str(address)


def validate_public_url(
    url: str, *, resolver: Callable[[str, int], tuple[str, ...]] | None = None
) -> str:
    """Return a public IP for ``url`` or raise ``ValueError`` with a safe reason."""
    if error := url_syntax_error(url):
        raise ValueError(error)
    host = (urlsplit(url.strip()).hostname or "").rstrip(".")
    try:
        return _public_host(host)
    except ValueError as exc:
        if "不能读取" in str(exc):
            raise
    try:
        addresses = tuple((resolver or _resolve_host)(host, 443))
    except OSError as exc:
        raise ValueError("无法解析网址主机名。") from exc
    if not addresses:
        raise ValueError("无法解析网址主机名。")
    for address in addresses:
        try:
            _public_host(str(address))
        except ValueError as exc:
            raise ValueError("不能读取内网、回环或链路本地地址。") from exc
    return str(addresses[0])


def _pairs(items: Any) -> str:
    """Flatten ``getpeercert()`` RDNs, including its nested one-element tuples."""
    rows: list[str] = []
    for item in items or ():
        if not isinstance(item, (tuple, list)):
            continue
        if len(item) == 2 and not isinstance(item[0], (tuple, list)):
            rows.append(f"{item[0]}={item[1]}")
            continue
        for pair in item:
            if isinstance(pair, (tuple, list)) and len(pair) == 2:
                rows.append(f"{pair[0]}={pair[1]}")
    return ", ".join(rows)


def _certificate_probe(
    host: str, address: str, port: int = 443, timeout: float = 3.0
) -> dict[str, Any]:
    """Check the TLS certificate of ``host`` at a public address."""
    context = ssl.create_default_context()
    try:
        with socket.create_connection((address, port), timeout=timeout) as raw:
            with context.wrap_socket(raw, server_hostname=host) as sock:
                cert: dict[str, Any] = dict(sock.getpeercert() or {})
    except ssl.SSLCertVerificationError as exc:
        return {
            "checked": True,
            "valid": False,
            "message": (
                f"TLS 证书校验失败（可能已过期、自签名或域名不匹配）：{exc.verify_message or exc}"
            ),
        }
    except (OSError, ssl.SSLError, TimeoutError) as exc:
        return {"checked": True, "valid": False, "message": f"无法完成 TLS 检查：{exc}"}
    subject = _pairs(cert.get("subject"))
    issuer = _pairs(cert.get("issuer"))
    return {
        "checked": True,
        "valid": True,
        "subject": subject,
        "issuer": issuer,
        "not_after": str(cert.get("notAfter") or ""),
        "message": "TLS 证书与域名校验通过。",
    }


def _domain_features(host: str) -> list[str]:
    features = []
    if host.startswith("xn--") or ".xn--" in host:
        features.append("域名含 punycode（xn--）编码，需警惕外形相似的仿冒域名")
    try:
        ipaddress.ip_address(host)
        features.append("网址直接使用 IP 地址而不是域名")
    except ValueError:
        pass
    if host.count("-") >= 2:
        features.append("域名含多个连字符，可能是仿冒或临时域名")
    if len(host) > 40:
        features.append("域名较长，请逐字核对拼写")
    if not features:
        features.append("未发现明显的域名格式异常（这不代表域名可信）")
    return features


def _generic_risks() -> list[str]:
    return [
        "任何人都能注册域名和发布网页；系统不维护官方域名白名单，无法替你确认该网站是否属于官方机构，"
        "请对照官方渠道逐字核对域名。",
        "网页可能诱导安装额外扩展组件或写入插件；这些组件可能包含恶意代码，"
        "安装前请确认名称、版本和来源。",
        "本地无法查询域名注册人或注册时间等注册信息（未连接外部 whois/RDAP 服务），"
        "请通过域名注册查询机构另行核对。",
        "网页内容只是参考资料，读取成功不代表数据源已通过验证；请以风洞和实际数据读取结果为准。",
    ]


def _tls_lines(
    host: str, address: str, probe: Callable[..., dict[str, Any]]
) -> tuple[str, str | None]:
    try:
        cert = probe(host, address, 443, 3.0)
    except Exception as exc:  # diagnostics must never crash the page
        cert = {"valid": False, "message": f"TLS 检查异常：{exc}"}
    if not cert.get("valid"):
        return "TLS 证书：校验未通过", f"TLS 证书问题：{cert.get('message') or '校验未通过'}"
    parts = [
        "TLS 证书：校验通过",
        f"颁发给 {cert['subject']}" if cert.get("subject") else "",
        f"签发者 {cert['issuer']}" if cert.get("issuer") else "",
        f"有效期至 {cert.get('not_after') or '未知'}",
    ]
    return "；".join(p for p in parts if p), None


def _facts_for(
    parsed: Any, text: str, host: str, resolver: Any, cert_probe: Any
) -> tuple[list[str], list[str]]:
    risks: list[str] = []
    facts: list[str] = []
    if parsed.query:
        risks.append("网址带有查询参数，可能包含追踪信息或密钥，请勿把完整网址发给无关人员。")
    if parsed.path.lower().endswith(
        (".exe", ".msi", ".bat", ".cmd", ".sh", ".py", ".zip", ".rar", ".7z", ".tar.gz")
    ):
        risks.append("网址指向可执行文件或压缩包，下载和运行前请格外谨慎。")
    try:
        address = validate_public_url(text, resolver=resolver)
    except ValueError as exc:
        risks.append(f"读取会被拒绝：{exc}（若解析到内网、回环或链路本地地址，属于高风险）。")
        facts.append(f"DNS 解析：不可用（{exc}）")
        facts.append("TLS 证书：未检查（DNS 未解析到公网地址）")
        return risks, facts
    facts.append(f"DNS 解析：{address}（公网地址）")
    line, problem = _tls_lines(host, address, cert_probe or _certificate_probe)
    facts.append(line)
    if problem:
        risks.append(problem)
    return risks, facts


def diagnose_url(
    url: str,
    *,
    resolver: Callable[[str, int], tuple[str, ...]] | None = None,
    cert_probe: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Collect available local facts and plain-language risk hints for one URL."""
    text = str(url or "").strip()
    error = url_syntax_error(text)
    display = redact_url(text) if text else ""
    parsed = None if error else urlsplit(text)
    host = (parsed.hostname or "") if parsed else ""
    risks = [f"网址不合规：{error}读取该网址会被拒绝。"] if error else []
    facts: list[str] = []
    if parsed is not None:
        found, facts = _facts_for(parsed, text, host, resolver, cert_probe)
        risks.extend(found)
    risks.extend(_generic_risks())
    if host:
        facts.append("域名特征：" + "；".join(_domain_features(host)))
    facts.insert(0, f"主机名：{host or '无'}")
    return {"url": display, "host": host, "risks": risks, "facts": facts, "valid": error is None}


def format_diagnostic(result: dict[str, Any]) -> str:
    """Render a plain-text block a user can copy and paste into another AI."""
    lines = [
        "网址安全检查诊断（仅列出本地能查到的情况和通用风险提示，不构成安全保证；",
        "可复制给其他 AI 或懂技术的人做独立判断）",
        f"网址：{result.get('url', '')}",
        "",
        "可能的安全隐患：",
    ]
    lines.extend(f"- {item}" for item in result.get("risks") or [])
    lines.append("")
    lines.append("本地基础检查：")
    lines.extend(f"- {item}" for item in result.get("facts") or [])
    return "\n".join(lines) + "\n"
