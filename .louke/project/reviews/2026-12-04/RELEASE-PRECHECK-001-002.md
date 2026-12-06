# 001 × 完整 002 首次组合预检（仓外候选）

> 日期：2026-12-04
> 候选：`/private/tmp/millionaire/831ca92ccc30/ac6008/release-precheck2-075417/repo`
> 报告与证据：`/private/tmp/millionaire/831ca92ccc30/ac6008/release-precheck2-075417/`（`REPORT.md`、5 份 JUnit、`patches/`、`probes/`、`take-list.txt`、`input-hashes.txt`、`candidate-hashes.md`）
> 输入：001 `/Users/openclaw/workspace/millionaire` HEAD `f4167f7`（含今日移入的 AC-5112）；002 `/private/tmp/millionaire/64ee9db29116/ac6013-typed-fix`（已验三线）
> 约束遵守：源树只读、副本内试补丁；未暂存/提交/合并/推送/打标签/发布/部署；未启动真实服务；未动真实用户数据、README、图片；测试全用临时 profile 与离线 fixtures/doubles。

## 结果

- **5401 例，0 失败 / 0 错误 / 2 既有跳过**（5 份 JUnit，真退出码全 0）
- `mypy quantide` 538 文件 0 错；`check_quality` 4/4 PASS；`--check-layout` 通过；候选根无生成物
- 优先面全通：v1 profile 的 health（`readiness=True`）、`factor list`（29 项，CLI 子进程 rc=0）、正常插件加载、未来插件 `Incompatible` 拒绝、AC-5112 模型版本八例、向导真实下载、`provider_registry_corrupt` 与记录损坏降级

## 关键决策

- 以 001 工作区为底 + 叠加 002 的 151 个文件，**10 个重叠文件全部三方合并**（`git merge-file --diff3`，基 `8640041`），无整文件覆盖。
- `plugins.py` 字段并集时把 `api_version` 留在最后，保住 AC-5112 的位置契约；`builtin` 前置。
- AC-5112 三例把“用户插件集合”断言改到 `external_plugins`（002 的 `plugins` 已含 5 个内置 30m 因子），语义等价。
- 保留 `dev_stubs.py`（001 仍测），但生产已无引用。
