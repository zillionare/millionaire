"""Session-scoped data-only quote tools: no Python, credentials, URLs or activation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from quantide.config.paths import ensure_app_config_dir
from quantide.core.atomic_files import read_json_dict, write_json
from quantide.providers.quote_plan import FIELDS, contract, digest, parse_plan
from quantide.providers.workshop import QuoteError
from quantide.service.ai_quote_selection import select_plan
from quantide.service.ai_tool_support import (
    AIToolError,
    artifact_root,
    execute_whitelisted,
    target_path,
    write_plugin_file,
)

PROMPT = """你是 millionaire 的实时行情接入助手。用户无需编程。只生成数据映射，不生成或执行代码。
先做不联网的可验证工作。用户已说明授权时沿用，不反复索要证明，不擅自认定许可或禁止。
已知格式直接创建并校验草稿，未知接口只问阻塞下一步的最少信息，不让用户填整张字段表。
禁止索取密钥、编造接口、修改试用期限、用历史插件冒充实时数据。
1. 从用户目标出发，不要求用户先知道供应商。write_quote_plan(plan) 的 plan 是 JSON 字符串。
用户要替代即将到期的实时源、30 天后继续仿真或让你选源，未指定新来源时，
直接调用 write_quote_plan，plan 为 {"source":"auto"}，再调用 check_quote_schema。
不把旧来源当成新来源偏好，不要向用户索要网址、样例、字段或代码，不推荐续期或内置演示。
用户明确排除某来源时用 exclude，如要求更换演示的上游公司或不用腾讯时，
用 {"source":"auto","exclude":["qt_text"]}；不使用 Tushare 则排除 "tushare"。
尊重其他限制，不能满足时只询问必要的业务选择。无匹配时不要擅自撤销排除条件。
简短说明推荐原因、权限要求、是否仍为同一供应商及下一步，不许承诺永久免费。
用户明确指定来源时按要求接入。内置实时源只需 {"source":"tushare"}
（需 rt_k 和同日涨跌停权限）或 {"source":"tencent"}（仅用户明确要用内置演示时，不能续期）。
用户指定接入腾讯财经、个人接入腾讯、qt.gtimg.cn
或 v_sh…~ 文本时，使用 {"source":"qt_text"}。仅知道来源名称就足够，系统自动配置地址、
字段、单位和沪深样本。即便旧回复要求用户提供这些信息，也以本契约为准。
立即调用 write_quote_plan 和 check_quote_schema，不要求中转、服务器地址、样例、
字段清单、证券代码或用户编程。系统已支持时间、量额、开高低和涨跌停价，不自行估算。
通过后只需告诉用户“腾讯行情方案已准备好，尚未实测。请确认使用权限，点「安排一日观察」。”
不要展示网址、内部标识或技术配置。模型不代为取数或启用。
每个任务每分钟最多一批 100 只。拒绝访问或限流就停止，不绕过限制。
2. 仅自定义 JSON 接口需要用户填写地址。支持公网 HTTPS GET 返回字典列表，证券以逗号分隔。
不把地址、认证信息写入工具。用脱敏样例、字段说明生成如下映射，缺失信息先询问，不猜测。
rows_key 为空表示顶层列表；symbol_style 是 suffix 如 600000.SH 或 prefix 如 sh600000。
volume 单位 shares 或 lots，amount 单位 yuan、thousand 或 wan。ts 用交易所 ISO 时间或
YYYYMMDDHHMMSS。open 是 09:25 起已确认开盘价，不是 price；high/low 是当日累计高低价；
prev_close 为交易所昨收。价格、涨跌停为未复权价。volume、amount 都是当日累计值。例：
{"source":"json","symbols_key":"symbols","rows_key":"data","symbol_style":"suffix",
"volume":"shares","amount":"yuan","fields":{"asset":"code","ts":"time","price":"last",
"open":"open","high":"high","low":"low","prev_close":"prev","volume":"vol","amount":"money",
"up_limit":"up","down_limit":"down"},"sample":{"code":"600000.SH","time":"20260601092500",
"last":10,"open":10,"high":10,"low":10,"prev":10,"vol":10000,"money":100000,"up":11,"down":9}}
3. 写入后必须调用 check_quote_schema，不通过按诊断修正。仅代表离线格式通过，不是实测。
请用户安排一日观察，默认沪深各 6 只，沪深都要有、合计至少 10 只不同证券，北交所可另选。
只有系统对照通过后，用户才能在页面选择启用。证据不足不能声称通过。
4. 收到一日观察差异后，按证券、字段核对映射、单位、累计口径、时间和未复权日线，
用通俗语言区分事实和可能原因。证据充分时修正映射并重新检查格式，不能放宽容差、
剔除不一致样本或让用户审查代码。改动后必须重新观察一个交易日，不能代用户启用。
无法支持的协议或缺字段须如实说明，不要退回写 Python。"""


def draft_root() -> Path:
    path = ensure_app_config_dir() / "quote_drafts"
    if path.is_symlink():
        raise AIToolError("path_escape", "草稿目录不能是符号链接。")
    return artifact_root(path)


def draft_path(provider_id: str) -> Path:
    path = target_path(draft_root(), provider_id, label="quote_provider").with_suffix(".json")
    if path.is_symlink():
        raise AIToolError("path_escape", "行情方案不能是符号链接。")
    return path


def checked_source(path: Path, expected: str) -> str:
    source = path.read_text(encoding="utf-8")
    check = read_json_dict(path.with_suffix(".schema.json"))
    if check.get("fingerprint") != expected or digest(source) != expected:
        raise ValueError("方案已变更或未通过格式校验，请重新校验。")
    parse_plan(source)
    return source


def _write(args: dict[str, Any]) -> dict[str, Any]:
    provider_id = str(args.get("provider_id", ""))
    text = args.get("plan")
    try:
        if not isinstance(text, str) or not 0 < len(text) <= 8000:
            raise QuoteError("plan 应为 JSON 字符串。")
        declaration, reason = select_plan(json.loads(text), args.get("limits", []))
        plan = contract(declaration)
        source = json.dumps(plan, sort_keys=True, ensure_ascii=False, allow_nan=False)
    except QuoteError as exc:
        raise AIToolError("contract", str(exc)) from exc
    except (ValueError, TypeError, RecursionError) as exc:
        raise AIToolError("contract", "请检查 JSON 格式及字段类型。") from exc
    write_plugin_file(draft_path(provider_id), source, label="行情方案")
    verification = _check(args)
    message = verification.get("message") or verification["diagnostics"][0]["message"]
    return {
        "ok": True,
        "source": plan["source"],
        "recommendation": reason,
        "provider_id": provider_id,
        "source_hash": digest(source),
        "smoke_check": {"passed": verification["ok"], "message": message},
        "message": message,
    }


def _check(args: dict[str, Any]) -> dict[str, Any]:
    provider_id = str(args.get("provider_id", ""))
    path = draft_path(provider_id)
    source = path.read_text(encoding="utf-8")
    try:
        plan = parse_plan(source)
    except QuoteError as exc:
        return {
            "ok": False,
            "provider_id": provider_id,
            "status": "FAIL",
            "diagnostics": [{"code": "schema", "message": str(exc)}],
        }
    fingerprint = digest(source)
    write_json(path.with_suffix(".schema.json"), {"fingerprint": fingerprint})
    return {
        "ok": True,
        "provider_id": provider_id,
        "status": "PASS",
        "fingerprint": fingerprint,
        "message": (
            "腾讯财经已自动配置，样例检查通过，尚未实测。无需填写地址。"
            if plan["source"] == "qt_text"
            else "仅离线格式通过，尚未实测。"
        ),
    }


def _tool(name: str, description: str, fields: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": fields,
                "required": list(fields),
                "additionalProperties": False,
            },
        },
    }


TOOL_HANDLERS = {"write_quote_plan": _write, "check_quote_schema": _check}
TOOL_SCHEMAS = [
    _tool(
        "write_quote_plan",
        '未指定来源的替代需求用 {"source":"auto"}，可加 exclude。自定义 JSON 字段：'
        + ",".join(FIELDS),
        {"plan": {"type": "string"}},
    ),
    _tool("check_quote_schema", "离线验证当前方案的字段映射，不联网。", {}),
]


def execute_tool(name: str, arguments: dict[str, Any], *, cancel: Any = None) -> dict[str, Any]:
    return execute_whitelisted(TOOL_HANDLERS, set(), name, arguments, cancel=cancel)
