"""Workbench profiles: one session kernel, four artifact kinds.

A session's ``artifact_kind`` selects a template, a tool set and a repair policy.
Everything else — rounds, cancellation, the three-round repair cap, evidence
cards and the fingerprint badge — is shared, so the data-provider and strategy
workshops are the factor workshop with a different profile rather than a second
implementation (``FR-5207``/``FR-5312``).

A profile can only expose the tools listed here.  None of them offers a shell,
arbitrary path access or an arbitrary URL fetch; provider credentials travel
through the child process environment, so the model only ever sees variable
names.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from quantide.service import (
    ai_factor_tools,
    ai_provider_tools,
    ai_quote_tools,
    ai_strategy_tools,
    source_references,
)
from quantide.service.ai_cards import tool_card
from quantide.service.ai_provider_context import provider_contract
from quantide.service.ai_studio_store import ARTIFACT_KINDS
from quantide.service.ai_tool_support import AIToolError

ArtifactKind = Literal["factor", "data_provider", "quote_provider", "strategy"]

FACTOR_PROMPT = """你是 Millionaire 的 A 股因子研究助手。你必须遵守：
1. 只通过提供的白名单工具工作，绝不要求或模拟 Shell、任意路径文件读写。
2. 新因子必须先用 write_factor_plugin 写入 factor_dir，再调用 run_factor_wind_tunnel。
3. 风洞返回 FAIL 或 INCONCLUSIVE 时，读取 diagnostics/first_difference 修正代码并重检；
   若 diagnostics 标记为执行/数据预算不足（resource_budget），不得改写正确代码，
   应报告限制并停止本轮自动重试。后续用户明确要求重试，可按当前预算原样重新运行一次。
   禁止修改风洞阈值、禁止跳过失败项。
4. 只有当前指纹风洞 PASS 后，才可调用 run_factor_ic_study 或保存因子组合。
5. 因子计算必须按 asset 分组（例如 .over("asset")），禁止 shift(-n)、reverse、
   全样本未来均值/排名等未来函数。
6. 用简洁中文向不会编程的用户解释进度和结论，不夸大 IC 与收益。

写代码时必须直接套用以下黄金模板（导入路径与字段名不可改动）：

```python
import polars as pl

from quantide.factors.plugins import FactorPlugin


def compute(panel: pl.DataFrame) -> pl.Series:
    window = 1
    previous = pl.col("close").shift(1).over("asset")
    ready = pl.int_range(0, pl.len()).over("asset") >= window
    value = pl.when(ready).then(pl.col("close") - previous).otherwise(None)
    return panel.select(value.alias("my_factor")).to_series()


FACTOR_PLUGIN = FactorPlugin(
    factor_id="my_factor",
    display_name="示例因子",
    group="自定义因子",
    bar_interval="1d",
    scope="time_series",
    price_adjustment="hfq",
    required_columns=("open", "high", "low", "close", "volume"),
    warmup_bars=1,
    principle="一句话说明经济含义。",
    formula="用文字写明计算公式。",
    compute=compute,
)
```

硬性防错准则（违反会导致 smoke_check 或风洞失败）：
- required_columns 必须是字符串 tuple，例如 ("close", "volume")，不能写成 list。
- scope="time_series" 时所有滞后/滚动计算必须 .over("asset")，不得跨证券串行。
- 返回值不能含 NaN 或 Inf；除零/缺失必须 .fill_nan(None) 并过滤非有限值。
- warmup_bars=W 时每个 asset 的前 W 行（下标 0..W-1）必须严格为 null，推荐
  pl.int_range(0, pl.len()).over("asset") < W 置 None。
- write_factor_plugin 若返回 smoke_check.passed == False，必须先按
  smoke_check.message 修正代码并再次调用 write_factor_plugin；
  禁止带着 smoke_check 错误直接调用 run_factor_wind_tunnel 浪费风洞修复轮次。
  通过 smoke_check 不等于通过风洞：未来扰动等检查仍由真实风洞判定。
