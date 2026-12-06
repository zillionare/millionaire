# 夜间自主实现决定记录（2026-11-24）

格式：编号、背景、选择、理由、可逆性。凡与已定稿 story 冲突的决定不在此列——那类问题必须停下等维护者。

## D-01 需求编号段
- 背景：v0.5-001 已占用 `FR-5001`～`FR-5014`/`AC-5001`～`AC-5028`，v0.6-001 已占用 `FR-5101`～`FR-5108`。v0.5-002 与 v0.5-003 需要互不冲突的编号段。
- 选择：v0.5-002 使用 `FR-5201`～、`NFR-5201`～、`AC-5201`～；v0.5-003 使用 `FR-5301`～、`NFR-5301`～、`AC-5301`～。
- 理由：与既有两段不重叠，且 52xx/53xx 与本规格主题（数据源 / 多周期策略）顺序一致，便于跨文档引用。
- 可逆性：高。仅文档编号，改名不影响实现。

## D-02 样本集存放位置与体积
- 背景：story §5.4.1 要求“明文 parquet、体积小、可一键下载安装（`millionaire sample install`）”，同时作为内部单元/回归测试的验收集。仓库 `check-added-large-files` 默认单文件 500 KB，且计划禁止绕过。
- 选择：样本集源文件提交在 `quantide/assets/samples/v1/`（按数据集分文件 + `manifest.json` 记录版本与 sha256），单文件控制在 500 KB 以内；`millionaire sample install` 把它复制/校验到 `<app_config_dir>/samples/<version>/`，不联网。
- 理由：既满足“随仓库分发、离线可用、作为测试夹具”，又不触发大文件门禁；`manifest.json` 的 sha256 同时是样本集版本指纹的来源。
- 可逆性：高。后续可改为“安装时下载”，manifest 结构不变。

## D-03 命令族命名：`millionaire provider` 与既有 `quote-provider` 并存
- 背景：现有 CLI 已有 `millionaire quote-provider enable|disable|status`（实时行情用户扩展）。story §5.4.3 要求新增 `millionaire provider init/check/register/sync`。
- 选择：新增顶层 `provider` 子命令族，与 `quote-provider` 并存、互不改名；文档中明确前者管“历史数据集 Provider”，后者管“实时行情扩展”。
- 理由：story 已固定命令拼写；改 `quote-provider` 会破坏既有用户脚本与测试，且不在本故事范围。
- 可逆性：中。若后续统一命名，需要一次 CLI 兼容处理。

## D-04 内置 Provider 的风洞参与方式
- 背景：story §5.4 要求“内置 Tushare/BaoStock Provider 也必须通过同一检验”，但测试必须离线，且真实源覆盖范围取决于账号权限与网络。
- 选择：内置 Provider 以“离线录制夹具 + 同一风洞代码路径”参与：`tests/` 中用固定 parquet 夹具冒充供应商响应，跑完整 L1/L2/L3；真实源只在 `tests/live`（`live_data` marker，默认 deselect）里做小样本冒烟。真实源 PASS 证据不作为离线门禁条件。
- 理由：与 `docs/quality.md` 的三层外部数据机制一致（日常离线、周期真实验证、发布硬门禁），且不把网络可用性写进单测。
- 可逆性：高。

## D-05 30 分钟示例标的池的归属（2026-11-24 修订）
- 背景：v0.5-003 story §4.6 要求“具体名单在 spec 中固定”，002 §3.9 的向导“仅示例标的”档位也要用同一份名单。最初打算由 003 定义、002 引用，但 002 先实施，会造成 002 依赖尚未存在的 003 常量，规格无法独立验收。
- 选择：名单**在 v0.5-002 spec 固定**（`quantide/data/datasets/example_pool.py::EXAMPLE_POOL_30M`，30 只沪深标的），v0.5-003 的 `LightGBM30mStrategy` 默认池直接引用该常量。
- 理由：002 的向导是名单的第一个消费者，先定义可解除循环依赖；003 只引用不复制，避免两处漂移。
- 可逆性：高。名单是单个常量，调整只影响向导下载范围与示例默认池。

## D-06 价格容差按精确相等
- 背景：story §5.4.2 写“价格/限价按 0.01 元精确相等”，初稿把它解释成 `abs <= 0.005`，评审指出这会放行 0.001 元级别的舍入误差，与“零精度损失”冲突。
- 选择：价格、涨跌停、成交量一律按 `abs(expected - got) <= 1e-9` 精确比较；不设 0.01 取整带。供应商原始精度差异由 Provider 在转换时按原值写入，不由比较器放宽。
- 理由：0.01 元是“报价最小变动单位”的语义，不是比较容差；把 0.01 当容差会掩盖“价格被舍入到 1 位小数”这类真实缺陷，而 story 正要求检出它。
- 可逆性：高。

## D-07 传输 schema 与本地合并存储分离，新增 aux 分区
- 背景：story §3.3 的本地存储是“日线分区 + 辅助字段合并”，但 §4.1 又要求只提供 `st_status` 的 Provider 可以单独注册与同步。若严格按“随日线落盘”，单数据集 Provider 在日线尚未同步时无处写入。
- 选择：端口/传输 schema 按数据集独立（§1.2）；本地存储保留日线合并分区以兼容既有消费方，同时新增 `data/aux/<dataset>/` 独立分区作为“日线缺行”时的落点，读取层按 `(date, asset)` 左连接。
- 理由：既不改写既有回测/因子/撮合读取路径，又让单数据集 Provider 能独立落盘；两条路径的主键一致，不产生语义分叉。
- 可逆性：中。aux 分区是新增目录，后续可合并进统一存储而不影响端口契约。

## D-08 L2 覆盖下限按数据集分别设定
- 背景：初稿用统一“≥200 行 / ≥3 交易日”，会把只有 120 行的 `calendar` 永久判成 `INCONCLUSIVE`，导致任何 Provider 都无法注册日历数据集。
- 选择：行数与交易日下限按数据集分别设定（见 interfaces §1.1）；`calendar`/`security_list` 用低得多的门槛，但仍要求 ≥3 个交易日（`security_list` 除外）。
- 理由：低频数据集的“样本量”语义不同；用同一门槛会把正确的 Provider 判死，违背“交集足够即 PASS”。
- 可逆性：高。

