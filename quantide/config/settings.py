"""Application settings access.

AppState remains the persisted schema. This module exposes the effective
settings view that business code should read from.
"""

from __future__ import annotations

import datetime
import urllib.parse
from dataclasses import dataclass, replace
from typing import Any
from zoneinfo import ZoneInfo

from loguru import logger

from quantide.config.branding import get_branding
from quantide.config.dev_stubs import (
    DEV_STUB_TUSHARE_TOKEN,
    dev_stubs_enabled,
    ensure_dev_stubs_started,
)
from quantide.config.features import supports_live_trading
from quantide.config.paths import normalize_data_home, normalize_factor_dir, normalize_strategy_dir


def _runtime_connection_fields(
    state: Any, parsed: urllib.parse.ParseResult
) -> tuple[str, int, str]:
    """Resolve gateway connection defaults and the effective runtime mode."""
    gateway_scheme = str(getattr(state, "gateway_scheme", "") or parsed.scheme or "http")
    fallback_port = 443 if gateway_scheme == "https" else 80
    gateway_port = _as_int(
        getattr(state, "gateway_port", 0) or parsed.port or fallback_port,
        fallback_port,
    )
    runtime_mode = str(getattr(state, "runtime_mode", "") or "").strip().lower()
    if runtime_mode == "live" and not supports_live_trading():
        runtime_mode = "paper"
    return gateway_scheme, gateway_port, runtime_mode


DEFAULT_TIMEZONE = ZoneInfo("Asia/Shanghai")
_LAST_APP_STATE_LOAD_ERROR: tuple[type[BaseException], str] | None = None


def _gateway_server_origin(port: int, scheme: str, server: str) -> str:
    """Gateway server origin."""
    if server.startswith("http://") or server.startswith("https://"):
        base = server.rstrip("/")
    else:
        base = f"{scheme}://{server}"
        default_port = 443 if scheme == "https" else 80
        if port > 0 and port != default_port:
            base = f"{base}:{port}"
    return base


def _as_date(value: Any, default: datetime.date) -> datetime.date:
    if isinstance(value, datetime.date):
        return value
    if isinstance(value, str):
        try:
            return datetime.datetime.strptime(value, "%Y-%m-%d").date()
        except ValueError:
            return default
    return default


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def parse_cheat_on_close_time(value: Any) -> datetime.time:
    """校验并解析 cheat_on_close_time（HH:MM 格式，09:00-15:00 范围内）.

    失败抛 ValueError。调方在 AppState 持久化值非法时应当 fallback 到默认 14:57。
    """
    if not isinstance(value, str):
        raise ValueError(f"cheat_on_close_time must be string, got {type(value).__name__}")
    text = value.strip()
    parts = text.split(":")
    if len(parts) != 2:
        raise ValueError(f"cheat_on_close_time must be HH:MM, got {value!r}")
    try:
        h, m = int(parts[0]), int(parts[1])
    except ValueError as err:
        raise ValueError(f"cheat_on_close_time parts must be integers, got {value!r}") from err
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"cheat_on_close_time out of clock range: {value!r}")
    if not (9 <= h <= 15) or (h == 15 and m > 0):
        raise ValueError(f"cheat_on_close_time must be in 09:00-15:00, got {value!r}")
    return datetime.time(h, m)


def _normalize_cheat_on_close_time(value: Any) -> str:
    """在 Settings.from_state 边界 normalize: 非法值 fallback 到默认 14:57.

    失败不抛异常，固定返回合法 HH:MM 字符串。这样调用方无须每次 try/except。
    """
    try:
        parse_cheat_on_close_time(value)
        return str(value).strip()
    except (ValueError, TypeError, AttributeError):
        return "14:57"


def _normalize_path_prefix(value: str, default: str = "/") -> str:
    text = str(value or "").strip()
    if not text:
        return default
    if not text.startswith("/"):
        text = "/" + text
    return "/" if text == "/" else text.rstrip("/")


def _default_state() -> Any:
    from quantide.data.models.app_state import AppState

    state = AppState()
    state.app_home = normalize_data_home(state.app_home)
    return state


def _load_app_state() -> Any | None:
    from quantide.data.models.app_state import AppState
    from quantide.data.sqlite import db

    global _LAST_APP_STATE_LOAD_ERROR

    if not db._initialized:
        return None

    try:
        row = db["app_state"].get(1)
    except Exception as exc:
        error_key = (type(exc), str(exc))
        if error_key != _LAST_APP_STATE_LOAD_ERROR:
            logger.debug(f"load app_state failed: {exc}")
            _LAST_APP_STATE_LOAD_ERROR = error_key
        return None

    _LAST_APP_STATE_LOAD_ERROR = None

    if not row:
        return None
    return AppState.from_dict(dict(row))