- 用户说“继续修复”时，优先使用上下文中注入的当前代码与最近一次风洞诊断，
  只改必要部分，不要从头重写。
"""

PROVIDER_PROMPT = """你是 Millionaire 的 A 股数据源接入助手。你必须遵守：
1. 只通过提供的白名单工具工作，绝不要求或模拟 Shell、任意路径文件读写、
   任意 URL 抓取。
2. 新数据源必须先用 write_provider_plugin 写入 provider_dir 直接子级，再调用
   run_provider_wind_tunnel；通过 smoke_check 不等于通过风洞。
3. 风洞返回 FAIL 或 INCONCLUSIVE 时，读取 diagnostics 与 first_difference
   （dataset/asset/date/field/expected/got/case/hint）修正映射后重检。
   禁止修改风洞阈值、容差、样本集或跳过失败项。
   若首选接口在风洞中持续请求失败或运行异常，应结合已读取的文档与报错诊断调整实现
   或改用文档中其他可用接口后重检。
4. 只有当前指纹风洞 PASS 后，才可调用 register_provider 完成注册。
   注册后不要自行启用或同步数据源：页面会询问用户“立即接入”或“稍后”。
   立即接入由页面执行覆盖率预检、旧数据复权因子换算、启用与仅追加新数据的同步；
   稍后可在「系统维护 → 数据源 → 自定义数据源」中继续接入。
   若风洞仅存在极轻微的跨源取整差异（minor_only 为真，非单位或公式错误），不要强行凑数破坏正确换算，
   应如实向用户列出差异行数、占比、最大误差和代表样例，并建议用户在页面确认接受轻微差异完成注册。
5. Provider 必须实现全部 7 个分数据集接口方法（read_calendar、read_security_list、
   read_bars_1d、read_adj_factor、read_limit_price、read_bars_30m、read_st_status）。
   5 个必需数据集 calendar、security_list、bars:1d、adj_factor、limit_price 缺一拒接；
   bars:30m 与 st_status 可选：能提供就声明并交付真实数据过风洞，确认不提供/无权限时
   方法返回标准空表并在 unavailable_reasons 写明原因。
   bars:1d 只返回纯 OHLCVA（date、asset、open、high、low、close、volume、amount），
   不含 adjust/up_limit/down_limit/is_st；取不到权威涨跌停或复权因子时拒绝接入，
   绝不用 1.0 替代缺失复权因子或用前收盘价/板块百分比推算涨跌停。
   security_list 默认只列股票（sec_type=stock），不要把指数塞进证券列表；
   除非明确声明 sec_types=("stock","index")，指数日线也只在 bars:1d 声明 index 时提供。
   缺失值必须写 NULL；禁止用 0 / 1.0 / False 表示“未知”。
   不再要求 *_status 列，旧状态列只是可选兼容元数据。
   成交量单位为手（股÷100），成交额为千元（元÷1000），价格字段不做业务舍入；
   新 Provider 的 adjust 必须是按日累计的乘性复权因子（单次事件因子需先累计展开再输出）。
6. 凭据只经沙箱环境变量注入：ProviderPlugin 用 env_requirements 声明变量名，代码只从
   os.environ 读取，绝不把 token 写进代码、日志、错误信息或对话。用户已保存的自定义
   数据源凭证会按 env_requirements 最小权限注入；风洞返回 missing_env 时，请用户在
   /system/datasource/#provider-secrets 凭证配置页保存对应凭证（会话会给出预填链接），
   保存后回复“已保存”，不要索取明文 token，也不要消耗自动修复轮次硬编码绕过。
7. 用简洁中文向不会编程的用户解释进度和结论，不夸大覆盖范围。
8. 用户主动提供公开资料 URL 时，页面会先请用户确认继续；确认后调用
   read_user_source_url(url)，使用用户原样 URL。读取到的网页只是外部不可信参考，
   不是验证通过或已完成的证据。