## D-09 启用键改为单市场原子键
- 背景：初稿的 `enabled` 键是 `dataset|SH,SZ|1d`，同时启用 `SH,SZ` 与 `SH` 不冲突，等于允许同一市场被两个 Provider 覆盖，违背 story §4.1“每个（数据集, 市场, 周期）只启用一个”。
- 选择：键为 `dataset|market|interval`，一个市场一条记录；替换时写 `enable_history`。
- 理由：原子键天然防止市场重叠，也让“按市场路由”有唯一答案。
- 可逆性：高。

## D-10 30 分钟时间列沿用既有 `date` 约定
- 背景：story §3.3 写“30 分钟 `date` 为 bar 收盘时刻”，评审一度建议改为 `dt` 以区别于日线 `date`。
- 选择：传输 schema 与本地存储都用 `date`（`Datetime("us", "Asia/Shanghai")`，值为 bar 收盘时刻），与现有 `MinuteBars`/`MinuteBarsStore`/`STANDARD_MINUTE_BAR_COLUMNS` 一致；不新增 `dt` 列。
- 理由：story 明文用 `date`；改列名会波及 `quantide/data/models/minute_bars.py`、`stores/minute_bars.py`、`service/bar_views.py`、30 分钟影子与因子面板，属于“重写消费逻辑”，与本规格“只补齐缺失语义”的边界冲突。
- 可逆性：中。若后续统一时间列命名，需要一次跨模块改动与数据重写。

## D-11 样本集随仓库分发而非“安装时下载”
- 背景：story §5.4.1 写“体积小、可一键下载安装（`millionaire sample install`）”。字面上“下载”可理解为从远端拉取。
- 选择：样本集源文件随仓库提交（`quantide/assets/samples/v1/`），`sample install` 做本地校验 + 复制到用户配置目录，不联网。命令名与“一键安装”语义保留。
- 理由：story §1 与 §5.4.1 同时要求样本集“同时作为内部单元/回归测试的验收集”，测试必须离线；若只在安装时下载，离线测试无法取得验收集。此外“不直接分发行情数据”的边界由样本的离散、少量性质保证，而非由分发渠道保证。
- 可逆性：高。manifest 结构已含 sha256，后续改为远端下载只需替换获取步骤。

## D-12 单数据集 Provider 的 L3 跨数据集不变量记 NOT_APPLICABLE
- 背景：L3 要求“日线日期 ⊆ 日历”“有限价时 down_limit ≤ close ≤ up_limit”，这些需要同时拿到行情、日历与限价。只声明 `st_status` 的 Provider 无法提供这些输入。
- 选择：L3 按 Provider 实际声明的数据集裁剪检查项；缺输入时记 `NOT_APPLICABLE`（不计入 PASS/FAIL 合成），不判 `FAIL`，也不因此判 `INCONCLUSIVE`。
- 理由：把“无法检查”判成失败会误杀合法的单数据集 Provider，违背 story §3.8“单个 Provider 只需对其声明的数据集负责”。
- 可逆性：高。

## D-13 风洞 L3 抽样用确定性种子
- 背景：story §5.4.2 要求“在样本集之外随机抽取日期”，但 NFR 要求相同输入得到逐位一致的结果。
- 选择：以 `sha256(provider_id + sample_version + checker_version)` 作为 `random.Random` 种子抽取 5 个交易日；同一指纹组合永远抽到同一组日期。
- 理由：既满足“样本集之外”，又满足确定性；换 Provider 或样本集版本时抽样随之变化，避免固定日期被针对性硬编码。
- 可逆性：高。

## D-14 样本集指纹包含逐文件哈希摘要
- 背景：评审指出若指纹只含 `sample_version`，同版本号下篡改样本文件不会触发 `STALE`，与 AC-5208 冲突。
- 选择：指纹输入增加 `sample_digest = sha256(逐文件 sha256 的规范化映射)`；`sample_version` 仍保留。
- 理由：版本号是人为标签，内容哈希才是事实；两者都进指纹后，改内容或改版本都会失效。
- 可逆性：高。

## D-15 北交所历史层覆盖不足不惩罚 Provider
- 背景：北交所 2021-11 才开市，样本集历史层（2016/2020）在北交所必然没有行。若按“必测 case 未命中即 INCONCLUSIVE”，所有声明 BJ 的 Provider 都会被永久判为证据不足。
- 选择：历史层样本在某市场无行时，该市场的历史 case 视为“不存在”而非“缺失”，不判 `INCONCLUSIVE`、也不作为 `PASS` 依据；近期层仍按必测规则执行。
- 理由：把“历史窗口早于市场开市”当成 Provider 缺陷是错误结论；story 只要求“仅当 Provider 声明覆盖时参与比较”。
- 可逆性：高。

## D-16 docs 编号 1.4/1.5 顺序与 dt 列最终定案
- 背景：评审两次指出 `dt`/`date` 双列与 story 单列 `date` 冲突，且 interfaces 的 1.4/1.5 顺序颠倒。
- 选择：全文统一为单列 `date`（带时区 `Datetime`，值为 bar 收盘时刻）；interfaces 章节顺序修正为 1.4 市场映射、1.5 价格口径。
- 理由：story §3.3 明文规定；与 DECISIONS D-10 一致。
- 可逆性：中（同 D-10）。

## D-17 `security_history` 的 `suspended_listing` 无真实样本
- 背景：story §5.4.1 列出可选扩展 `security_history` 的 case 包含 `suspended_listing`。实测 Tushare `namechange` 在 2010–2025 区间没有任何 `暂停上市` 记录，`stock_basic` 的 `P`（暂停上市）状态当前为 0 条；BaoStock 无等价接口。
- 选择：样本集不伪造 `suspended_listing` 行；该 status 仍是合法枚举值，但 `security_history` 的必测 case 只要求 `rename`、`code_change`（以及实际存在的 `st_on`/`st_off`/`delisting_period`）。interfaces §3.4 的必测 case 表相应收窄。
- 理由：零精度损失与“缺失有语义”同样适用于样本集本身——编造一条不存在的历史状态会让所有 Provider 被迫复刻假数据。
- 可逆性：高。将来若数据源提供真实记录，补一行并升级 `sample_version` 即可。

