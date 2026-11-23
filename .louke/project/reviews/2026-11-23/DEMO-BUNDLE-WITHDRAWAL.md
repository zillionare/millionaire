# 决策记录：撤销内置 Demo Bundle（离线体验数据包）

- 日期：2026-11-23
- 状态：已生效
- 决策者：维护者
- 影响版本：v0.5-001（AI 因子发布规格）、v0.5-002（数据源）、v0.5-003（多周期策略）

## 背景

v0.5-001 规格原包含 `FR-5005`「免 Token 内置/一键离线体验数据包（Demo Bundle）」，
并据此定义了：

- `AC-5009`：无网络环境下用内置体验包跑通因子检验、LightGBM 回测与 SHAP 解释；
- `AC-5010`：体验包与正式 `data_home` 物理隔离、不触发外部同步；
- `NFR-5001` 中的“内置体验数据包可离线验证”；
- `NFR-5005`：体验包静态资源增量 ≤ 15 MB；
- `interfaces.md` 第 4 节：`quantide/assets/demo_bundle/` 只读资源与
  `data_source_mode = "demo_bundle"`；
- `test-plan.md` 中的 Demo 数据包隔离挂载与体积预算证据。

## 决策

自 2026-11-23 起，**不再分发内置行情体验包**。相关资源、生成脚本、页面入口与
测试全部移除：

- 删除 `quantide/assets/demo_bundle/`、`quantide/service/demo_bundle.py`、
  `scripts/build_demo_bundle.py` 及其 UI/测试；
- 移除验收矩阵中的 `AC-5009` / `AC-5010`，但保留显式的“已撤销”记录，避免
  静默放宽验收门槛；
- “免 Token 起步”改为初始化向导第 5 步选择 **BaoStock 免 Token 沪深历史日线**
  （需联网，首次下载耗时取决于所选区间）。

## 理由

1. 内置行情包需要持续构造、脱敏与校验，维护成本高于收益，且容易与正式数据源
   口径漂移。
2. BaoStock 日线已能提供免 Token 的在线起步路径，覆盖“首次安装即可试用”的
   核心诉求。
3. 移除后安装包更小，也消除了“体验数据”与“正式数据”两套口径并存的解释成本。

## 后果与替代

- `NFR-5001` 不再要求体验包离线验证；其余离线校验项不变。
- `NFR-5005` 的 15 MB 体验包预算随 `FR-5005` 一起失效，静态资源只保留文档图示
  等必要内容。
- `interfaces.md` 中 `data_source_mode` 只保留 `"standard"`。
- 新增门禁：`tests/quality/` 解析 `acceptance.md` 的 AC 表，要求“有效 AC 集合 ==
  `ACCEPTANCE_ENTRIES` 键集合”，且已撤销条目必须带撤销标记。这样未来若有人
  再次删除 AC 而不更新需求基线，测试会失败。
