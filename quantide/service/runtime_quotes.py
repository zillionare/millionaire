"""Per-session quote demand, independent of other accounts using the same symbols."""

from typing import Any

from quantide.service.paper_open import intent_asset
from quantide.service.shadow_support import quote_symbols


class RuntimeQuotes:
    """Register demand before the first strategy callback, not at first history read."""

    def __init__(self, manager: Any, runtime: Any, interval: str) -> None:
        self.manager = manager
        self.runtime = runtime
        self.interval = interval
        broker = getattr(runtime, "broker", None)
        port = getattr(broker, "port", broker)
        self.hub: Any = getattr(port, "_market_data", None) or getattr(
            manager, "_market_data", None
        )
        self.symbols: set[str] = set()

    def refresh(self) -> None:
        if not callable(getattr(self.hub, "set_interest", None)):
            return
        pending = self.manager.tracking_store.list_next_open_intents(
            runtime_id=self.runtime.runtime_id
        )
        symbols = set(self.runtime.symbols) | set(quote_symbols(self.runtime.config))
        symbols.update(intent_asset(row) for row in pending)
        symbols.discard("")
        if symbols == self.symbols:
            return
        self.hub.set_interest(self, symbols)
        self.symbols = symbols
        if self.interval == "30m":
            from quantide.service.minute_bar_aggregator import minute_bar_aggregator

            minute_bar_aggregator.set_interest(self, symbols)
            minute_bar_aggregator.ensure_started()

    def factors_ready(self) -> bool:
        from quantide.service.sim_broker import PaperBroker

        broker = getattr(self.runtime, "broker", None)
        port = getattr(broker, "port", broker)
        return not isinstance(port, PaperBroker) or port.factors_ready(self.symbols)

    def release_clock(self) -> None:
        """Release the stopped strategy's clock so the account can keep settling."""
        from quantide.service.sim_broker import PaperBroker

        broker = getattr(self.runtime, "broker", None)
        port = getattr(broker, "port", broker)
        if isinstance(port, PaperBroker):
            port.set_clock(None)

    def close(self) -> None:
        if self.symbols:
            self.hub.set_interest(self, set())
            if self.interval == "30m":
                from quantide.service.minute_bar_aggregator import minute_bar_aggregator

                minute_bar_aggregator.set_interest(self, set())
            self.symbols.clear()