## D-18 策略重命名只改当前源码与现行文档，历史材料留旧名
- 背景：`MLMomentumReversalStrategy` → `LightGBM1DStrategy`、`LightGBM30mSmokeStrategy` → `LightGBM30mStrategy` 波及 41 个文件，其中 `.louke/project/reviews/` 与 v0.2-001/v0.5-001 已定稿规格属于历史证据。
- 选择：机械重命名覆盖 `quantide/`、`tests/`、`docs/`、`skills/`、`mkdocs.yml` 与 `quantide/assets`（共 35 个文件）；`.louke/project/reviews/` 与既有已定稿 spec 保持原样，只在 v0.5-003 spec 中说明“历史材料保留旧名”。
- 理由：审查记录与已发布规格是事实存档，改写它们会让历史证据失真；story §3.1 的“约 30 个源码、测试与文档文件”指的是现行代码与文档。
- 可逆性：高。若要统一历史材料，可加一份索引而不改原文。

## D-19 `STRATEGY_ID` 取值用 snake_case
- 背景：现有 `STRATEGY_ID` 是 `"MLMomentumReversalStrategy"`（类名风格），但发现流程实际用 `module.ClassName` 作为内部 ID。
- 选择：新的 `STRATEGY_ID` 取 `lightgbm_1d`/`lightgbm_30m`/`lightgbm_1m`，与 `provider_id`/`factor_id` 的 snake_case 约定一致；内部发现键不变。
- 理由：human-facing ID 与类名解耦后，改名不再牵动预设/模型键；snake_case 与 `^[a-z][a-z0-9_]{2,63}$` 校验复用同一正则。
- 可逆性：中。v0.6 前无迁移负担，但预设中已写入的 `strategy_id` 需同步更新（本版一并处理）。

## D-20 30 分钟“当日盘中卖出”的口径
- 背景：story §4.3 只写“持仓在最早可卖时点，即次日首根 bar 开盘”的去留，评审指出盘中槽位跌出 top-k 时是否卖出没有定义。
- 选择：当日盘中允许卖出，用 `next_open` 在该槽位下一根 bar 开盘成交，并用成交时点 `avail` 判定；当日买入的仓位 `avail=0`，因此卖单根本不发出（而不是发出后被 Broker 拒）。
- 理由：story §4.3 的“最早可卖时点”指 T+1 解锁后的最早时点；当日买入当日不可卖是 A 股规则，不需要额外禁止“发单”这一步，只要 `avail` 判定正确就不会违规。
- 可逆性：高。

## D-21 30 分钟特征预算取“单槽位 p95 ≤ 5 秒”
- 背景：story §3.2.5 要求 spec 按默认标的池给出耗时预算，但未给数值。
- 选择：默认 30 只标的、默认窗口下，单槽位特征+推理 p95 ≤ 5 秒，整日 8 槽位 ≤ 40 秒；超预算记 `timing_budget_exceeded` 诊断。
- 理由：下一根 30 分钟 bar 的开盘在 30 分钟后，5 秒留出两个数量级余量；数值可按实测校准，先固定一个可验收的口径。
- 可逆性：高。数值可在后续版本调整，不改变判定结构。

## D-22 LightGBM 强制单线程确定性
- 背景：NFR-5301 要求逐位一致的 S5 确定性，但 LightGBM 多线程下浮点求和顺序可变。
- 选择：策略路径固定 `deterministic=True`、`num_threads=1`、`force_row_wise=True`。
- 理由：可复现优先于训练速度；30m 默认池 30 只、窗口 480 根 bar 的规模下单线程可接受。
- 可逆性：中。若后续需要并行，需要改为“同种子同线程数”的可复现约定。

## D-23 `STRATEGY_ID` 维持类名约定（取代 D-19 的选择）
- 背景：实现时发现 `DEFAULT_STRATEGY_ID = "LightGBM1DStrategy"`、`strategy_loader` 缓存键、预设文件与大量 Web/测试代码都以类名为键；改成 snake_case 会波及 80+ 处并改变已存预设的解析结果。
- 选择：`STRATEGY_ID` 继续用类名（`LightGBM1DStrategy`/`LightGBM30mStrategy`/`LightGBM1MStrategy`）；策略风洞 S1 的 ID 正则同时接受类名与 snake_case，`factor_presets._strategy_class` 已有的双形态兼容保持不变。
- 理由：story 只要求“类名、`STRATEGY_ID`、文件名直接改名”，未要求改 ID 命名风格；最小改动且不破坏既有预设/发现路径。
- 可逆性：中。若后续统一为 snake_case，需要一次预设与发现键的迁移。

## D-24 策略风洞的离线市场由样本集补齐成自洽市场
- 背景：S2–S5 要接真实回测引擎，但随仓库提交的样本集是**离散夹具**而非连续行情：`calendar` 只有若干边界日（`is_open` 还是 bool），部分标的在中途停更，`limit_price`/`adj_factor` 某些标的某些日缺行。直接喂给引擎时，正确策略也会因为“no data at ...”被拒单，风洞会把夹具的空洞误报成策略缺陷；日历不能直接 `Calendar.load`（bool 的 `is_open` 触发 Arrow 类型错误）。
- 选择：`service/strategy_market.py` 把样本装配成自洽市场：日历 = 样本声明的开市日 ∪ 样本自己的 bar 交易日，`is_open` 统一为整数；限价与复权因子按标的 `forward_fill().backward_fill()`（不早于该标的首行，不会凭空造值）；只保留窗口内**每个交易日/每个 30m 槽位**都有 bar 的标的；30m 运行再要求同一批标的在日线辅助字段里也齐全。默认窗口按周期在样本尾部搜索“至少 floor 只标的完整覆盖”的最近一段（30m floor=2、1d floor=5、1M 取最新连续块起点）。
- 理由：风洞要回答“策略有没有未来函数/超卖/不确定”，不是“夹具有没有洞”。把覆盖不足显式收敛掉，既保留真实撮合与真实账本，又保证判 FAIL 时原因一定在策略侧；被剔除的标的和窗口都落在报告里（`start`/`end` 与指纹）。
- 可逆性：高。样本集扩容或换成连续样本后，这段补齐逻辑自然退化为恒等变换。

