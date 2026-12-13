"""应用程序全局状态模型

用于存储初始化标志、全局配置等应用级状态数据。
"""

import datetime
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from quantide.config.settings import Settings

from quantide.config.features import supports_live_trading
from quantide.config.settings import DEFAULT_EPOCH
from quantide.core.init_wizard_steps import WIZARD_FINAL_STEP
from quantide.data.models.base import Entity


def _has_explicit_data_source(state: "AppState") -> bool:
    """Infer an existing operator choice for states persisted before the flag existed."""
    return (
        state.init_completed
        or bool(state.tushare_token)
        or state.data_source not in {"", "tushare"}
    )


def _coerce_int(value: Any, default: int, *, minimum: int | None = None) -> int:
    """Return ``value`` as an int, clamped to ``minimum`` and falling back on error."""
    try:
        parsed = int(value)
    except Exception:
        return default
    return max(minimum, parsed) if minimum is not None else parsed


def _normalize_state_ints(state: "AppState") -> None:
    """Coerce the persisted integer fields, keeping the historical defaults."""
    if not isinstance(state.app_port, int):
        state.app_port = _coerce_int(state.app_port, 8130)
    if not isinstance(state.gateway_port, int):
        state.gateway_port = _coerce_int(state.gateway_port, 8000)
    if not isinstance(state.gateway_timeout, int):
        state.gateway_timeout = _coerce_int(state.gateway_timeout, 10, minimum=1)
    if not isinstance(state.history_years, int):
        state.history_years = _coerce_int(state.history_years, 1, minimum=1)


def _normalize_state_dates(self: "AppState") -> None:
    """Restore persisted dates and initialization timestamps."""
    if isinstance(self.init_started_at, str):
        self.init_started_at = datetime.datetime.fromisoformat(self.init_started_at)
    if isinstance(self.init_completed_at, str):
        self.init_completed_at = datetime.datetime.fromisoformat(self.init_completed_at)
    if isinstance(self.history_start_date, str):
        self.history_start_date = datetime.datetime.strptime(
            self.history_start_date, "%Y-%m-%d"
        ).date()
    if isinstance(self.epoch, str):
        self.epoch = datetime.datetime.strptime(self.epoch, "%Y-%m-%d").date()
    if isinstance(self.created_at, str):
        self.created_at = datetime.datetime.fromisoformat(self.created_at)
    if isinstance(self.updated_at, str):
        self.updated_at = datetime.datetime.fromisoformat(self.updated_at)
    if not isinstance(self.init_completed, bool):
        self.init_completed = str(self.init_completed).lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
    if not isinstance(self.gateway_enabled, bool):
        self.gateway_enabled = str(self.gateway_enabled).lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
    if not isinstance(self.data_source_selected, bool):
        self.data_source_selected = str(self.data_source_selected).lower() in {
            "1",
            "true",
            "yes",
            "on",
        }


