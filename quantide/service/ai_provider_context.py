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
        "先区分历史数据集和实时行情。腾讯 30 天演示、盘中快照和仿真报价走实时扩展，",
        "不能用历史 Provider 代替，也不能延长试用。仅实时需求不调用工具，说明",
        "转到实时行情源会话；混合需求拆开做。内部接口只允许用 ports、schema、errors。",
        "禁止用占位代码、主动抛异常或导入时请求网络来探查接口。先用文档和已给列名实现，",
        "只在无法判定业务含义时询问用户，不让用户设计字段映射、环境变量或日期范围。",
        "DatasetRequest(dataset, markets=(), assets=(), start=None, end=None, interval=None)。",
        "一个可接入的自定义数据源必须同时覆盖 calendar、security_list、bars:1d；",
        "只声明真正交付的 (dataset, market, interval)，源不覆盖的市场不要声明。",
        "calendar、security_list、bars:1d 的市场范围要一致；可选 bars:30m。",
        "ST 是独立可选数据集 st_status：有 PIT 历史 ST 才声明，并需与 664 行样本逐键一致；",
        "没有 PIT ST 就不要声明，bars:1d.is_st 会被忽略并写 NULL，页面只给警告，不拒绝接入。",
        "涨跌停、OHLCV、amount、adjust 是必需项：取不到权威涨跌停就应停止并说明，不能接入；",
        "禁止用前收盘价、OHLC 或板块百分比推算涨跌停，也不要用 99999.999/0.01 伪造。",
        "风洞按声明逐市场并携带样本 assets 与起止日期范围请求；全量同步时 assets=() "
        "表示拉取该市场全部证券，不是零只。起止日期可为空，",
        "使用声明的真实覆盖范围。证券必须带后缀，如 600000.SH、000001.SZ、920001.BJ。",
        "比对行数为零时，核实市场、时间范围和证券格式；仍无可比数据则说明原因，不要反复试写。",
        'DatasetCapability(dataset="bars:1d", markets=("SH",), interval="1d")；',
        'bars:30m 必须用 interval="30m"，date 是上海时间的收盘时刻。',
        "价格用原始未复权价；adjust 为按日累计乘性因子。",
        "Tushare 历史接入：token 只从 TUSHARE_TOKEN 环境变量读取；日历用 trade_cal，",
        "股票列表用 stock_basic，日线用 daily，复权因子用 adj_factor，涨跌停用 stk_limit；",
        "字段与单位以官方文档为准，ST 没有 PIT 依据时不要声明 st_status。",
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
        ]
    )
    return "\n".join(lines)