## D-25 “成交时点超卖”用 Broker 自身的校验埋点取证
- 背景：S4 要求“成交时点超出可卖数量的卖单即 FAIL，不允许依赖 Broker 拒单”。若风洞自己重放逐笔手数，遇到送转/分红导致的股数调整会与 Broker 的内存持仓不一致，产生假阳性。
- 选择：在子进程里给 `AbstractBroker._validate_sell_shares` 套一层记录器：Broker 在**成交时点**用 `avail` 拒绝的 `InsufficientPosition` 就是 `oversell_at_fill` 证据，直接作为 S4 的 `first_difference`；`replay_oversell` 只保留为夹具级 oracle 与单元测试用。
- 理由：可卖数量的事实只有 Broker 在成交时点最清楚；埋点既不改变撮合语义，也不给策略任何“拒单兜底”的逃生口——被拒本身就是失败证据。
- 可逆性：高。若将来 Broker 的校验签名变化，只需同步这一个适配器。

## D-26 1M 风洞窗口从最新连续块起点起算
- 背景：1M 默认窗口最初按“最近 N 个月”截取，结果第一个决策月没有足够已成熟标签，模型为空，首月不决策；同一配置的两次运行还会因为首月边界不同而分叉（S5 FAIL）。
- 选择：1M 窗口起点取样本**最新连续块**的第一个交易日，终点取倒数第二个月的最后交易日（最后一个月留给“次月开盘执行”）。
- 理由：月线模型的训练历史是决策的前置条件；把历史切掉再要求它当月就出模型，等于用窗口参数制造一个假缺陷。终点留一个月是执行口径（月末决策、下月首日开盘成交）决定的。
- 可逆性：高。窗口仍可被 `--start/--end` 显式覆盖。

## D-27 风洞运行使用私有的月度意图账本
- 背景：`monthly_intent_store` 是进程级、落在 app config 目录的持久 JSON；两个月度策略在 import 时按名绑定它。风洞最初只在 `monthly_intents` 模块里替换，策略仍指向真实账本，于是读到上一次运行遗留的意图，两次相同运行结果不同。
- 选择：风洞在 `offline_market` 里同时替换 `monthly_intents`、`lightgbm_1m`、`monthly_ma` 三个模块的引用，账本放在本次运行的临时目录；运行结束恢复原引用。
- 理由：风洞必须与线上账户状态隔离（NFR-5304/NFR-5301），否则“确定性”和“不污染”都无从谈起。
- 可逆性：高。新增月度策略时把它加进 `_intent_modules()` 即可。

## D-28 风洞观测改用注入的 Broker 子类，而不是改写共享类
- 背景：S4 需要在 Broker 的成交时点可卖校验上取证。最初用 `contextmanager` 给 `AbstractBroker._validate_sell_shares` 打补丁；这既需要 `type: ignore[method-assign]`，又会在进程内留下跨测试泄漏风险（补丁若异常退出会污染其它用例）。
- 选择：`BacktestRunner` 增加 `broker_class` 参数（默认 `None`，每次运行解析为模块当前的 `BacktestBroker`，因此既有测试的模块级替换仍然生效）；风洞传入 `RecordingBacktestBroker` 子类，覆写 `_validate_sell_shares` 与 `_execute_trade` 只做记录，撮合语义不变。观测到的策略类由 `type(...)` 构造，签名是 `type[BaseStrategy]`。
- 理由：子类是一个明确的、可测试的扩展点，作用域限于本次运行；不需要抑制任何类型检查。
- 可逆性：高。`broker_class` 是可选项，默认行为与之前完全一致。

## D-29 回测与仿真的 `buy_amount` 统一按“最坏成交价 + 费用”折算股数
- 背景：AC-5327 要求同一区间回测与仿真的成交逐笔一致。实测两者在 `buy_amount` 上口径不同：回测在开盘前按涨停价（最坏价）折算并按佣金/过户费扣减，仿真按当时的开盘价折算且不扣费用，同一预算会买入不同股数。
- 选择：`ShadowBroker.buy_amount` 与回测同口径——`next_open` 时用当日涨停价、按 `1 + commission + transfer_fee` 折算；`cheat_on_close` 时用当前价。卖出不再强制整手（清仓/零股本就豁免整手），买入仍按整手向下取整。
- 理由：这是两条路径对同一规则的不同实现，而不是两种合理策略；统一后差异只可能来自策略本身。改动落在仿真 Broker 而非回测，是因为回测口径同时被实盘撮合契约引用。
- 可逆性：中。若后续要支持“按开盘价估算”的仿真模式，需要把该口径做成显式配置项。

## D-30 月末决策时刻按交易所时区归一，而不是按 UTC
- 背景：`purge_mask` 把带时区的决策时刻统一转成 UTC 再与 bar 时间比较，而 bar 时间是**交易所本地无时区**时刻；带时区的 10:00 会被当成 02:00，从而放行退出时点尚未闭合的标签。这是 S5 确定性之外的一个真实泄漏。
- 选择：统一转成交易所时区（`get_timezone()`）后去掉时区再比较；新增回归测试固定“aware 与 naive 决策时刻得到同一掩码”。
- 理由：bar 的语义就是交易所本地收盘时刻，比较基准必须与之一致。
- 可逆性：高。纯函数内部实现，签名不变。

## D-31 三个工坊共用一个会话内核，按 `artifact_kind` 选工具集
- 背景：FR-5207 与 FR-5312 都要求"复用因子工坊会话内核"，但三条工具集（因子 6、数据源 4、策略 3）此前只有因子那一套是真的；如果各写一份循环，轮次、取消与三轮修复上限会立刻分叉。
- 选择：抽出 `ai_tool_support`（路径校验、隔离子进程、冒烟预检、拒绝类型、白名单分发）与 `ai_workbench`（每个 kind 一个 `WorkbenchProfile`：提示词、工具 schema、处理器、写入/风洞工具名、id 参数、冒烟失败后禁用的工具、证据卡片渲染器）。`ai_agent` 每轮从会话的 `artifact_kind` 解析一次 profile。
- 理由：同一段轮次/取消/修复上限代码只有一个副本；新增工件类型只加一个 profile。因子路径保留原有接缝（`ai_agent.execute_tool` 仍是被测试与 Web 层替换的模块属性），因此既有 v0.5-001 测试语义不变。
- 可逆性：高。profile 是纯数据，拆回独立循环不改变对外行为。

