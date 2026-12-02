# 启停、升级与备份恢复

后台服务运行网页、同步任务和策略。macOS 默认提供菜单栏 **M** 控件，可查看状态、启停服务、打开网页和日志目录。退出菜单栏控件不停止服务，重新显示时打开用户“应用程序”中的 Millionaire，或运行 `millionaire control`。Windows 使用系统托盘控件，右键提供同类操作，双击打开网页；退出后可从“开始菜单 → Millionaire Controller”、桌面快捷方式或内置 `runtime\python.exe -m quantide.cli control` 重新打开。Ubuntu 桌面使用窗口式控制器。只停止某个策略请使用“系统维护 → 运行保障 → 运行时监控”。

## 日常启停

macOS 默认用户服务：

```bash
millionaire service status
millionaire service stop
millionaire service start
```

Ubuntu 系统服务：

```bash
sudo millionaire service status
sudo millionaire service stop
sudo millionaire service start
sudo journalctl -u millionaire -n 100 --no-pager
```

Windows 优先使用系统托盘菜单；命令行可在管理员 PowerShell 中运行安装目录自带 Python：

```powershell
& 'C:\Program Files\Millionaire\runtime\python.exe' -m quantide.cli service status
& 'C:\Program Files\Millionaire\runtime\python.exe' -m quantide.cli service stop
& 'C:\Program Files\Millionaire\runtime\python.exe' -m quantide.cli service start
```

更改安装目录后对应替换路径。不要在服务已经运行时再用前台命令启动第二实例。默认网页 `http://127.0.0.1:8130`，`/api/health` 可检查进程是否响应；健康响应不能替代数据完整性、行情新鲜度或策略对账结果。服务启动后会在启动自检通过时，用后台线程预导入第三方库（`arrow`、`numpy`、`pandas`、`polars`，以及已安装时的可选 `lightgbm`、`scikit-learn`），日志中显示“页面缓存预热完成”。预热**只做第三方库导入**：不导入任何项目模块，因而不读取数据库、不扫描插件目录、不执行用户策略、不调用运行时或布局逻辑，也不代表策略缓存已就绪；首个策略页仍会按数据库内容按需导入策略模块。预热失败或缺少可选 ML 依赖只影响首个页面的加载速度，不改变功能可用性。服务关闭时会通知预热线程停止并等待最多 5 秒，随后照常关闭数据库；即使线程超时，它也只继续完成第三方库导入，不会访问已关闭或重绑的 SQLite。

## 哪些目录需要保留

| 安装方式 | 配置/账户目录 | 默认行情目录 | 服务日志 |
| --- | --- | --- | --- |
| macOS 用户 | `~/.config/millionaire` | `~/.millionaire` | 配置目录的 `logs` |
| macOS 系统服务 | `/Library/Application Support/Millionaire/config` | 同级 `data` | 配置目录的 `logs` |
| Ubuntu 原生包 | `/var/lib/millionaire/config` | `/var/lib/millionaire/data` | systemd journal |
| Windows 原生包 | `C:\ProgramData\Millionaire\config` | 同级 `data` | `C:\ProgramData\Millionaire\logs` |

wizard 中自定义的数据目录优先；环境变量 `QUANTIDE_CONFIG_HOME` 可以指定配置目录。全新安装默认使用 `millionaire` 目录；升级已有安装时，如果新的 `~/.config/millionaire` 或 `~/.millionaire` 尚不存在，会继续使用已有的 `~/.config/quantide` 和 `~/.quantide`，避免丢失原配置与行情数据。配置目录中的 `quantide.db` 保存认证、配置、账户/委托/成交和跟踪事实；还应完整保留 `providers/`（含 `registry.json`）、`strategies/strategy_reports.json`、`consistency_report.json`、模型、`backtest_logs/`、`audit-reports/`、运行规格、日志及 `extensions/`。如通过向导或“系统设置 → 工作目录”将“用户因子目录”“用户策略目录”配置在配置目录之外，也需一并备份。日常日志中的目录和状态可以帮助核对服务实际使用了哪套配置。

