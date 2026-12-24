"""Public dataset contract and realtime handoff for provider authoring."""

from typing import Any

from quantide.data.datasets.schema import SCHEMAS
from quantide.service.ai_quote_selection import replacement_request

REALTIME_GUIDANCE = """你说的是**实时行情**。历史数据插件不能为仿真账户提供实时报价。

30 天期限只适用于 millionaire 内置演示。接替演示不需要修改试用期。

请新建**实时行情源会话**，可以直接说“演示到期后我还想继续跑仿真，帮我找个替代方案”。
不必指定供应商，也不要发送密钥。
工坊会自动检查字段，独立观察一个交易日后对照历史日线。验证通过才可选择使用。"""


def realtime_request(messages: list[dict[str, Any]]) -> bool:
    """Route unambiguous quote requests, including continuations of a trial question."""
    for row in reversed(messages):
        if row.get("role") != "user":
            continue
        text = "".join(str(row.get("content") or "").lower().split())
        if replacement_request(text):
            return True
        if any(
            x in text
            for x in ("历史", "日线", "bars:", "30分钟线", "交易日历", "证券列表", "csv", *SCHEMAS)
        ):
            return False
        if "腾讯" in text and any(x in text for x in ("30天", "试用", "演示", "到期", "30日后")):
            return True
        if any(
            x in text
            for x in (
                "实时行情",
                "实时数据源",
                "实时快照",
                "盘中快照",
                "实时报价",
                "quote-provider",
                "rt_k",
            )
        ):
            return True
        # Unrelated follow-ups are not an instruction to repeat the handoff.
        if not any(word in text for word in ("继续", "重试", "再试", "修复", "试用", "到期")):
            return False
    return False


def no_comparable_rows(kind: str, result: dict[str, Any]) -> bool:
    return (
        kind == "data_provider"
        and result.get("status") == "INCONCLUSIVE"
        and (result.get("coverage") or {}).get("rows_compared") == 0
    )