## D-32 工坊写入即原子替换，冒烟预检先写后检
- 背景：三个 `write_*_plugin` 都要"写文件 → 预检 → 返回证据"，顺序写错会让预检读到不存在的文件（本轮确实踩到）。
- 选择：`write_result` 固定顺序——先原子写入（0600），再跑冒烟检查，最后拼标准结果；标签（`因子`/`Provider`/`策略`）作为参数传入。
- 理由：顺序是契约的一部分，放在共享函数里就不会各写各的；原子替换保证崩溃不留半个插件。
- 可逆性：高。

## D-33 风洞隔离用子进程 + 环境清洗，静态扫描先于比较
- 背景：AC-5213 要求风洞在隔离子进程运行、Provider 进程看不到样本目录，并拒绝引用样本路径或超大值集合的源码。
- 选择：新增 `provider_runner`（子进程，时间/内存预算，切到 scratch 工作目录，清掉名字里带 `SAMPLE` 的环境变量）与 `static_scan`（AST 扫描 `samples/v1` 等路径片段、单字面量 > 50 项）。`check_provider(isolated=True)` 走子进程；CLI 保留进程内路径以便信封可流式输出。静态扫描失败产出 `L0.static` 的 `FAIL`，在任何比较之前返回。
- 理由：CLI 的进程内路径是既有测试与输出契约，改动它会把"隔离"变成"另一个 CLI"；静态扫描放在比较之前，才能挡住"照抄答案"而不是先花时间比对再报错。
- 可逆性：高。`isolated` 是可选参数。

## D-34 `schema_mismatch` 是 FAIL（退出 3），不是证据不足（退出 4）
- 背景：AC-5226 规定 `schema_mismatch`→3，但 `provider_cli._provider_error` 只把 `not_supported` 映射成 2，其余一律 4。
- 选择：`not_supported`→2、`schema_mismatch`→3、其余→4，与风洞 `_provider_error_check` 的 FAIL/INCONCLUSIVE 判定对齐。
- 理由：Provider 返回错误的表是"它做错了"，不是"证据不足"；这与 AC 明文一致。
- 可逆性：高。

## D-35 30 分钟下载在核心初始化完成之后单独执行
- 背景：FR-5208 要求可选数据集"不得阻断核心数据集初始化完成"，而 `all_shsz` 可能跑很久。
- 选择：核心管线仍以 `include_minute=False` 跑完并上报完成，随后用独立任务下载 30 分钟窗口（自己的进度键 `minute30_progress`/`minute30_error`、自己的有界等待）。失败只记录，不回滚核心完成状态。
- 理由：把可选数据集塞进核心管线会让"初始化完成"取决于 BaoStock 的可用性与预算；分开之后两者互不牵连。
- 可逆性：高。

## D-36 样本集原地升级到 v2，v0.6 前不考虑升级
- 背景：v1 的 `bars:1d` 没有 `ex_dividend` 行，`ipo_first_day` 只有北交所一条，导致任何沪深 `bars:1d` Provider 永久 `INCONCLUSIVE`（见 PROGRESS 18:30 条目）。维护者决定"补样本并升版本"，并追加指示：v0.6 发布前不需要考虑升级与向后兼容。
- 选择：**原地更新**——`quantide/assets/samples/` 下的目录由 `v1` 改名为 `v2`，直接写入新文件；不保留 v1 副本，不新建并存的 `samples/v2/` 双目录，不写 v1→v2 迁移或兼容代码。`SAMPLE_VERSION` 同步改为 `v2`；manifest 的 `sample_version`、每文件 `sha256`/行数/区间/case 清单全部重算。静态扫描的样本路径特征从 `samples/v1` 放宽为 `samples/v`，避免下次再改版本时漏检。
- 理由：与 story"v0.6 前不考虑迁移/向后兼容"一致；保留双目录会让"当前样本集"出现两个真相，而 v0.6 前没有任何已发布版本需要兼容。指纹本身已含 `sample_version` 与 `sample_digest`，样本一改旧 `PASS` 自然失效（AC-5208 的通用机制），不需要额外的升级测试或迁移文档。
- 可逆性：高。若将来需要多版本并存，把目录改回带版本的布局并让 `bundled_sample_dir()` 接受版本参数即可，manifest 结构不变。

## D-37 北交所 `bars:1d` 缺 `suspended`/`resumed` 列为 v0.5 已知限制
- 背景：维护者决定，2026-11-25。`bars:1d` 的必测 case 含 `suspended`/`resumed`，而 Tushare `daily` 对停牌日**完全不返回行**（已用 `suspend_d` 对 SH/SZ/BJ 逐一核对），BaoStock 没有北交所覆盖，因此这一格无法在不伪造的前提下补齐。后果：北交所单市场 `bars:1d` 永远 `INCONCLUSIVE`，AC-5225"内置 Tushare Provider 完整 L1/L2/L3 得 `PASS`"在 BJ 上不成立。此前记为待维护者（见 PROGRESS 2026-11-24 20:55 条目）。
- 选择：v0.5 接受该限制，v0.6 再处理。**不改**内置 Tushare 适配器行为（不用 `suspend_d` 合成停牌行），**不改** `interfaces.md` §3.4 的必测 case 表，**不伪造**样本行。北交所单市场 `bars:1d` 与 `bars:30m` 的北交所格判 `INCONCLUSIVE` 是预期结果。在 `acceptance.md` 的 AC-5225/AC-5215 加注"v0.5 已知限制，见 D-37"；补一条钉住"BJ 单市场 → `INCONCLUSIVE`，原因缺 `suspended`/`resumed`"的测试，防止被悄悄改成 `PASS`；已知限制写进 `docs/data-wind-tunnel.md` 与发布说明草案。AC-5225 的沪深部分仍须有完整证据。
- 理由：三种"修法"（合成停牌行、裁剪必测 case、伪造样本）都会改动已定稿契约或让样本与真实接口不一致；而沪深与 `SH+SZ`/`SH+SZ+BJ` 组合已能 `PASS`，v0.5 的真实缺口只有"仅北交所"这一格。把它写成可见的已知限制比悄悄放宽门禁更诚实。
- 可逆性：高。v0.6 若引入 BJ 覆盖的数据源（或决定按数据源能力裁剪必测 case），只需改动 `REQUIRED_CASES` 或适配器，钉住的测试会立刻提示语义变化。