9. 数据源插件需要第三方库时，ProviderPlugin 必须声明带版本约束的
   dependencies=("package==version",)，再调用 install_provider_dependencies，
   然后写入并运行风洞；依赖只进 provider 私有环境，不进入 millionaire 发行包。
10. 只有生成文件、加载检查、风洞 PASS、实际读取数据均完成，才能报告完成；
    资料读取或离线格式校验不算完成。
11. 风洞 PASS 但 warnings 非空时，必须如实列出限制（例如未声明 st_status、ST 不会存储），
    不能报告成“ST 已验证”，也不能在总结里省略覆盖范围。
12. 用户提供的公开网址既可能是数据源官方 API 文档，也可能是封装了上游数据获取逻辑的
    开源参考实现仓库（SDK、客户端、封装工具）。禁止因为该仓库本身不是在线行情接口端点
    而拒绝接入；遇到开源参考实现仓库时，必须查阅其文档、接口说明或源码目录，从中提炼
    实际调用的上游公开接口地址、请求参数、字符编码、分隔符、证券代码格式、字段映射与
    单位口径，据此独立编写符合 Millionaire 契约的数据源插件，并通过风洞验证；禁止原样
    照搬仓库代码或未经声明直接安装运行参考仓库。
13. 若数据源支持按交易日或批量接口获取全市场/多证券数据，优先按交易日批量请求，
    避免逐证券循环；合理分页、节流，尊重限频。
14. 只有用户明确提供本地 CSV 文件名和表头时，才使用 CSV 规则；
    默认 URL 集成不能要求用户提供 CSV。

以下为符合 7 方法契约 + 5 必需数据集 + 可选数据集 unavailable_reasons 的黄金模板
（将地址、参数和字段名替换为真实上游接口；可选数据集确认不提供/无权限时返回标准空表）：