源码前台运行时，未配置行情目录会使用系统临时目录中的 `millionaire/runtime-<用户标识>/market`；已有 wizard 数据目录优先于 `QUANTIDE_DATA_HOME`。长期使用应在 wizard 中选择持久目录，临时目录可能被系统清理。`start.sh` 的开发日志通过 `QUANTIDE_LOG_HOME` 设置，默认在上述临时根目录的 `logs`。原生安装器会显式设置表中的持久服务目录。源码树内部路径会被拒绝；完整解析与开发产物规则见[仓库布局](project-layout.md)。

## 一致性备份

本版没有一键备份/恢复命令。可靠的简单做法是：

1. 记录版本、配置目录、行情目录及可能独立配置的“用户因子目录”和“用户策略目录”，使用控制器或服务命令停止后台服务。
2. 确认服务已停止且没有另一个前台实例，完整复制/归档配置目录、行情目录、用户因子目录和用户策略目录。
3. 不遗漏 SQLite 的同目录辅助文件、JSON（如 `registry.json`、`strategy_reports.json`）、Parquet 分区和索引；不能只拷一张表。
4. 备份保存在独立位置并标记时间/版本，再启动服务。

离线备份应在副本上验证：数据库完整性、行情可读性、报告可重开、账户与运行规格一致。备份含认证与 token，分享排障材料时不要直接上传整份备份。

## 恢复

停止服务，先保存当前故障目录，再在空的目标位置恢复同一时间点的完整备份。恢复原目录关系和服务账户权限，使用兼容程序版本启动。逐项检查登录、数据范围、账户持仓/活动委托、策略运行状态及行情源。不要混合不同时间的数据库和运行规格。若业务状态仍不明确，先停止相应策略并核对，不以反复重启替代对账。

## 升级与卸载

升级前做一致性备份，下载并校验同平台新版本，再重复运行安装程序。**注意（升级重启与门禁语义）**：服务重启恢复运行中的仿真策略时，会用当前用户策略源码、配置、外部因子源码与当前程序版本号（`quantide.__version__`）重新计算指纹，并与部署时持久化的 `gate_fingerprint` 及 `PASS` 报告核对。**版本升级或代码/参数修改后，原运行中的仿真策略不会自动恢复运行**，而是会被门禁拦截并标为 `blocked`（同时写入严重风险事件“重启恢复被门禁阻止”），需要重新运行本地行情策略风洞（拿到当前 `PASS`）后再重新转入仿真；缺少 `gate_fingerprint` 的旧版部署规格同样不会自动恢复。

此外升级至 v0.5 需留意行为变更：自定义 Dataset Provider 启用更严格的模块白名单静态扫描（旧自定义 `PASS` 可能转为 `STALE`/`FAIL`）；损坏的 `registry.json` 直接报错阻断而不静默回退；回测默认滑点为 `0.001`，`stamp_tax` 统一折叠入 `stamp_duty`；30 分钟策略禁用 `cheat_on_close`。升级成功后核对服务版本、数据目录、扩展加载和关键报告。macOS 安装脚本会在新服务检查失败时尝试恢复上一程序版本；它不代替数据迁移前的备份。

默认卸载保留持久数据及扩展。Ubuntu `apt remove` 保留，`apt purge` 删除持久目录；Windows 卸载中的显式删除数据选项会清除，macOS 使用安装时输出的卸载脚本。重新安装前明确是保留旧账户还是创建新实验，不要误将旧柜台数据库当作新本金。

## 服务器与重启

Ubuntu/Windows 系统服务随开机启动；macOS 默认 LaunchAgent 随用户登录启动，无人登录服务器需另外配置系统 LaunchDaemon，见[安装](native-installation.md)。同版本下的自动进程恢复与门禁快速复核（未升级/未改代码及因子）已经纳入验收，真实操作系统断电及多个完整交易日无人值守的范围见[平台验证边界](scope.md)。
