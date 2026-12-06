import datetime
from typing import Any

from quantide.core.ports.broker import StrategyBroker
from quantide.core.strategy import BaseStrategy


class DualMAStrategy(BaseStrategy):
    """按日线收盘价计算快慢双均线（默认 5 日与 20 日），金叉买入、死叉卖出。"""

    STRATEGY_ID = "DualMAStrategy"
    VERSION = "1.0.0"
    DISPLAY_NAME = "双均线择时"
    BAR_INTERVAL = "1d"
    REQUIRED_DATASETS = ("bars:1d",)

    @staticmethod
    def default_config() -> dict[str, Any]:
        return {"symbol": "000001.SZ", "fast": 5, "slow": 20}

    def __init__(self, broker: StrategyBroker, config: dict[str, Any]) -> None:
        super().__init__(broker, config)
        self.fast_window = int(self.config.get("fast", 5))
        self.slow_window = int(self.config.get("slow", 20))
        self.symbol = self.config.get("symbol", "000001.SZ")
        self.invest_amount = float(self.config.get("invest", 100000))

    async def init(self) -> None:
        self.log(
            "DualMAStrategy Initialized: "
            f"{self.symbol}"
            " Fast="
            f"{self.fast_window}"
            " Slow="
            f"{self.slow_window}"
        )

    async def on_day_open(self, tm: datetime.datetime) -> None:
        """开盘回调。"""
        pass

    async def on_bar(self, tm: datetime.datetime) -> None:
        """Evaluate daily moving-average crossings at *tm* and submit an order.

        Args:
            tm: The bar timestamp used as the history boundary and order time.

        Returns:
            None. A qualifying cross delegates one order to the configured broker.
        """
        hist = self.get_bars(self.symbol, self.slow_window + 2, tm, "1d")

        # 数据不足
        if len(hist) < self.slow_window + 2:
            return

        closes = hist["close"].to_numpy()

        # 计算当前均线 (倒数第1个点是当前点)
        curr_fast = closes[-self.fast_window :].mean()
        curr_slow = closes[-self.slow_window :].mean()

        # 计算上一期均线 (排除最后一个点)
        prev_fast = closes[-(self.fast_window + 1) : -1].mean()
        prev_slow = closes[-(self.slow_window + 1) : -1].mean()

        # 获取当前持仓
        pos = self.broker.positions.get(self.symbol)
        shares = pos.shares if pos else 0

        # 金叉：快线上穿慢线
        if prev_fast <= prev_slow and curr_fast > curr_slow:
            if shares == 0:
                self.log(f"Golden Cross at {tm}: Buy {self.symbol}")
                # 买入
                await self.broker.buy_amount(
                    self.symbol, self.invest_amount, price=0, order_time=tm
                )

        # 死叉：快线下穿慢线
        elif prev_fast >= prev_slow and curr_fast < curr_slow:
            if shares > 0:
                self.log(f"Death Cross at {tm}: Sell {self.symbol}")
                # 卖出
                await self.broker.sell(self.symbol, shares, price=0, order_time=tm)