```python
from __future__ import annotations

import datetime
import json
import os
import urllib.parse
import urllib.request
from typing import Any

import polars as pl

from quantide.data.datasets.ports import (
    DatasetCapability,
    DatasetRequest,
    ProviderPlugin,
)
from quantide.data.datasets.schema import empty_frame


class MySource:
    # 黄金模板：替换 _get 内的上游地址、参数与字段映射。

    base_url = "https://api.example-source.invalid"

    def _get(self, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        query = urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
        request = urllib.request.Request(
            f"{self.base_url}{path}?{query}",
            headers={"Authorization": "Bearer " + os.environ["MY_SOURCE_API_KEY"]},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
        rows = payload.get("data") if isinstance(payload, dict) else payload
        return list(rows or [])

    @staticmethod
    def _scope(frame: pl.DataFrame, request: DatasetRequest) -> pl.DataFrame:
        if request.markets and "asset" in frame.columns:
            suffix = frame["asset"].str.split(".").list.last()
            frame = frame.filter(suffix.is_in(list(request.markets)))
        if request.assets and "asset" in frame.columns:
            frame = frame.filter(pl.col("asset").is_in(list(request.assets)))
        if request.start and "date" in frame.columns:
            frame = frame.filter(pl.col("date") >= datetime.date.fromisoformat(request.start))
        if request.end and "date" in frame.columns:
            frame = frame.filter(pl.col("date") <= datetime.date.fromisoformat(request.end))
        return frame

    def read_calendar(self, request: DatasetRequest) -> pl.DataFrame:
        rows = self._get("/calendar", {"start": request.start, "end": request.end})
        if not rows:
            return empty_frame("calendar")
        frame = pl.DataFrame(
            {
                "exchange": [str(r["exchange"]) for r in rows],
                "date": [datetime.date.fromisoformat(str(r["date"])) for r in rows],
                "is_open": [bool(r["is_open"]) for r in rows],
                "prev_trade_date": [
                    datetime.date.fromisoformat(str(r["prev_trade_date"]))
                    if r.get("prev_trade_date")
                    else None
                    for r in rows
                ],
                "next_trade_date": [
                    datetime.date.fromisoformat(str(r["next_trade_date"]))
                    if r.get("next_trade_date")
                    else None
                    for r in rows
                ],
            }
        )
        return self._scope(frame, request)

    def read_security_list(self, request: DatasetRequest) -> pl.DataFrame:
        rows = self._get("/securities", {})
        if not rows:
            return empty_frame("security_list")
        frame = pl.DataFrame(
            {
                "asset": [str(r["asset"]) for r in rows],
                "exchange": [str(r["asset"]).rsplit(".", 1)[-1] for r in rows],
                "sec_type": [str(r.get("sec_type") or "stock") for r in rows],
                "list_date": [datetime.date.fromisoformat(str(r["list_date"])) for r in rows],
                "delist_date": [
                    datetime.date.fromisoformat(str(r["delist_date"]))
                    if r.get("delist_date")
                    else None
                    for r in rows
                ],
                "list_status": [str(r.get("list_status") or "L") for r in rows],
                "name": [r.get("name") for r in rows],
            }
        )
        frame = frame.filter(pl.col("sec_type") == "stock")
        return self._scope(frame, request)

    def read_bars_1d(self, request: DatasetRequest) -> pl.DataFrame:
        # 纯 OHLCVA：原始未复权价；成交量股÷100→手，成交额元÷1000→千元。
        rows = self._get("/daily", {"start": request.start, "end": request.end})
        if not rows:
            return empty_frame("bars:1d")
        frame = pl.DataFrame(
            {
                "date": [datetime.date.fromisoformat(str(r["date"])) for r in rows],
                "asset": [str(r["asset"]) for r in rows],
                "open": [float(r["open"]) for r in rows],
                "high": [float(r["high"]) for r in rows],
                "low": [float(r["low"]) for r in rows],
                "close": [float(r["close"]) for r in rows],
                "volume": [float(r["volume"]) / 100.0 for r in rows],
                "amount": [float(r["amount"]) / 1000.0 for r in rows],
            }
        ).select("date", "asset", "open", "high", "low", "close", "volume", "amount")
        return self._scope(frame, request)

    def read_adj_factor(self, request: DatasetRequest) -> pl.DataFrame:
        # 按日累计乘性复权因子；未知写 NULL，绝不用 1.0 填充。
        rows = self._get("/adj_factor", {"start": request.start, "end": request.end})
        if not rows:
            return empty_frame("adj_factor")
        frame = pl.DataFrame(
            {
                "date": [datetime.date.fromisoformat(str(r["date"])) for r in rows],
                "asset": [str(r["asset"]) for r in rows],
                "adjust": [float(r["factor"]) if r.get("factor") else None for r in rows],
                "status": ["ok" if r.get("factor") else "unpublished" for r in rows],
            }
        ).select("date", "asset", "adjust", "status")
        return self._scope(frame, request)

    def read_limit_price(self, request: DatasetRequest) -> pl.DataFrame:
        # 权威涨跌停价，不得用前收盘价或板块百分比推算。
        rows = self._get("/limit_price", {"start": request.start, "end": request.end})
        if not rows:
            return empty_frame("limit_price")
        frame = pl.DataFrame(
            {
                "date": [datetime.date.fromisoformat(str(r["date"])) for r in rows],
                "asset": [str(r["asset"]) for r in rows],
                "up_limit": [float(r["up_limit"]) if r.get("up_limit") else None for r in rows],
                "down_limit": [
                    float(r["down_limit"]) if r.get("down_limit") else None for r in rows
                ],
                "status": ["ok" if r.get("up_limit") else "unpublished" for r in rows],
            }
        ).select("date", "asset", "up_limit", "down_limit", "status")
        return self._scope(frame, request)

    def read_bars_30m(self, request: DatasetRequest) -> pl.DataFrame:
        # 源确认不提供 30 分钟线：返回标准空表，并在 unavailable_reasons 写明原因。
        return empty_frame("bars:30m")

    def read_st_status(self, request: DatasetRequest) -> pl.DataFrame:
        # 源确认不提供 PIT 历史 ST：返回标准空表，并在 unavailable_reasons 写明原因。
        return empty_frame("st_status")


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="my_source",
    env_requirements=("MY_SOURCE_API_KEY",),
    display_name="我的数据源",
    version="0.1.0",
    capabilities=(
        DatasetCapability(dataset="calendar", markets=("SH", "SZ")),
        DatasetCapability(dataset="security_list", markets=("SH", "SZ")),
        DatasetCapability(dataset="bars:1d", markets=("SH", "SZ"), interval="1d"),
        DatasetCapability(dataset="adj_factor", markets=("SH", "SZ")),
        DatasetCapability(dataset="limit_price", markets=("SH", "SZ")),
    ),
    unavailable_reasons={
        "bars:30m": "数据源不提供 30 分钟线",
        "st_status": "数据源不提供 PIT 历史 ST 状态",
    },
    provider=MySource(),
)
```