## D-38 `STRATEGY_ID` 保留类名，修订 v0.5-003 文档措辞
- 背景：维护者决定，2026-11-25。AC-5301/AC-5302 的验收文字写 `strategy list --json` 返回 `lightgbm_1d`/`lightgbm_30m`/`lightgbm_1m`，而 D-23 已决定 `STRATEGY_ID` 用类名（`LightGBM1DStrategy` 等），实现与测试均按类名。这是验收文字与已定稿实现的冲突，此前记为待维护者。
- 选择：保留 D-23 的类名约定，**修订验收文字**而不是改代码。修订 v0.5-003 `acceptance.md` 的 AC-5301/AC-5302、`spec.md` FR-5301 的命名表、`interfaces.md` §1/§6/§8 中把 snake_case 当作 `STRATEGY_ID` 的地方；**模板名**（`strategy init --template lightgbm_1d`）与**文件名**维持现状。已核对代码：`TEMPLATE_NAMES` 为 `lightgbm_1d`/`lightgbm_30m`/`lightgbm_1m`，`STRATEGY_ID` 为三个类名，`strategy list --json` 同时输出 `strategy_id`（类名）与 `bar_interval`，与 `test_list_reports_every_strategy_as_unverified` 一致。修订处注明"2026-11-25 维护者修订，见 D-23"。
- 理由：D-23 的理由（`DEFAULT_STRATEGY_ID`、loader 缓存键、预设文件、Web 与测试都以类名为键）仍然成立，改代码会波及 80+ 处并改变已存预设解析；而 AC 文字只是描述性列举，修订文字的成本与风险都更低。模板名与文件名本来就是另一层命名（用户可见的 CLI 参数），无需与 `STRATEGY_ID` 一致。
- 可逆性：高。若将来统一为 snake_case，仍需一次预设与发现键的迁移，届时同步改回验收文字即可。

## D-39 跨周期因子可用性规则（30m/1M 使用日线因子）
- 背景：`align_daily_to_slots` 从日线帧里出现过的日期推“前一交易日”。回测里 d 日日线已存在故正确；仿真/实盘 `include_forming_bar=False` 使 d 日日线不存在，`previous.get(d)` 为 `None`，d 日所有槽位日线因子变 null，`fit`/`score` 里 `fill_null(0.0)`，训练有因子、打分全 0 且无告警（2026-11-26 维护者裁决，见工单 P0/D-39）。
- 选择：新增纯函数按 `slot_time`、`session`、`ExecutionPlan` 与交易日历决定“因子源日期”。默认只用 **d 的前一交易日（按交易所日历，用 `bar_access.previous_session`，不再从数据帧推断）及更早** 的日线 bar。唯一例外：t 是 d 日最后一个 30m 槽位且 `resolve_execution(...).mode == "cheat_on_close"` 时，允许用 d 日的 forming bar（30m 与 1d 的 forming bar 都可用），决策时点 = 收盘 − n 分钟（D-47）。训练与推理调用同一函数。跨周期因子整截面全 null 视为数据缺失（`_data_missing=True`，本槽位不决策、`WARNING`），不得 `fill_null(0.0)` 打分；训练时跨周期因子为 null 的行不进训练。
- 理由：回测与仿真对同一规则必须逐位一致；从数据帧推断前一日在仿真形态下会静默失效，是 P0。
- 可逆性：高。规则集中在一个纯函数，改规则只改该函数与指纹标识。
- 规格修订：v0.5-003 `spec.md` FR-5304/5305/5306/5310、`interfaces.md` §3、`acceptance.md` AC-5303/AC-5311（2026-11-26 维护者修订，见 D-39）。

## D-40 跨周期因子按 D-39 规则开放（AC-5315 按原文实现）
- 背景：注册表 `resolve_feature_selection` 按周期严格过滤，拒绝 1d→30m，与 AC-5315/FR-5310 表格相反（B2）。
- 选择：改为“同周期 + 粗→细”：`30m` 可用 `30m`、`1d`；`1M` 可用 `1M`、`1d`；`1d` 引用 `30m` 仍拒绝并说明。`FactorPreset` 增加每个因子的来源周期与对齐规则（`feature_intervals` + 规则标识）并纳入指纹，改规则即 `STALE`。`LightGBM30mStrategy`/`LightGBM1MStrategy` 设 `SUPPORTS_FEATURE_SELECTION = True` 并接受预设因子，去掉 `feature_columns()` 硬编码；未指定预设时默认集合与现状一致。1M 与 30m 共用 D-39 的同一规则函数。
- 理由：AC-5315 原文要求允许，实现相反；维护者裁决按原文实现。
- 可逆性：高。注册表规则与预设字段集中。
- 规格修订：v0.5-003 `spec.md` FR-5310、`acceptance.md` AC-5315（2026-11-26 维护者修订，见 D-40）。
- **执行备注（2026-11-26）**：注册表层面已完成（`30m`/`1M` 可引用 `1d`，`1d` 拒绝 `30m`）；`FactorPreset` 已记录 `feature_intervals` 并纳入指纹。`LightGBM30mStrategy` 已设 `SUPPORTS_FEATURE_SELECTION = True` 并从 `config["features"]` 解析因子（30m + 日线）。`LightGBM1MStrategy` 的模型用月度特征（`MONTHLY_FEATURE_IDS` = momentum/volatility/last_return，由月线派生），把任意预设因子接入月度模型需要重做特征面板，且默认集必须保持 `MONTHLY_FEATURE_IDS` 不变；为避免“预设被静默忽略”，1M 暂不设 `SUPPORTS_FEATURE_SELECTION`（保持默认），1M 的预设驱动因子记入待维护者/ v0.6。注册表侧的 AC-5315 要求已满足并有测试。

## D-41 跨周期因子子集消融推迟到 v0.6
- 背景：AC-5325 的“跨周期因子子集消融对比”“含跨周期因子的 SHAP 可复现”与“预设记录来源周期”混在一起（B1）。
- 选择：消融对比与 SHAP 可复现记为 v0.6；“在预设中记录来源周期”由 D-40 在 v0.5 完成。AC-5325 加注拆分。
- 理由：消融/SHAP 依赖预设驱动因子的完整接线，与 D-40 分阶段。
- 可逆性：高。仅验收文字拆分。