def provider_contract() -> str:
    """Derive names, keys and dtypes from the same declarations as the checker."""
    lines = [
        "先区分历史数据集和实时行情。内置 30 天演示、盘中快照和仿真报价走实时扩展，",
        "不能用历史 Provider 代替，也不能延长试用。仅实时需求不调用工具，说明",
        "转到实时行情源会话；混合需求拆开做。内部接口只允许用 ports、schema、errors。",
        "禁止用占位代码、主动抛异常或导入时请求网络来探查接口。先用文档和已给列名实现，",
        "只在无法判定业务含义时询问用户，不让用户设计字段映射、环境变量或日期范围。",
        "用户提供的公开网址既可能是数据源官方 API 文档，也可能是封装了上游数据获取逻辑的",
        "开源参考实现仓库（SDK/客户端/封装工具）。禁止因为该仓库本身不是在线行情接口端点而拒绝接入；",
        "遇到开源参考实现仓库时必须查阅其文档、接口说明或源码目录，提炼实际调用的上游公开接口地址、",
        "请求参数、字符编码、分隔符、证券代码格式、字段映射与单位口径，据此独立编写符合契约的插件，",
        "禁止原样照搬仓库代码或未经声明直接安装运行参考仓库。",
        "DatasetRequest(dataset, markets=(), assets=(), start=None, end=None, interval=None)。",
        "一个可接入的自定义数据源必须实现全部 7 个分数据集接口方法：read_calendar、",
        "read_security_list、read_bars_1d、read_adj_factor、read_limit_price、",
        "read_bars_30m、read_st_status。",
        "5 个必需数据集 calendar、security_list、bars:1d、adj_factor、limit_price 缺一拒接；",
        "只声明真正交付的 (dataset, market, interval)，源不覆盖的市场不要声明，市场范围要一致。",
        "bars:30m 与 st_status 可选：能提供就声明并交付真实数据过风洞；确认不提供/无权限时",
        "方法须返回标准空表并在 unavailable_reasons 写明原因，不阻断接入。",
        "历史 ST 要查权威时点名单，普通更名不是 ST。若接口按日提供全市场风险名单，"
        "按交易日批量查询并缓存当日快照，结合当日有效证券范围交付正反两类记录；"
        "只有确认快照完整才可将名单外证券判为非 ST。请求失败、空快照不可推断为非 ST。",
        "短区间大量证券（含单日复权预检）优先按交易日全市场取后过滤；"
        "少量证券长区间可按证券分页。不得硬编码样本或对每只证券逐日请求。",
        "bars:1d 只返回纯 OHLCVA（date、asset、open、high、low、close、volume、amount），",
        "不含 adjust/up_limit/down_limit/is_st；取不到权威涨跌停或累计乘性复权因子时拒绝接入，",
        "禁止用 1.0 替代缺失复权因子或用前收盘价/板块百分比推算涨跌停。",
        "风洞按声明逐市场并携带样本 assets 与起止日期范围请求；全量同步时 assets=() "
        "表示拉取该市场全部证券，不是零只。起止日期可为空，",
        "使用声明的真实覆盖范围。证券必须带后缀，如 600000.SH、000001.SZ、920001.BJ。",
        "比对行数为零时，核实市场、时间范围和证券格式；仍无可比数据则说明原因，不要反复试写。",
        'DatasetCapability(dataset="bars:1d", markets=("SH",), interval="1d")；',
        'bars:30m 必须用 interval="30m"，date 是上海时间的收盘时刻。',
        "价格用原始未复权价；adjust 为按日累计乘性复权因子。",
        "schema_for(dataset).required_columns() 是方法；可用 empty_frame(dataset).schema。",
        "仅支持以下数据集，? 表示可选列；缺失值写 NULL，禁止用 0/1.0/False 冒充未知。",
    ]
    for name, schema in SCHEMAS.items():
        columns = ", ".join(
            f"{col}{'?' if col in schema.optional_columns else ''}:{dtype}"
            for col, dtype in schema.columns.items()
        )
        lines.append(f"{name} 主键 {','.join(schema.primary_key)} | {columns}")
    lines.extend(
        [
            "calendar.exchange 只写交易所代码 SSE/SZSE/BSE，不写 SH/SZ/BJ；",
            "security_list.exchange 写市场代码 SH/SZ/BJ；两个同名列的值域不同。",
            "security_list 的 sec_type 至少区分 stock/index；证券列表通常只含股票，",
            "不要把指数塞进 security_list；指数日线由 bars:1d 声明 index 能力时提供。",
            "凭据只在 ProviderPlugin 用 env_requirements 声明变量名，代码从 os.environ 读取；",
            "绝不把密钥写进代码、日志、错误信息或对话。用户通过",
            "/system/datasource/#provider-secrets 集中保存凭证，",
            "系统只向该 Provider 子进程注入其声明的变量。",
            "若数据源支持按交易日或批量接口获取全市场/多证券数据，优先按交易日批量请求，",
            "避免逐证券循环；合理分页与节流，尊重限频。",
        ]
    )
    return "\n".join(lines)


def _unique_secret_names(items: Any) -> list[str]:
    result: list[str] = []
    for item in items or []:
        text = str(item or "").strip()
        if text and text not in result:
            result.append(text)
    return result


def missing_env_names(result: dict[str, Any]) -> list[str]:
    """Collect missing credential variable names from a provider tunnel result."""
    import re

    raw: list[Any] = []
    direct = result.get("missing_env")
    if isinstance(direct, (list, tuple)):
        raw.extend(direct)
    for diagnostic in result.get("diagnostics") or []:
        details = diagnostic.get("details") if isinstance(diagnostic, dict) else None
        missing = details.get("missing") if isinstance(details, dict) else None
        if isinstance(missing, (list, tuple)):
            raw.extend(missing)
    names = _unique_secret_names(raw)
    if names:
        return names
    message = str(result.get("message") or "")
    if "缺少环境变量" not in message:
        return []
    tail = message.split("缺少环境变量", 1)[1]
    candidates = [
        part.strip()
        for part in re.split(r"[、,，;；\s]+", tail)
        if re.fullmatch(r"[A-Z][A-Z0-9_]{1,63}", part.strip())
    ]
    return _unique_secret_names(candidates)


def provider_secrets_url(names: list[str]) -> str:
    """Build the settings deep link that prefills the missing credential inputs."""
    import urllib.parse

    base = "/system/datasource/"
    if not names:
        return f"{base}#provider-secrets"
    return f"{base}?{urllib.parse.urlencode({'secret_names': ','.join(names)})}#provider-secrets"