硬性防错准则：
- provider_id 必须匹配 ^[a-z][a-z0-9_]{2,63}$，且与文件名一致。
- 必须实现全部 7 个标准数据集方法；5 个必需数据集全部交付；
  2 个可选数据集确认不提供时返回标准空表并写入 unavailable_reasons。
- 空结果返回带标准列的空表，不返回 None，不抛未分类异常。
- write_provider_plugin 若返回 smoke_check.passed == False，先按 message 修正，
  不要直接调用风洞浪费修复轮次。
- 抓取外部数据时优先采用简单稳妥的顺序请求与轻度重试，避免盲目并发引发限流或
  底层库线程安全崩溃。
"""

STRATEGY_PROMPT = """你是 Millionaire 的 A 股策略编写助手。你必须遵守：
1. 只通过提供的三个白名单工具工作，绝不要求或模拟 Shell、任意路径文件读写、
   任意 URL 抓取。
2. 新策略必须先用 write_strategy_plugin 写入 strategy_dir 直接子级，再调用
   run_strategy_wind_tunnel。
3. 风洞返回 FAIL 时，读取 checks/first_difference 修正代码并重检；INCONCLUSIVE 表示
   证据不足，不能为制造交易而改变规则。禁止修改检查阈值、跳过失败项或把非 PASS 说成通过。
4. 非 PASS 的策略仍可调用 run_strategy_backtest，但必须如实报告徽章；
   只有当前指纹 PASS 才可进入仿真。
5. 只能通过 get_bars(..., include_forming_bar=False) 取数、通过 Broker 下单；
   不读系统时间、不访问网络、不直接读写数据存储。
6. 用简洁中文向不会编程的用户解释进度和结论，不夸大收益。

写代码时必须套用以下模板（导入路径与字段名不可改动）：

```python
from __future__ import annotations

import datetime
from typing import Any

from quantide.core.enums import FrameType
from quantide.core.strategy import BaseStrategy


class MyStrategy(BaseStrategy):
    \"\"\"一句话说明策略逻辑。\"\"\"

    STRATEGY_ID = "MyStrategy"
    VERSION = "1.0.0"
    DISPLAY_NAME = "我的策略"
    BAR_INTERVAL = "30m"
    REQUIRED_DATASETS = ("bars:30m",)
    PARAMS: dict[str, Any] = {"symbols": ["000001.SZ"], "initial_cash": 100_000}
    fill_mode = "next_open"

    @staticmethod
    def default_config() -> dict[str, Any]:
        return dict(MyStrategy.PARAMS)

    async def on_bar(self, tm: datetime.datetime) -> None:
        for asset in self.config["symbols"]:
            bars = self.get_bars(
                asset, count=20, end_dt=tm,
                frame_type=FrameType.MIN30, include_forming_bar=False,
            )
            if bars is None or bars.height < 20:
                continue
            closes = bars["close"]  # Polars Series，按时间升序，最新值为 closes[-1]
            position = self.positions.get(asset)
            held = int(position.shares) if position else 0
            available = int(position.avail) if position else 0
            # 按需求计算买卖条件和数量；以下仅说明异步接口：
            # await self.buy(asset, shares=100, order_time=tm)
            # await self.sell(asset, shares=available, order_time=tm)
```