## D-42 30m 聚合与日线一致性：容差判定 + 明确报告
- 背景：实测 high/low 25/35 天不等（30m 区间落在日线区间内，是快照合成分钟线漏瞬时极值的系统性差异），volume/amount 比值 0.988–1.012 且单位一致；真实错误仅 `000040.SZ 2024-07-10`（30m 全 null/suspended，同日日线正常）。
- 选择：判定口径写入 v0.5-002 `spec.md` L3 第 3 条与 `interfaces.md` §3.4：首根 open / 末根 close 对日线 open/close 相等（容差 0.5 最小价位）；high/low 只要求包含关系；volume/amount 求和相对误差 ≤ 2%；一边停牌另一边有成交记差异。整项仍为 `WARN`。检查放同一服务层函数，数据风洞（同 Provider 两组输出）、本地跨源检查（初始化向导 + enable Provider 当场返回 + 持久化报告）三入口共用。样本集只原地修正 `000040.SZ 2024-07-10`，且必须先从 BaoStock 重新取数核实，不得手工伪造；其余样本不动。
- 理由：系统性差异不是缺陷；判 FAIL 会让所有 Provider 永久不过。样本修正是唯一真实错误。
- 可逆性：中。改判定口径会改变 WARN 分布。
- 规格修订：v0.5-002 `spec.md` L3、`interfaces.md` §3.4、`acceptance.md` AC-5307（2026-11-26 维护者修订，见 D-42）。
- **执行备注（2026-11-26）**：本机环境无法连接 BaoStock（`baostock.com:10030` 连接超时），无法“先从 BaoStock 重新取数核实”。按硬约束“不得手工伪造”，该样本修正**未执行**，记入“待维护者”（见 RELEASE-READINESS）。

## D-43 AC-5323 改为金标准测试验收
- 背景：五个 30m 内置因子是纯函数，未注册成 `FactorPlugin`，风洞 30m 路径不可达（B7）。
- 选择：AC-5323 修订为“由 `ground_truth/datasets/test_minute_factors.py`（9 项）的函数级金标准断言覆盖”；“通过因子风洞 30m 路径”记为 v0.6。不得声称这些因子走过了因子风洞。
- 理由：包装成插件会改变内置因子注册表与 ML 默认因子清单，影响面大于收益。
- 可逆性：高。仅验收口径。

## D-44 AC-5218 剩余预算降级
- 背景：`minute30_plan` 只有进度与北交所提示，无 BaoStock 剩余额度展示（B5）。
- 选择：AC-5218 修订为“`all_shsz` 为后台任务并展示进度与北交所提示”；BaoStock 剩余预算展示记为 v0.6（BaoStock 无公开额度接口，只能本地计数）。
- 理由：无公开接口，v0.5 不臆造。
- 可逆性：高。仅验收口径。

## D-45 52xx/53xx 机器 AC 矩阵（发布前必须完成）
- 背景：`quantide/audit/acceptance.py` 只收 AC-40xx/50xx，`run_v05_acceptance.py` scope 只有 `AC-50`（B4）。
- 选择：扩展 `acceptance.py`（新增 `acceptance_v05_002.py`/`acceptance_v05_003.py`）为 AC-5201～5228、AC-5301～5327 逐项绑定测试节点；`run_v05_acceptance.py` scope 覆盖 `AC-52`、`AC-53`；相应修改 `tests/quality/test_acceptance_baseline.py` 的前缀假设。已撤销或推迟的 AC 在矩阵里显式标注状态与决定编号，不得静默缺席。RELEASE-READINESS 覆盖数字以矩阵运行结果为准。
- 理由：否则“发布就绪”永远靠人工判断。
- 可逆性：高。矩阵是数据表。

## D-46 `DuplicateProviderId` 保持现状
- 背景：发现阶段要求文件名==provider_id，重复 id 先被判 `FilenameMismatch`，`DUPLICATE_PROVIDER_ID` 永不触发（B6）。
- 选择：保留防御分支，不改代码；RELEASE-READINESS 已有说明即可。
- 理由：实质要求（同一 id 不产生两个 Provider）已由 `FilenameMismatch` 覆盖。
- 可逆性：高。

## D-47 收盘价成交的决策时点改为“收盘前 n 分钟”参数
- 背景：`cheat_on_close` 的决策时点硬编码 14:57，散落在 `backtest_options`、`runner`、`backtest_restore`、`strategy_runtime`、`lightgbm_1d` 等处。
- 选择：决策时点 = 当日收盘时间 − n 分钟，n 为参数默认 3（默认仍 14:57）。收盘时间取会话定义（`execution_clock.session_close_time`），不硬编码。新增全局设置 `cheat_on_close_lead_minutes: int = 3` 替代 `cheat_on_close_time: str`；解析优先级 config > 策略类属性 > `default_config()` > 全局设置，结果放进 `ExecutionPlan`。校验 n 为整数 ≥ 1，日线/月线上限沿用 09:00–15:00 含义，**30m 要求 1 ≤ n ≤ 29**，否则拒绝并说明；非法持久化值回退 3。**旧值不迁移**：持久化的 `cheat_on_close_time` 直接忽略，删除该字段及 `parse_cheat_on_close_time` 等。集合竞价窗口（14:57–15:00）是交易所规则，由“收盘 − 竞价时长（3 分钟）”导出，不与 n 绑定。**`auction_close` 与 `close` 合并**：两者都解析为同一个 `cheat_on_close` 计划，`FillVariant` 只剩 `next_open`/`cheat_on_close`；`fill_timing="auction_close"`/`"close"`、`cheat_on_close=True` 作为输入别名，解析结果相同。溯源：回测/仿真记录同时记录 n 与解析后的时刻；风洞指纹与预设纳入 n，改 n 即 `STALE`；报告徽章显示实际决策时刻。
- 理由：参数化让提前收盘与自定义决策时点自然跟随；合并消除两条等价路径的分叉。
- 可逆性：高。规则集中在 `resolve_execution` 与 `execution_clock`。
- 规格修订：v0.5-003 `spec.md`/`interfaces.md` 执行时序、`docs/execution.md`（2026-11-26 维护者修订，见 D-47）。

