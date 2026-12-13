"""运行时基础模块导出."""

from typing import TYPE_CHECKING, Any

from quantide.core.runtime.adapter_registry import AdapterRegistry, AdapterSpec
from quantide.core.runtime.clock_bridge import BacktestClockAdapter, SystemClockAdapter
from quantide.core.runtime.gateway_broker import GatewayBrokerAdapter
from quantide.core.runtime.gateway_client import GatewayClient
from quantide.core.runtime.port_broker import PortBackedBroker
from quantide.core.runtime.registration import register_port_backed_broker

if TYPE_CHECKING:
    from quantide.core.runtime.modes import RuntimeBootstrap, RuntimeContext, RuntimeMode

__all__ = [
    "AdapterSpec",
    "AdapterRegistry",
    "PortBackedBroker",
    "SystemClockAdapter",
    "BacktestClockAdapter",
    "GatewayClient",
    "GatewayBrokerAdapter",
    "register_port_backed_broker",
    "RuntimeMode",
    "RuntimeContext",
    "RuntimeBootstrap",
]


def __getattr__(name: str) -> Any:
    if name in {"RuntimeMode", "RuntimeContext", "RuntimeBootstrap"}:
        from quantide.core.runtime.modes import (
            RuntimeBootstrap,
            RuntimeContext,
            RuntimeMode,
        )

        mapping = {
            "RuntimeMode": RuntimeMode,
            "RuntimeContext": RuntimeContext,
            "RuntimeBootstrap": RuntimeBootstrap,
        }
        return mapping[name]
    raise AttributeError(name)