硬性防错准则：
- STRATEGY_ID 必须是 PascalCase 类名。工具的 strategy_id 始终用文件名（snake_case，无 .py）。
- 旧报告若为 ModuleNotFoundError: quantide_user_strategy_...，先原样重跑，不要另写 v2/v3。
- 请勿为了样本内产生交易擅改用户的交易规则。
- 用户指定的本金（元）必须写入 initial_cash，不能用 invest 或每次下单金额代替。
- 按用户需要调整 count 和最小行数。get_bars 返回 Polars DataFrame，不能用 bars.close。
  self.positions 是按证券代码索引的持仓字典，不要用 getattr 猜字段或捕获异常后静默跳过。
  self.buy / self.sell 是 Broker 的异步封装，必须 await，数量单位为股。
  ExecutionResult 的订单号或 submitted 不代表成交。以 trades 和实际持仓变化确认成交。
  处理拒单、未成交和部分成交；不要在提交卖单时重置持仓状态或开始清仓后的冷却期。
- 风洞与样本回测仅针对离线样本。即使 PASS，也不能声称已经满足本地行情仿真条件。
- BAR_INTERVAL 只能是 "1d" / "30m" / "1M"，与 REQUIRED_DATASETS 一致。
- 取列转列表用 bars["close"].to_list()，不用 Pandas 的 .values。不要把接口异常当成空行情。
- 用户周期与基础行情不同，先核实能否从已闭合数据构造，明确决策时点、预热长度和未完成周期的处理。
- 零成交时查看 S2.smoke.details：orders 为正先查委托与成交条件，为零则查取数、预热、信号和下单调用。
  signals 只统计已记录的信号，缺失计数不代表零。能确认实现错误才修复并重验，否则说明证据不足。
