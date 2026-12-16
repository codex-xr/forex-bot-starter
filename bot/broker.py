from dataclasses import dataclass, field
import math

@dataclass(frozen=True)
class Order:
    symbol: str
    side: str
    units: int
    price: float

    def __post_init__(self) -> None:
        if not self.symbol or not str(self.symbol).strip():
            raise ValueError("symbol must be non-empty")
        if str(self.side).lower() not in ("buy", "sell"):
            raise ValueError("side must be 'buy' or 'sell'")
        if self.units < 1:
            raise ValueError("units must be at least 1")
        if not math.isfinite(self.price) or self.price <= 0:
            raise ValueError("price must be finite and positive")

@dataclass
class PaperBroker:
    orders: list[Order] = field(default_factory=list)

    def place_order(self, order: Order) -> None:
        self.orders.append(order)

    def open_trade_count(self) -> int:
        return len(self.orders)