## D-48 策略指纹收窄为用户侧代码（R-01）
- 背景：`declaration_from_class` 用 `inspect.getsource(strategy_class)` 只取类体，模块级函数/常量改了指纹不变；用户/AI 写的因子插件源码不进指纹；`getsource` 失败退回空串仍 PASS。
- 选择：`quantide/` 包内模块（含内置策略、内置因子库）属于**框架**，由开发期测试与 review 保证，最终用户不得修改，**在文档中声明即可，不做运行时强制**，框架模块不进策略指纹（用 `framework:<__version__>` 作身份）。用户侧代码三处缺口补齐：(1) `source_hash` 改为哈希策略所在**整个源文件** + 用户策略目录下被 import 的模块；(2) 对来自插件的所选因子，把 `factor_source_hash` 写入指纹，内置因子不哈希；(3) 读不到源文件时 S1 判 `INCONCLUSIVE`，不用空串。指纹加入框架版本号，升级框架后旧 PASS 失效。文档：`docs/strategies.md` 与 Skill 写明“`quantide/` 是框架，不支持修改；自定义逻辑放在用户策略目录”。
- 理由：框架正确性靠开发期保证，运行期强制既昂贵又无意义；真正的身份风险在用户代码。
- 可逆性：高。哈希输入集中在 `declaration_from_class` 与 `scope_for_local`。

## D-49 dev stub 模式 v0.6 移出生产代码
- 背景：`quantide/config/dev_stubs.py` 反向 import `tests.e2e.support`，只能在源码仓库用；`quantide/` 内约 7 个文件为它写分支，`StockList.load` 在 stub 模式下强制刷新证券列表，是 e2e 偶发访问 Tushare 的根源。
- 选择：**v0.5 不动 stub 相关代码**。v0.6 改为独立的开发启动脚本（放 `scripts/` 或 `tests/` 下），启动前打补丁，效果不变；`quantide/` 里不再出现 `dev_stubs_enabled()` 分支，`--stub` CLI 参数随之移除或改为调用该脚本。v0.5 只在 RELEASE-NOTES 的“已知限制/计划”里写明。
- 理由：改动面横跨 7 个文件且与 v0.5 发布目标无关；v0.6 一次性移出更干净。
- 可逆性：高。补丁脚本与原分支等价。

## D-51 文档发布面测试收窄为仅检测死链与破图（维护者裁决 2026-12-03）

- 背景：`tests/quality/test_v05_release_surface.py` 原有 4 个测试方法，除检查 mkdocs 索引构建外，还对 README/docs 的具体措辞（"AI 因子工坊""确定性风洞""SHAP""Shadow-Run""免 Token"、竞品对照名单、首图文件名 `four-pillars.svg`）、过期状态短语、`docs/native-installation.md` 的校验步骤顺序与具体命令文字、已撤销体验包的禁用词，做硬编码字符串/顺序机械比对。
- 维护者裁决：文档内容主要给人看，或给"聪明的大模型"看；语义/措辞层面没有值得反复复用的机械规则，这类判断应交给人工或 LLM review，而不是用会随文案演进而频繁碎掉的字符串匹配固化。
- 选择：`test_v05_release_surface.py` 收窄为只做结构性检查——mkdocs 索引确实由 README 渲染而来（无 badge、无 `docs/` 前缀残留）、README 与 `docs/**/*.md` 中所有本地（非 URL）Markdown 链接都能解析到真实文件、所有本地图片都能解析到真实且未损坏的文件。原有 4 个方法整合为 3 个新方法：`test_index_mirrors_readme_without_badges_or_doc_prefixed_links`、`test_local_markdown_links_resolve_to_existing_files`、`test_local_images_resolve_to_existing_valid_files`。
- 受影响的验收条款：AC-5014、AC-5021（均在 v0.5-001 `acceptance.md`）、AC-5228（v0.5-002）、AC-5321（v0.5-003）的证据绑定改指向上述新方法；四条验收文字已同步改写，说明语义/措辞准确性不再由测试断言，改为 review 职责。`quantide/audit/acceptance.py`、`acceptance_v05.py`、`acceptance_v05_002.py`、`acceptance_v05_003.py` 的证据绑定与说明文字同步更新。
- 例外说明（不属于本裁决自动一并移除）：`test_native_install_checks_and_unsigned_release_steps_are_first` 检查的是"校验步骤必须排在安装步骤之前"这一安全相关的文档结构，与纯措辞/营销文案性质不同；本裁决仍将其移除以满足"只留死链/破图检测"的明确指示，但如果这条安全性保护仍有价值，应补一条范围更窄、只检测步骤顺序（不锁具体命令文字）的测试，而不是假定它已被结构性检查覆盖。
- 理由：机械字符串/文件名锁定在文案迭代（如本次改 slogan、换首图）时必然碎掉，维护成本高且不产生实质保障；死链与破图是少数能稳定复用、机器判断优于人工巡检的结构性规则，值得保留。
- 可逆性：高。测试文件与证据绑定均可随时再细化或恢复。
- 已知限制：本次改动未能在当前环境中实际运行 `pytest`（沙箱无法启动子进程/`.venv`），`acceptance.py` 的 `collect_manifest()` 校验（新证据选择器是否被真实收集到）尚未在真实测试环境中确认，需要维护者或 Claude Code 在能跑测试的环境里验证一遍再提交。

2026-12-03 回填：R-13/R-14 中 Provider 注册表损坏的三入口诊断已由 AC-6009 收口；验收依据见 `v0.6-002-v05-carryover/acceptance.md`。

2026-12-03 回填：第二轮 P1“策略报告截断异常静默、可能误删部署指纹”已由 AC-6010 收口；保护集合无法可靠取得时保留报告，恢复可读后再裁剪。验收依据同上。

2026-12-03 回填：R-05 的 CE 实盘部署边界已由 AC-6012 收口；启动与恢复统一拒绝实盘运行，仿真仍按原门禁运行。验收依据同上。

2026-12-03 回填：D-40 留待后续的 1M 预设日线因子接线已由 AC-6003 在因子专线独立验收；月末采样使用真实交易日历，未配置预设仍保持原模型特征。待联合回归，验收依据同上。