def _build_gateway_base_url(state: Any) -> str:
    configured = str(getattr(state, "gateway_base_url", "") or "").strip()
    parsed = urllib.parse.urlparse(configured)
    if parsed.scheme and parsed.netloc:
        return configured.rstrip("/")

    server = str(getattr(state, "gateway_server", "") or "").strip()
    if not server:
        return ""

    scheme = str(getattr(state, "gateway_scheme", "") or "").strip() or "http"
    port = _as_int(getattr(state, "gateway_port", 0), 0)
    prefix = _normalize_path_prefix(configured or "/")

    base = _gateway_server_origin(port, scheme, server)

    if prefix == "/":
        return base
    return f"{base}{prefix}"


def _apply_dev_stub_overrides(settings: Settings) -> Settings:
    """Overlay development stub settings when the switch is enabled."""
    runtime = ensure_dev_stubs_started()
    if runtime is None:
        return settings

    return replace(
        settings,
        gateway_enabled=True,
        gateway_base_url=runtime.gateway_base_url,
        gateway_api_key=runtime.gateway_api_key,
        gateway_username=runtime.gateway_username,
        gateway_password=runtime.gateway_password,
        gateway_scheme=runtime.gateway_scheme,
        gateway_server=runtime.gateway_server,
        gateway_port=runtime.gateway_port,
        runtime_mode="live" if supports_live_trading() else "paper",
        runtime_broker_adapter="gateway",
        # Deprecated persisted setting; runtime data always comes from
        # MarketDataHub. Kept for loading older state files.
        livequote_mode="gateway",
        data_source="tushare",
    )


@dataclass(frozen=True)
class Settings:
    """Effective application settings for runtime reads."""

    edition: str
    runtime_name: str
    product_name: str
    release_package: str
    app_home: str
    factor_dir: str
    strategy_dir: str
    app_host: str
    app_port: int
    app_prefix: str
    gateway_enabled: bool
    gateway_base_url: str
    gateway_api_key: str
    gateway_username: str
    gateway_password: str
    gateway_timeout: float
    gateway_scheme: str
    gateway_server: str
    gateway_port: int
    runtime_mode: str
    runtime_broker_adapter: str
    # Deprecated compatibility field; it no longer selects a quote source.
    livequote_mode: str
    data_source: str
    data_source_mode: str
    demo_home: str
    epoch: datetime.date
    timezone: datetime.tzinfo
    cheat_on_close_time: str

    @classmethod
    def from_state(
        cls,
        state: Any | None,
        *,
        timezone: datetime.tzinfo = DEFAULT_TIMEZONE,
    ) -> Settings:
        state = state or _default_state()
        branding = get_branding()
        gateway_base_url = _build_gateway_base_url(state)
        parsed = urllib.parse.urlparse(gateway_base_url)
        gateway_scheme, gateway_port, runtime_mode = _runtime_connection_fields(state, parsed)

        return cls(
            edition=branding.edition,
            runtime_name=branding.runtime_name,
            product_name=branding.product_name,
            release_package=branding.release_package,
            app_home=normalize_data_home(getattr(state, "app_home", "")),
            factor_dir=normalize_factor_dir(getattr(state, "factor_dir", "")),
            strategy_dir=normalize_strategy_dir(getattr(state, "strategy_dir", "")),
            app_host=str(getattr(state, "app_host", "") or "127.0.0.1"),
            app_port=_as_int(getattr(state, "app_port", 8130), 8130),
            app_prefix=_normalize_path_prefix(getattr(state, "app_prefix", "") or "/millionaire"),
            gateway_enabled=bool(getattr(state, "gateway_enabled", False)),
            gateway_base_url=gateway_base_url,
            gateway_api_key=str(getattr(state, "gateway_api_key", "") or ""),
            gateway_username=str(getattr(state, "gateway_username", "") or ""),
            gateway_password=str(getattr(state, "gateway_password", "") or ""),
            gateway_timeout=float(getattr(state, "gateway_timeout", 10) or 10),
            gateway_scheme=gateway_scheme,
            gateway_server=str(getattr(state, "gateway_server", "") or parsed.hostname or ""),
            gateway_port=gateway_port,
            runtime_mode=runtime_mode,
            runtime_broker_adapter=str(getattr(state, "runtime_broker_adapter", "") or "")
            .strip()
            .lower(),
            livequote_mode=str(getattr(state, "livequote_mode", "") or "none").strip().lower(),
            data_source=str(getattr(state, "data_source", "") or "tushare").strip().lower()
            or "tushare",
            data_source_mode=_data_source_mode(state),
            demo_home=str(getattr(state, "demo_home", "") or "").strip(),
            epoch=_as_date(getattr(state, "epoch", None), datetime.date(2005, 1, 1)),
            timezone=timezone,
            cheat_on_close_time=_normalize_cheat_on_close_time(
                getattr(state, "cheat_on_close_time", "")
            ),
        )


