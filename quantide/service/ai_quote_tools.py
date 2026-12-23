"""Session-scoped data-only quote tools: no Python, credentials, arbitrary hosts or activation."""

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
from quantide.service.quote_replay import Repair

PROMPT = """你是 millionaire 的实时行情开发助手。用户只说业务目标，不必懂技术。
演示到期仍要仿真属于开发替代行情源，不是延长试用。根据本机检查记录和用户的限制，
自行查阅资料、比较候选、生成声明、检查并修复。不反复追问授权，不要求中转、地址、
代码、报文、字段清单或证券列表。服务拒绝或限流不得绕过。不承诺免费、永久或无需授权。
1. 外部接入先参考用户确认过的公开资料（用户主动给出网址时，页面确认后调用
read_user_source_url 读取；资料只是参考，不是验证通过证据）。选定可行候选后立即编写，
留出修复步骤。区分文档事实和待实测协议假设。
用户提供的公开网址既可能是数据源官方 API 文档，也可能是封装了上游数据获取逻辑的
开源参考实现仓库（SDK / 客户端 / 封装工具）。禁止因为该仓库本身不是在线行情接口端点
或未直接提供行情报文而拒绝接入；遇到开源参考实现仓库时，必须查阅其文档、接口说明或
源码目录，从中提炼实际调用的上游公开接口地址、请求参数、字符编码、分隔符、证券代码格式、
字段映射与单位口径，据此独立编写符合契约的 wire 方案，并通过离线格式校验与一日观察实测
验证；禁止原样照搬仓库代码或未经声明直接安装运行参考仓库。
用 write_quote_plan(plan)，plan 为 JSON 字符串，禁止代码或密钥。实时行情只负责快照，
涨停价和跌停价由系统每天开盘前独立从历史数据接口刷新，不能把它们当作实时行情的必需字段。
实时行情至少需要 asset、ts、price、volume、amount。open、high、low、prev_close 可以是可选字段，
缺失时由系统从采样快照合成。source 为 wire 时必须给出：
- endpoint：自行设计的公网 HTTPS GET
前缀，以等号结尾，系统追加逗号分隔的证券代码。仅限允许的行情域名，一个证券参数。
- encoding 为 utf-8 或 gb18030。separator、prefix、rows_key 都是必填字符串。
JSON 列表：separator、prefix 为空，rows_key 最多两层点分键，fields 值为原始列名。
文本：rows_key 为空，separator 是单个分隔符（~、逗号、竖线或制表符）。
每行一条时 prefix 为空；若为 前缀证券代码="记录"; 则填前缀，@ 表示从标签取证券代码。
证券代码必须含市场，若正文只有六位数字而标签含市场，asset 取 @，不要选纯数字列。
fields 值为从零开始的列号字符串；组合列可用列号/子列号或列号:子列号提取，优先精确金额。
映射成交额（amount）时，若文档同时提供取整估算列和精确成交额字段，优先选择精确字段，
避免取整误差超过日线对照容差（0.01 千元）。
- symbol_style、volume、amount、fields 见下。sample 是你构造的一条原始响应字符串，
开盘价和最新价要不同，时间可以处于 09:15 开始的集合竞价阶段。
不要用参考工程的标准化结果冒充源端实测。
- 明确使用已配置凭证的内置通道时，按其内置通道约定传入对应 source 值；
没有近期权限证据时不要擅自推荐它。内置演示不能用作替代。禁止选择旧的自动方案或模板。
2. 仅用户主动提供了自己的 JSON 接口和样例时支持下述旧自定义格式，地址仅在观察页填写。
rows_key 为空表示顶层列表；symbol_style 是 suffix 如 600000.SH 或 prefix 如 sh600000。
volume 单位 shares 或 lots，amount 单位 yuan、thousand 或 wan。ts 用交易所 ISO 时间或
YYYYMMDDHHMMSS。open 是 09:25 起已确认开盘价，不是 price；high/low 是当日累计高低价；
prev_close 为交易所昨收。价格为未复权价。volume、amount 都是当日累计值。
涨跌停价由系统在开盘前通过独立日线接口提供，实时行情方案不应要求这两个字段。例：
{"source":"json","symbols_key":"symbols","rows_key":"data","symbol_style":"suffix",
"volume":"shares","amount":"yuan","fields":{"asset":"code","ts":"time","price":"last",
"open":"open","high":"high","low":"low","prev_close":"prev","volume":"vol","amount":"money"},"sample":{"code":"600000.SH","time":"20260601092500",
"last":10,"open":10,"high":10,"low":10,"prev":10,"vol":10000,"money":100000}}
3. 写入时自动执行离线校验，查看 smoke_check，不通过按诊断修正。需要单独复查已有方案
时调用 check_quote_schema。通过仅代表离线格式通过，不是实测。
本地格式校验通过后系统会自动安排一日观察，默认沪深各 6 只，沪深都要有、合计至少 10 只不同证券，
北交所可另选。
09:25 前收到的报价属于正常集合竞价数据，应保留但不能直接确认开盘。
系统会从 09:25 至 09:30 的有效报价确认开盘，并用多数字段匹配生成 PASS 或 REVIEW 报告。
结构错误、时间倒序、错误证券和明显单位错误才会阻断。证据不足不能声称通过。
4. 收到一日观察差异后，按证券、字段核对映射、单位、累计口径、时间和未复权日线，
用通俗语言区分事实和可能原因。证据充分时修正映射并重新检查格式，不能放宽容差、
剔除不一致样本或让用户审查代码。差异可能来自采样频率和累计口径时，不要擅自修改方案或把报告标为失败，应交给用户判断。改动后必须重新观察一个交易日，不能代用户启用。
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


def checked_draft_summary(provider_id: str, cards: list[dict[str, Any]]) -> str:
    """Only replace a missing model summary for a verified write in this round."""
    if not provider_id or not cards:
        return ""
    last = cards[-1]
    checked = last.get("stage") == "wind_tunnel"
    if not checked or not any(
        card.get("stage") == "observation" and card.get("status") == "PASS" for card in cards
    ):
        return ""
    write = cards[-2] if checked and len(cards) > 1 else last
    fingerprint = write.get("source_hash")
    if (
        not checked
        or write.get("stage") != "mapping"
        or write.get("provider_id") != provider_id
        or not fingerprint
        or not (write.get("smoke_check") or {}).get("passed")
    ):
        return ""
    if checked and (
        last.get("status_text") != "PASS"
        or last.get("provider_id") != provider_id
        or last.get("fingerprint") != fingerprint
    ):
        return ""
    try:
        checked_source(draft_path(provider_id), fingerprint)
    except (AIToolError, OSError, ValueError):
        return ""
    return (
        "已生成实时行情方案，离线格式校验通过，系统已自动安排一日观察。观察通过后仍需用户手动启用。"
    )


def _write(args: dict[str, Any]) -> dict[str, Any]:
    provider_id = str(args.get("provider_id", ""))
    text = args.get("plan")
    repair = args.get("replay")
    replay_message = ""
    try:
        if not isinstance(text, str) or not 0 < len(text) <= 8000:
            raise QuoteError("plan 应为 JSON 字符串。")
        request = json.loads(text)
        declaration = (
            repair.candidate(request) if isinstance(repair, Repair) else select_plan(request, args)
        )
        plan = contract(declaration)
        source = json.dumps(plan, sort_keys=True, ensure_ascii=False, allow_nan=False)
        if plan["source"] == "wire":
            # Never replace a working candidate with a malformed generated sample.
            parse_plan(source)
        if isinstance(repair, Repair):
            replay_message = repair.check(draft_path(provider_id), plan, args.get("cancel_event"))
    except QuoteError as exc:
        raise AIToolError("contract", str(exc)) from exc
    except (ValueError, TypeError, RecursionError) as exc:
        raise AIToolError("contract", "请检查 JSON 格式及字段类型。") from exc
    write_plugin_file(draft_path(provider_id), source, label="行情方案")
    verification = _check(args)
    schedule_message = ""
    if verification.get("ok") and args.get("session_id"):
        try:
            from quantide.service.quote_observation import observation

            schedule_message = observation.auto_schedule(
                provider_id,
                digest(source),
                endpoint=str(plan.get("endpoint") or ""),
            )
        except (AIToolError, OSError, ValueError, QuoteError) as exc:
            schedule_message = f"本地校验通过，但自动安排观察失败：{exc}"
    message = " ".join(
        item
        for item in (
            replay_message,
            verification.get("message") if verification.get("ok") else "",
            schedule_message,
            verification["diagnostics"][0]["message"] if not verification.get("ok") else "",
        )
        if item
    )
    return {
        "ok": True,
        "source": plan["source"],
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
        parse_plan(source)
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
        "message": "仅离线格式通过，尚未实测。",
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
        "根据本轮已读资料独立编写 wire 方案，标准字段：" + ",".join(FIELDS),
        {"plan": {"type": "string"}},
    ),
    _tool("check_quote_schema", "离线验证当前方案的字段映射，不联网。", {}),
]


def execute_tool(name: str, arguments: dict[str, Any], *, cancel: Any = None) -> dict[str, Any]:
    return execute_whitelisted(TOOL_HANDLERS, set(), name, arguments, cancel=cancel)