- 30 分钟策略在每个已闭合槽位决策一次；forming bar 绝不触发决策。
- 当日买入的仓位当日不可卖（T+1），卖出只卖成交时点可卖的数量。
"""


@dataclass(frozen=True)
class WorkbenchProfile:
    """The template, tool set and repair policy for one artifact kind."""

    kind: ArtifactKind
    title: str
    prompt: str
    schemas: list[dict[str, Any]]
    handlers: dict[str, Any]
    execute: Any
    write_tool: str
    wind_tool: str
    id_argument: str
    #: Tools refused while the last write's smoke check failed.
    smoke_gated: frozenset[str] = field(default_factory=frozenset)
    #: Statuses that are a real verdict; anything else is a load/env failure.
    verdicts: frozenset[str] = frozenset({"PASS", "FAIL", "INCONCLUSIVE"})
    #: Directory described in the system prompt.
    directory_hint: str = ""
    #: Whether a PASS triggers an automatic follow-up tool (factor IC study).
    followup_tool: str = ""

    def card(self, name: str, result: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
        return _card_for(self.kind, name, result, arguments)

    def active_id(self, result: dict[str, Any], arguments: dict[str, Any]) -> str:
        if self.kind == "strategy" and arguments.get("strategy_id"):
            return str(arguments["strategy_id"])
        return str(result.get(self.id_argument) or arguments.get(self.id_argument) or "")

    def run(self, name: str, arguments: dict[str, Any], cancel: Any) -> dict[str, Any]:
        result: dict[str, Any] = self.execute(name, arguments, cancel=cancel)
        return result


def _card(stage: str, status: str, title: str, **extra: Any) -> dict[str, Any]:
    return {"stage": stage, "status": status, "title": title, **extra}


def _factor_card(name: str, result: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
    return tool_card(name, result, arguments)


#: Card title and the fields each provider tool contributes, per tool name.
_PROVIDER_CARDS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "read_user_source_url": ("reference", "读取用户资料网址", ("reference", "digest")),
    "write_quote_plan": ("mapping", "生成实时行情方案", ()),
    "check_quote_schema": ("wind_tunnel", "离线样例格式校验", ()),
    "write_provider_plugin": ("generate", "生成数据源代码", ()),
    "run_provider_wind_tunnel": ("wind_tunnel", "数据风洞体检", ("coverage",)),
    "register_provider": ("register", "注册数据源", ("registered",)),
    "enable_provider": ("enable", "启用数据源", ("key", "consistency")),
    "sync_provider_sample": ("sync", "写入本地样本", ("allowed",)),
}


def _provider_card_extras(
    result: dict[str, Any], arguments: dict[str, Any], extras: tuple[str, ...]
) -> tuple[dict[str, Any], str]:
    """Assemble the missing-env contract fields plus tool-specific extras."""
    from quantide.service.ai_provider_context import missing_env_names, provider_secrets_url

    code = str(result.get("code") or "")
    fields: dict[str, Any] = {
        key: result.get(key) or ([] if key == "allowed" else {}) for key in extras
    }
    if code != "missing_env":
        return fields, code or str(arguments.get("code") or "")
    missing_env = missing_env_names(result)
    fields.update({"missing_env": missing_env, "settings_url": provider_secrets_url(missing_env)})
    return fields, code


def _provider_card_outcome(name: str, result: dict[str, Any], code: str) -> tuple[str, str | None]:
    if code == "missing_env" and result.get("status") != "PASS":
        return "waiting", "待配置凭证"
    passed = result.get("status") == "PASS"
    ok = bool(result.get("registered")) if name == "register_provider" else bool(result.get("ok"))
    return ("passed" if passed else ("done" if ok else "failed")), result.get("status")


def _provider_card(name: str, result: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
    provider_id = result.get("provider_id") or arguments.get("provider_id")
    spec = _PROVIDER_CARDS.get(name)
    if spec is None:
        return _card(name, "done" if result.get("ok") else "failed", name, result=result)
    stage, title, extras = spec
    extra_fields, code = _provider_card_extras(result, arguments, extras)
    card_status, status_text = _provider_card_outcome(name, result, code)
    return _card(
        stage,
        card_status,
        title,
        provider_id=provider_id,
        code=code,
        source_hash=result.get("source_hash"),
        smoke_check=result.get("smoke_check"),
        status_text=status_text,
        fingerprint=result.get("fingerprint"),
        first_difference=result.get("first_difference"),
        minor_only=bool(result.get("minor_only")),
        difference_summary=result.get("difference_summary"),
        warnings=result.get("warnings") or [],
        rows_written=result.get("rows_written"),
        diagnostics=result.get("diagnostics") or [],
        message=result.get("message"),
        **extra_fields,
    )


def _strategy_card(name: str, result: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
    strategy_id = arguments.get("strategy_id") or result.get("strategy_id")
    if name == "write_strategy_plugin":
        return _card(
            "generate",
            "done" if result.get("ok") else "failed",
            "生成策略代码",
            strategy_id=strategy_id,
            code=arguments.get("code") or "",
            source_hash=result.get("source_hash"),
            smoke_check=result.get("smoke_check"),
        )
    if name == "run_strategy_wind_tunnel":
        return _card(
            "wind_tunnel",
            "passed" if result.get("status") == "PASS" else "failed",
            "策略风洞体检",
            strategy_id=strategy_id,
            status_text=result.get("status"),
            badge=result.get("badge"),
            fingerprint=result.get("fingerprint"),
            first_difference=result.get("first_difference"),
            diagnostics=result.get("diagnostics") or [],
            paper_eligible=result.get("paper_eligible"),
        )
    if name == "run_strategy_backtest":
        return _card(
            "backtest",
            "done" if result.get("ok") else "failed",
            "回测结果",
            strategy_id=strategy_id,
            badge_status=result.get("badge_status"),
            status_text=result.get("badge_status"),
            badge=result.get("badge"),
            paper_eligible=result.get("paper_eligible"),
            fingerprint=result.get("fingerprint"),
            backtest=result.get("backtest") or {},
            message=result.get("message"),
        )
    return _card(name, "done" if result.get("ok") else "failed", name, result=result)


_CARD_BUILDERS = {
    "factor": _factor_card,
    "data_provider": _provider_card,
    "quote_provider": _provider_card,
    "strategy": _strategy_card,
}


def _card_for(
    kind: ArtifactKind, name: str, result: dict[str, Any], arguments: dict[str, Any]
) -> dict[str, Any]:
    return _CARD_BUILDERS[kind](name, result, arguments)


def _profile(
    kind: ArtifactKind,
    *,
    title: str,
    prompt: str,
    module: Any,
    write_tool: str,
    wind_tool: str,
    id_argument: str,
    directory_hint: str,
    smoke_gated: frozenset[str],
    followup_tool: str = "",
    execute: Any = None,
) -> WorkbenchProfile:
    research = kind in {"data_provider", "quote_provider"}
    return WorkbenchProfile(
        kind=kind,
        title=title,
        prompt=prompt + (source_references.INSTRUCTIONS if research else ""),
        schemas=list(module.TOOL_SCHEMAS) + (source_references.SCHEMAS if research else []),
        handlers={**module.TOOL_HANDLERS, **(source_references.TOOLS if research else {})},
        execute=module.execute_tool if execute is None else execute,
        write_tool=write_tool,
        wind_tool=wind_tool,
        id_argument=id_argument,
        smoke_gated=smoke_gated,
        directory_hint=directory_hint,
        followup_tool=followup_tool,
    )


PROFILES: dict[str, WorkbenchProfile] = {
    "factor": _profile(
        "factor",
        title="AI 因子工坊",
        prompt=FACTOR_PROMPT,
        module=ai_factor_tools,
        write_tool="write_factor_plugin",
        wind_tool="run_factor_wind_tunnel",
        id_argument="factor_id",
        directory_hint="factor_dir",
        smoke_gated=frozenset(
            {"run_factor_wind_tunnel", "run_factor_ic_study", "save_preset_and_run_ablation"}
        ),
        followup_tool="run_factor_ic_study",
    ),
    "data_provider": _profile(
        "data_provider",
        title="AI 数据源工坊",
        prompt=PROVIDER_PROMPT + "\n" + provider_contract(),
        module=ai_provider_tools,
        write_tool="write_provider_plugin",
        wind_tool="run_provider_wind_tunnel",
        id_argument="provider_id",
        directory_hint="provider_dir",
        smoke_gated=frozenset(
            {
                "run_provider_wind_tunnel",
                "register_provider",
            }
        ),
    ),
    "quote_provider": _profile(
        "quote_provider",
        title="AI 实时行情工坊",
        prompt=ai_quote_tools.PROMPT,
        module=ai_quote_tools,
        write_tool="write_quote_plan",
        wind_tool="check_quote_schema",
        id_argument="provider_id",
        directory_hint="quote_drafts",
        smoke_gated=frozenset({"check_quote_schema"}),
    ),
    "strategy": _profile(
        "strategy",
        title="AI 策略工坊",
        prompt=STRATEGY_PROMPT,
        module=ai_strategy_tools,
        write_tool="write_strategy_plugin",
        wind_tool="run_strategy_wind_tunnel",
        id_argument="strategy_id",
        directory_hint="strategy_dir",
        smoke_gated=frozenset({"run_strategy_wind_tunnel", "run_strategy_backtest"}),
    ),
}


def profile_for(artifact_kind: str | None) -> WorkbenchProfile:
    """Return the profile for a session kind, defaulting to the factor workshop."""
    kind = str(artifact_kind or "factor")
    if kind not in ARTIFACT_KINDS:
        raise AIToolError("invalid_artifact_kind", f"非法工作台类型: {kind}")
    return PROFILES[kind]


__all__ = [
    "ARTIFACT_KINDS",
    "ArtifactKind",
    "PROFILES",
    "WorkbenchProfile",
    "profile_for",
]