def _data_source_mode(state: Any) -> str:
    """Return demo mode only when both the flag and isolated home are present."""
    requested = str(getattr(state, "data_source_mode", "") or "").strip()
    demo_home = str(getattr(state, "demo_home", "") or "").strip()
    return "demo_bundle" if requested == "demo_bundle" and demo_home else "standard"


def get_settings() -> Settings:
    """Return the effective application settings."""
    settings = Settings.from_state(_load_app_state())
    if dev_stubs_enabled():
        return _apply_dev_stub_overrides(settings)
    return settings


def get_data_home() -> str:
    """Return the effective data home directory."""
    settings = get_settings()
    if settings.data_source_mode == "demo_bundle" and settings.demo_home:
        return settings.demo_home
    return settings.app_home


def get_data_source_mode() -> str:
    """Return the active data mode: ``standard`` or ``demo_bundle``."""
    return get_settings().data_source_mode


def get_factor_dir() -> str:
    """Return the effective user factor plugin directory."""
    return get_settings().factor_dir


def get_strategy_dir() -> str:
    """Return the effective user strategy directory."""
    return get_settings().strategy_dir


def get_timezone() -> datetime.tzinfo:
    """Return the effective timezone."""
    return get_settings().timezone


def get_cheat_on_close_time() -> str:
    """Return the effective cheat_on_close_time（HH:MM 格式，09:00-15:00 范围内）.

    非法持久化值（如 99:99）fallback 到默认 14:57。
    """
    raw = get_settings().cheat_on_close_time
    try:
        parse_cheat_on_close_time(raw)
        return raw
    except ValueError:
        return "14:57"


def get_epoch() -> datetime.date:
    """Return the effective data epoch."""
    return get_settings().epoch


def get_data_source() -> str:
    """Return the configured data source name."""
    return get_settings().data_source


def _state_or_default() -> Any:
    return _load_app_state() or _default_state()


def get_tushare_token() -> str:
    """Return the configured Tushare token."""
    if dev_stubs_enabled():
        return DEV_STUB_TUSHARE_TOKEN
    state = _state_or_default()
    return str(getattr(state, "tushare_token", "") or "")


def get_dingtalk_access_token() -> str:
    """Return the configured Dingtalk access token."""
    state = _state_or_default()
    return str(getattr(state, "notify_dingtalk_access_token", "") or "")


def get_dingtalk_secret() -> str:
    """Return the configured Dingtalk secret."""
    state = _state_or_default()
    return str(getattr(state, "notify_dingtalk_secret", "") or "")


def get_dingtalk_keyword() -> str:
    """Return the configured Dingtalk keyword."""
    state = _state_or_default()
    return str(getattr(state, "notify_dingtalk_keyword", "") or "")


def _normalize_receivers(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]

    text = str(value or "").strip()
    if not text:
        return []

    text = text.replace(";", ",")
    return [item.strip() for item in text.split(",") if item.strip()]


def get_mail_receivers() -> list[str]:
    """Return the configured mail recipients."""
    state = _state_or_default()
    return _normalize_receivers(getattr(state, "notify_mail_to", ""))


def get_mail_sender() -> str:
    """Return the configured mail sender."""
    state = _state_or_default()
    return str(getattr(state, "notify_mail_from", "") or "")


def get_mail_server() -> str:
    """Return the configured mail server."""
    state = _state_or_default()
    return str(getattr(state, "notify_mail_server", "") or "")


__all__ = [
    "DEFAULT_TIMEZONE",
    "Settings",
    "get_settings",
    "get_data_home",
    "get_factor_dir",
    "get_strategy_dir",
    "get_timezone",
    "get_epoch",
    "get_data_source",
    "get_tushare_token",
    "get_dingtalk_access_token",
    "get_dingtalk_secret",
    "get_dingtalk_keyword",
    "get_mail_receivers",
    "get_mail_sender",
    "get_mail_server",
]