@dataclass
class AppState(Entity):
    """应用程序全局状态

    单例表设计，只存储一条记录（id=1）。
    用于管理初始化状态、全局配置等。
    """

    __table_name__ = "app_state"
    __pk__ = "id"
    __indexes__ = ([], False)  # 无索引

    id: int = 1  # 固定为1，单例表

    # ========== 初始化相关标志 ==========
    init_completed: bool = False
    """初始化是否完成"""

    init_started_at: datetime.datetime | None = None
    """初始化开始时间"""

    init_completed_at: datetime.datetime | None = None
    """初始化完成时间"""

    init_version: int = 1
    """初始化版本，用于未来升级"""

    init_step: int = 0
    """当前初始化步骤（0-6），用于意外中断后恢复"""

    # ========== 运行环境 ==========
    app_home: str = ""
    """应用 home 目录"""

    factor_dir: str = ""
    """用户因子插件目录"""

    strategy_dir: str = ""
    """用户策略目录"""

    app_host: str = "127.0.0.1"
    """应用监听地址（默认仅本机）"""

    app_port: int = 8130
    """应用监听端口"""

    app_prefix: str = "/millionaire"
    """应用 API 前缀"""

    # ========== 网关配置 ==========
    gateway_server: str = ""
    """网关服务地址"""

    gateway_port: int = 8000
    """网关服务端口"""

    gateway_base_url: str = ""
    """网关 HTTP 地址"""

    gateway_scheme: str = "http"
    """网关协议"""

    gateway_api_key: str = ""
    """网关 API Key"""

    gateway_username: str = ""
    """网关登录用户名"""

    gateway_password: str = ""
    """网关登录密码"""

    gateway_timeout: int = 10
    """网关请求超时秒数"""

    gateway_enabled: bool = False
    """是否启用 gateway（未启用则禁用仿真与实盘）"""

    runtime_mode: str = "live"
    """运行模式"""

    runtime_broker_adapter: str = ""
    # Deprecated compatibility field; quote data is sourced only by
    # MarketDataHub.
    livequote_mode: str = "gateway"
    """运行时交易适配器"""

    # ========== 通知配置（运行时使用，不由 init wizard 管理） ==========
    notify_dingtalk_access_token: str = ""
    """钉钉 access_token"""

    notify_dingtalk_secret: str = ""
    """钉钉 secret"""

    notify_dingtalk_keyword: str = ""
    """钉钉 keyword"""

    notify_mail_to: str = ""
    """邮件收件人"""

    notify_mail_from: str = ""
    """邮件发件人"""

    notify_mail_server: str = ""
    """邮件服务器"""

    # ========== 数据初始化 ==========
    epoch: datetime.date = DEFAULT_EPOCH
    """数据起始日期"""

    data_source: str = "tushare"
    """当前标准数据源适配器名称"""

    data_source_selected: bool = False
    """向导中是否已显式选择过数据源"""

    cheat_on_close_lead_minutes: int = 3
    """cheat_on_close 决策时点距收盘的分钟数（收盘前 n 分钟，默认 3，即 14:57）"""

    tushare_token: str = ""
    """Tushare API Token"""

    history_years: int = 1
    """首次历史数据下载年数"""

    minute30_mode: str = "example_pool"
    """初始化时 30 分钟线下载档位：example_pool/all_shsz/none"""

    # ========== 历史数据下载配置 ==========
    history_start_date: datetime.date | None = None
    """历史数据起始日期"""

    # ========== 元数据 ==========
    created_at: datetime.datetime = field(default_factory=datetime.datetime.now)
    """记录创建时间"""

    updated_at: datetime.datetime = field(default_factory=datetime.datetime.now)
    """记录更新时间"""

    def __post_init__(self) -> None:
        _normalize_state_dates(self)
        _normalize_state_ints(self)
        if self.minute30_mode not in {"example_pool", "all_shsz", "none"}:
            self.minute30_mode = "example_pool"
        if isinstance(self.cheat_on_close_lead_minutes, bool) or not isinstance(
            self.cheat_on_close_lead_minutes, int
        ):
            # A legacy ``cheat_on_close_time`` string is not migrated (D-47).
            self.cheat_on_close_lead_minutes = 3
        if not self.data_source_selected and _has_explicit_data_source(self):
            # Persisted states created before this flag existed already have an
            # explicit source; only a pristine wizard state should use the default.
            self.data_source_selected = True

    def to_dict(self) -> dict[str, Any]:
        """转换为字典，用于数据库存储"""
        result = {}
        for key, value in self.__dict__.items():
            if isinstance(value, datetime.datetime):
                result[key] = value.isoformat()
            elif isinstance(value, datetime.date):
                result[key] = value.strftime("%Y-%m-%d")
            else:
                result[key] = value
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AppState":
        """从字典创建实例"""
        # 过滤掉类中不存在的字段
        valid_fields = {f.name for f in cls.__dataclass_fields__.values()}
        filtered_data = {k: v for k, v in data.items() if k in valid_fields}
        # Older installs completed a six-step wizard and persisted step 6.
        # Normalize that terminal value so upgrades are not treated as unfinished.
        try:
            legacy_final_step = int(filtered_data.get("init_step") or 0) == 6
        except (TypeError, ValueError):
            legacy_final_step = False
        if filtered_data.get("init_completed") and legacy_final_step:
            filtered_data["init_step"] = WIZARD_FINAL_STEP
        return cls(**filtered_data)

    def to_settings(self, timezone: datetime.tzinfo | None = None) -> "Settings":
        """转换为运行时设置视图。"""
        from quantide.config.settings import DEFAULT_TIMEZONE, Settings

        return Settings.from_state(self, timezone=timezone or DEFAULT_TIMEZONE)

    @property
    def is_fully_initialized(self) -> bool:
        """检查是否完全初始化

        Returns:
            bool: True 表示已完成初始化
        """
        return (
            self.init_completed
            and self.init_step >= WIZARD_FINAL_STEP
            and bool(str(self.app_home or "").strip())
        )

    def can_use_live_trading(self) -> bool:
        """检查是否可以使用实盘/仿真交易功能

        Returns:
            bool: True 表示可以使用实盘/仿真功能
        """
        return supports_live_trading() and self.is_fully_initialized and self.gateway_enabled

    def can_use_backtest(self) -> bool:
        """检查是否可以使用回测功能

        Returns:
            bool: True 表示可以使用回测功能
        """
        return self.is_fully_initialized and (
            bool(self.tushare_token) or self.data_source in {"baostock", "baostock_daily"}
        )
